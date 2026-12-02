"""Upload a campaign archive through the campaign's broker.

Same protocol as the Anki-RWKV fork (qt/aqt/donation_upload.py), written with
`requests` because stock Anki does not bundle aiohttp. Archives up to the
direct limit go to a one-time Dropbox link from the broker. Larger archives go
in chunks through the broker's upload session. The upload runs on a daemon
thread and reports through callbacks called on that thread. This module
imports nothing from aqt.
"""

from __future__ import annotations

import logging
import re
import socket
from functools import partial
from http.cookiejar import DefaultCookiePolicy
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.parse import urljoin, urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

DROPBOX_UPLOAD_PREFIX = "https://content.dropboxapi.com/apitul/1/"
# A stalled address fails over to the next one for the same hostname.
CONNECT_TIMEOUT_SECONDS = 10
TIMEOUT_SECONDS = 60
# Pauses before resending a chunk after a transient failure.
RETRY_DELAYS: Sequence[float] = (2, 10, 30)
MAX_CHUNK_BYTES = 8 * 1024 * 1024
# Names this client in the campaign's upload log. The broker accepts any name.
CLIENT_NAME = "fsrs-helper"

logger = logging.getLogger(__name__)


class _HideUploadLinks(logging.Filter):
    """urllib3 logs each request path at debug level. A Dropbox upload link
    is private, so those records are dropped."""

    def filter(self, record: logging.LogRecord) -> bool:
        return urlsplit(DROPBOX_UPLOAD_PREFIX).path not in record.getMessage()


logging.getLogger("urllib3.connectionpool").addFilter(_HideUploadLinks())


class CampaignStatusError(ValueError):
    def __init__(self, status: int) -> None:
        super().__init__(f"Campaign request failed ({status})")
        self.status = status


class UploadCancelled(Exception):
    pass


class _Connections:
    """The live sockets of one upload, so cancelling can interrupt a request
    blocked on the network. Shutting a socket down makes the worker's pending
    send or receive fail at once; it does not wait for anything."""

    def __init__(self, cancelled: Event) -> None:
        self.cancelled = cancelled
        self._lock = Lock()
        self._sockets: List[socket.socket] = []

    def add(self, sock: socket.socket) -> None:
        with self._lock:
            self._sockets.append(sock)
        # A connection opened while cancelling must not survive it.
        if self.cancelled.is_set():
            self.abort()

    def discard(self, sock: socket.socket) -> None:
        with self._lock:
            if sock in self._sockets:
                self._sockets.remove(sock)

    def abort(self) -> None:
        with self._lock:
            sockets = list(self._sockets)
        for sock in sockets:
            # TLS through an HTTPS proxy gives urllib3's SSLTransport, which
            # wraps the proxy's socket and has no shutdown() of its own.
            sock = getattr(sock, "socket", sock)
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except (OSError, AttributeError):
                # Already closed, or detached by the TLS wrapper.
                pass


def _tracked(base: type, connections: _Connections) -> type:
    class Tracked(base):  # type: ignore[valid-type, misc]
        def _new_conn(self) -> socket.socket:
            # The plain socket: covers a proxy's reply to CONNECT.
            sock = super()._new_conn()
            self._track(sock)
            return sock

        def connect(self) -> None:
            super().connect()
            # The final socket, wrapped in TLS for HTTPS.
            if self.sock is not None:
                self._track(self.sock)

        def _track(self, sock: socket.socket) -> None:
            self.__dict__.setdefault("_campaign_sockets", []).append(sock)
            connections.add(sock)

        def close(self) -> None:
            for sock in self.__dict__.pop("_campaign_sockets", []):
                connections.discard(sock)
            super().close()

    return Tracked


class _TrackingAdapter(HTTPAdapter):
    """Open every connection, direct or through a proxy, with tracked sockets."""

    def __init__(self, connections: _Connections) -> None:
        class HTTPPool(HTTPConnectionPool):
            ConnectionCls = _tracked(HTTPConnection, connections)

        class HTTPSPool(HTTPSConnectionPool):
            ConnectionCls = _tracked(HTTPSConnection, connections)

        self._pool_classes = {"http": HTTPPool, "https": HTTPSPool}
        super().__init__()

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = self._pool_classes

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        # SOCKS proxies need their own pool classes: they are not tracked and
        # a cancelled request there ends with the timeouts.
        if not proxy.lower().startswith("socks"):
            manager.pool_classes_by_scheme = self._pool_classes
        return manager


