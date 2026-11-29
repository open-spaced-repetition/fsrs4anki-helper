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
from functools import partial
from http.cookiejar import DefaultCookiePolicy
from pathlib import Path
from threading import Event, Thread
from typing import Any, Callable, Dict, Optional, Sequence
from urllib.parse import urljoin

import requests

DROPBOX_UPLOAD_PREFIX = "https://content.dropboxapi.com/apitul/1/"
# A stalled address fails over to the next one for the same hostname.
CONNECT_TIMEOUT_SECONDS = 10
TIMEOUT_SECONDS = 60
# Pauses before resending a chunk after a transient failure.
RETRY_DELAYS: Sequence[float] = (2, 10, 30)
MAX_CHUNK_BYTES = 8 * 1024 * 1024

logger = logging.getLogger(__name__)


class CampaignStatusError(ValueError):
    def __init__(self, status: int) -> None:
        super().__init__(f"Campaign request failed ({status})")
        self.status = status


class UploadCancelled(Exception):
    pass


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


def send_archive(
    path: Path,
    broker: str,
    broker_headers: Dict[str, str],
    direct_limit: int,
    progress: Callable[[int], None],
    cancelled: Optional[Event] = None,
) -> bool:
    """Upload `path`. True only once Dropbox returns a content hash."""
    cancelled = cancelled or Event()
    size = path.stat().st_size
    with requests.Session() as session:
        session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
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
    return isinstance(receipt, str) and bool(re.fullmatch("[0-9a-f]+", receipt))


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
        self.failed = False
        self.cancelled = Event()
        self.released = Event()
        self.thread = Thread(target=self._run, name="campaign-upload", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def cancel(self) -> None:
        self.cancelled.set()

    def _run(self) -> None:
        try:
            try:
                success = send_archive(
                    self.path,
                    self.broker,
                    self.broker_headers,
                    self.direct_limit,
                    self.on_progress,
                    self.cancelled,
                )
            except UploadCancelled:
                return
            except Exception as exc:
                # Network exceptions can include the private upload URL.
                logger.warning("Campaign upload failed (%s)", type(exc).__name__)
                success = False
            if self.cancelled.is_set():
                return
            self.failed = not success
            self.on_done(success)
        finally:
            self.released.set()
            self.on_released()