def ignore_netrc(session: requests.Session) -> None:
    """Keep logins from ~/.netrc (or $NETRC) out of campaign requests.

    Requests adds one to any request without auth, replacing the upload's
    bearer token, and again after each redirect. A no-op session auth stops
    the first; the redirect hook keeps only Requests' removal of credentials
    sent to another host. Proxies and CA bundles from the environment still
    apply, which `trust_env = False` would drop."""

    def keep_request(request: requests.PreparedRequest) -> requests.PreparedRequest:
        return request

    def rebuild_auth(
        prepared_request: requests.PreparedRequest, response: requests.Response
    ) -> None:
        headers = prepared_request.headers
        if "Authorization" in headers and session.should_strip_auth(
            response.request.url, prepared_request.url
        ):
            del headers["Authorization"]

    session.auth = keep_request
    session.rebuild_auth = rebuild_auth  # type: ignore[method-assign]


def _transient(exc: Exception) -> bool:
    # Other 4xx statuses mean an expired or invalid cursor or link.
    if isinstance(exc, CampaignStatusError):
        return exc.status == 429 or exc.status >= 500
    return isinstance(
        exc,
        (
            requests.ConnectionError,
            requests.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ),
    )


class _ArchiveBody:
    """Stream one byte range of the archive and report progress across all of it.

    `requests` sends Content-Length from len(). The file is closed as soon as
    the range is sent, so waiting for the reply does not hold it open."""

    def __init__(
        self,
        path: Path,
        start: int,
        length: int,
        size: int,
        progress: Callable[[int], None],
        cancelled: Event,
    ) -> None:
        self.file = path.open("rb")
        self.file.seek(start)
        self.position = start
        self.length = length
        self.remaining = length
        self.archive_size = size
        self.progress = progress
        self.cancelled = cancelled

    def __len__(self) -> int:
        return self.length

    def read(self, amount: Optional[int] = -1) -> bytes:
        if self.cancelled.is_set():
            self.close()
            raise UploadCancelled()
        if not self.remaining:
            self.close()
            return b""
        wanted = self.remaining
        if amount is not None and amount >= 0:
            wanted = min(wanted, amount)
        block = self.file.read(wanted)
        if not block:
            self.close()
            raise ValueError("Incomplete campaign archive")
        start = self.position
        self.position += len(block)
        self.remaining -= len(block)
        if not self.remaining:
            self.close()
        percent = 100 * self.position // self.archive_size
        if percent != 100 * start // self.archive_size:
            self.progress(percent)
        return block

    def close(self) -> None:
        self.file.close()


class _Sender:
    def __init__(
        self,
        session: requests.Session,
        path: Path,
        size: int,
        progress: Callable[[int], None],
        cancelled: Event,
    ) -> None:
        self.session = session
        self.path = path
        self.size = size
        self.progress = progress
        self.cancelled = cancelled

    def post(
        self, url: str, headers: Dict[str, str], body: Optional[_ArchiveBody] = None
    ) -> Dict[str, Any]:
        if self.cancelled.is_set():
            raise UploadCancelled()
        with self.session.post(
            url,
            headers=headers,
            data=body,
            allow_redirects=False,
            timeout=(CONNECT_TIMEOUT_SECONDS, TIMEOUT_SECONDS),
        ) as response:
            if response.status_code != 200:
                raise CampaignStatusError(response.status_code)
            try:
                data = response.json()
            except ValueError:
                raise ValueError("Invalid campaign response") from None
        if not isinstance(data, dict):
            raise ValueError("Invalid campaign response")
        return data

    def send(
        self, url: str, start: int, length: int, headers: Dict[str, str]
    ) -> Dict[str, Any]:
        # A retry resends the whole range.
        body = _ArchiveBody(
            self.path, start, length, self.size, self.progress, self.cancelled
        )
        try:
            reply = self.post(
                url, {**headers, "Content-Type": "application/octet-stream"}, body
            )
        finally:
            body.close()
        if body.remaining:
            raise ValueError("Incomplete campaign upload")
        return reply

    def retry(
        self, attempt: Callable[[], Dict[str, Any]], delays: Sequence[float]
    ) -> Dict[str, Any]:
        for delay in delays:
            try:
                return attempt()
            except Exception as exc:
                if self.cancelled.is_set():
                    raise UploadCancelled() from None
                if not _transient(exc):
                    raise
                # Network exceptions can include the private upload URL.
                logger.info(
                    "Campaign request failed (%s), retrying in %ss",
                    type(exc).__name__,
                    delay,
                )
            if self.cancelled.wait(delay):
                raise UploadCancelled()
        return attempt()


def broker_headers(
    collection_id: str,
    version: Optional[str],
    public_sharing: bool,
    consent_text_version: str,
) -> Dict[str, str]:
    """Headers for the broker's link and session requests. Dropbox and the
    chunk requests never get them. The client name and version only label
    requests in the upload log. The sharing header is the donor's saved answer
    to the publication checkbox whose wording the consent text version names:
    yes allows publication under the MIT License, no keeps the upload for
    training only. The format header tells the broker the archive is a
    research dataset (`.revlog`), not a collection package."""
    headers = {
        "X-Collection-ID": collection_id,
        "X-Campaign-Client": CLIENT_NAME,
        "X-Campaign-Format": "revlog",
        "X-Campaign-Public-Sharing": "yes" if public_sharing else "no",
        "X-Campaign-Consent-Text": consent_text_version,
    }
    if version:
        headers["X-Campaign-Client-Version"] = version
    return headers


def send_archive(
    path: Path,
    broker: str,
    broker_headers: Dict[str, str],
    direct_limit: int,
    progress: Callable[[int], None],
    connections: _Connections,
) -> bool:
    """Upload `path`. True only once Dropbox returns its content hash, 64
    lowercase hexadecimal digits."""
    cancelled = connections.cancelled
    size = path.stat().st_size
    with requests.Session() as session:
        adapter = _TrackingAdapter(connections)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        ignore_netrc(session)
        sender = _Sender(session, path, size, progress, cancelled)
        if size <= direct_limit:

            def direct() -> Dict[str, Any]:
                # A failed link may be spent, so each attempt requests a new one.
                data = sender.post(broker, broker_headers)
                link = data.get("link")
                if not isinstance(link, str) or not link.startswith(
                    DROPBOX_UPLOAD_PREFIX
                ):
                    raise ValueError("Invalid campaign upload link")
                return sender.send(link, 0, size, {})

            data = sender.retry(direct, RETRY_DELAYS[:1])
        else:
            headers = {**broker_headers, "X-Upload-Size": str(size)}
            data = sender.post(urljoin(broker, "upload-session"), headers)
            offset = 0
            while offset < size:
                token = data.get("session")
                length = data.get("chunk_size")
                if (
                    not isinstance(token, str)
                    or not token
                    or not token.isascii()
                    or type(length) is not int
                    or not 0 < length <= MAX_CHUNK_BYTES
                    or data.get("offset") != offset
                ):
                    return False
                # The broker accepts a resent chunk with the same cursor.
                chunk = min(length, size - offset)
                data = sender.retry(
                    partial(
                        sender.send,
                        urljoin(broker, "upload-chunk"),
                        offset,
                        chunk,
                        {"Authorization": "Bearer " + token},
                    ),
                    RETRY_DELAYS,
                )
                offset += chunk
    receipt = data.get("content-hash")
    return isinstance(receipt, str) and bool(re.fullmatch("[0-9a-f]{64}", receipt))


class CampaignUpload:
    """Run `send_archive` on a daemon thread.

    `on_done(success)` is not called after `cancel()`. `on_released()` is always
    called last, once the thread no longer uses the archive. Both run on the
    upload thread. A daemon thread never delays quitting Anki."""

    def __init__(
        self,
        path: Path,
        broker: str,
        broker_headers: Dict[str, str],
        direct_limit: int,
        *,
        on_progress: Callable[[int], None],
        on_done: Callable[[bool], None],
        on_released: Callable[[], None],
    ) -> None:
        self.path = path
        self.broker = broker
        self.broker_headers = broker_headers
        self.direct_limit = direct_limit
        self.on_progress = on_progress
        self.on_done = on_done
        self.on_released = on_released
        self.cancelled = Event()
        self.connections = _Connections(self.cancelled)
        self.released = Event()
        self.thread = Thread(target=self._run, name="campaign-upload", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def cancel(self) -> None:
        self.cancelled.set()
        self.connections.abort()

    def _run(self) -> None:
        try:
            try:
                success = send_archive(
                    self.path,
                    self.broker,
                    self.broker_headers,
                    self.direct_limit,
                    self.on_progress,
                    self.connections,
                )
            except UploadCancelled:
                return
            except Exception as exc:
                if self.cancelled.is_set():
                    # The aborted connection, not a failed upload.
                    return
                # Network exceptions can include the private upload URL.
                logger.warning("Campaign upload failed (%s)", type(exc).__name__)
                success = False
            if self.cancelled.is_set():
                return
            self.on_done(success)
        finally:
            self.released.set()
            self.on_released()
