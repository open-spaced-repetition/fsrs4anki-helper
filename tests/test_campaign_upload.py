"""Campaign upload protocol against a local fake broker.

Ports qt/tests/test_donation_upload.py of the Anki-RWKV fork to the
requests-based upload. Skipped when requests is not installed.

Run from the repository root: python -m unittest discover -s tests -v
"""

import json
import os
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

try:
    import requests  # noqa: F401
except ImportError:
    raise unittest.SkipTest("requests is not installed")

from campaign import upload
from campaign.sharing import CONSENT_TEXT_VERSION

ARCHIVE = b"synthetic archive"


def origin(handler):
    return f"http://127.0.0.1:{handler.server.server_port}"


def upload_reply(chunk_size=8, receipt="ab" * 32):
    """Broker and Dropbox replies for a successful direct or chunked upload."""
    received = bytearray()

    def reply(handler, body):
        if handler.path == "/v1/upload-link":
            return 200, {"link": origin(handler) + "/collection"}
        received.extend(body)
        if handler.path != "/collection" and len(received) < len(ARCHIVE):
            cursor = len(received)
            return 200, {
                "session": f"cursor-{cursor}",
                "offset": cursor,
                "chunk_size": chunk_size,
            }
        return 200, {"content-hash": receipt}

    reply.received = received
    return reply


class Broker:
    """A fake broker and Dropbox. `reply(handler, body)` returns (status, json)."""

    def __init__(self, reply):
        self.requests = []
        self.reply = reply
        broker = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                broker.requests.append((self.path, dict(self.headers), body))
                answer = broker.reply(self, body)
                if answer is None:
                    # Close the connection without a response.
                    return
                status, data = answer
                try:
                    self.send_response(status)
                    if status in (301, 302, 307):
                        self.send_header("Location", broker.origin + "/elsewhere")
                    self.end_headers()
                    if data is not None:
                        self.wfile.write(json.dumps(data).encode())
                except OSError:
                    # The client cancelled and closed the connection.
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        ).start()

    def paths(self):
        return [path for path, _, _ in self.requests]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class UploadCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="campaign-upload-")
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        self.archive = folder / "campaign.revlog"
        self.archive.write_bytes(ARCHIVE)
        environment = patch.dict(os.environ, {"no_proxy": "*", "NO_PROXY": "*"})
        environment.start()
        self.addCleanup(environment.stop)
        delays = patch.object(upload, "RETRY_DELAYS", (0, 0, 0))
        delays.start()
        self.addCleanup(delays.stop)

    def serve(self, reply):
        broker = Broker(reply)
        self.addCleanup(broker.close)
        prefix = patch.object(
            upload, "DROPBOX_UPLOAD_PREFIX", broker.origin + "/collection"
        )
        prefix.start()
        self.addCleanup(prefix.stop)
        return broker

    def send(self, broker, direct_limit, progress=None):
        return upload.send_archive(
            self.archive,
            broker.origin + "/v1/upload-link",
            upload.broker_headers("donor", "26.12.1", None, CONSENT_TEXT_VERSION),
            direct_limit,
            progress or (lambda _: None),
            upload._Connections(Event()),
        )


class ProtocolTests(UploadCase):
    def test_direct_upload(self):
        broker = self.serve(upload_reply())
        progress = []
        self.assertTrue(self.send(broker, 100, progress.append))
        self.assertEqual(broker.paths(), ["/v1/upload-link", "/collection"])
        (_, link_headers, link_body), (_, headers, body) = broker.requests
        self.assertEqual(link_headers["X-Collection-ID"], "donor")
        self.assertEqual(link_headers["X-Campaign-Client"], "fsrs-helper")
        self.assertEqual(link_headers["X-Campaign-Client-Version"], "26.12.1")
        self.assertEqual(link_headers["X-Campaign-Format"], "revlog")
        self.assertEqual(link_body, b"")
        self.assertEqual(body, ARCHIVE)
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertEqual(headers["Content-Length"], str(len(ARCHIVE)))
        # Dropbox does not get the donor ID or the client labels.
        self.assertNotIn("X-Collection-ID", headers)
        self.assertNotIn("X-Campaign-Client", headers)
        self.assertNotIn("X-Campaign-Format", headers)
        self.assertEqual(progress, [100])

    def test_chunked_upload(self):
        broker = self.serve(upload_reply())
        progress = []
        self.assertTrue(self.send(broker, 8, progress.append))
        self.assertEqual(
            [
                (path, headers.get("Authorization"), body)
                for path, headers, body in broker.requests
            ],
            [
                ("/v1/upload-session", None, b""),
                ("/v1/upload-chunk", "Bearer cursor-0", b"syntheti"),
                ("/v1/upload-chunk", "Bearer cursor-8", b"c archiv"),
                ("/v1/upload-chunk", "Bearer cursor-16", b"e"),
            ],
        )
        session_headers = broker.requests[0][1]
        self.assertEqual(session_headers["X-Collection-ID"], "donor")
        self.assertEqual(session_headers["X-Upload-Size"], str(len(ARCHIVE)))
        self.assertEqual(progress, [47, 94, 100])

    def test_sharing_headers_are_sent_to_the_broker_only(self):
        for public, expected in ((True, "yes"), (False, "no"), (None, None)):
            for direct_limit in (100, 8):
                with self.subTest(public=public, limit=direct_limit):
                    broker = self.serve(upload_reply())
                    self.assertTrue(
                        upload.send_archive(
                            self.archive,
                            broker.origin + "/v1/upload-link",
                            upload.broker_headers(
                                "donor", "26.12.1", public, CONSENT_TEXT_VERSION
                            ),
                            direct_limit,
                            lambda _: None,
                            upload._Connections(Event()),
                        )
                    )
                    broker_paths = ("/v1/upload-link", "/v1/upload-session")
                    self.assertTrue(
                        any(path in broker_paths for path in broker.paths())
                    )
                    for path, headers, _ in broker.requests:
                        if path in broker_paths:
                            self.assertEqual(
                                headers.get("X-Campaign-Public-Sharing"), expected
                            )
                            self.assertEqual(
                                headers["X-Campaign-Consent-Text"], "dx-consent-v5"
                            )
                        else:
                            # Dropbox and the chunk requests never get them.
                            self.assertNotIn("X-Campaign-Public-Sharing", headers)
                            self.assertNotIn("X-Campaign-Consent-Text", headers)

    def test_legacy_training_only_upload_still_says_no(self):
        self.assertEqual(
            upload.broker_headers("donor", None, False, "dx-consent-v4"),
            {
                "X-Collection-ID": "donor",
                "X-Campaign-Client": "fsrs-helper",
                "X-Campaign-Format": "revlog",
                "X-Campaign-Public-Sharing": "no",
                "X-Campaign-Consent-Text": "dx-consent-v4",
            },
        )

    def test_transient_failures_are_retried(self):
        for chunked in (True, False):
            for failure in ("502", "drop"):
                with self.subTest(chunked=chunked, failure=failure):
                    self.retry_case(chunked, failure)

    def retry_case(self, chunked, failure):
        succeed = upload_reply(chunk_size=4)

        def reply(handler, body):
            if len(broker.requests) == 2:
                # The first transfer of archive data fails.
                return (502, None) if failure == "502" else None
            return succeed(handler, body)

        broker = self.serve(reply)
        self.assertTrue(self.send(broker, 4 if chunked else 100))
        self.assertEqual(bytes(succeed.received), ARCHIVE)
        calls = [
            (path, headers.get("Authorization"), body)
            for path, headers, body in broker.requests
        ]
        if chunked:
            # The failed chunk is resent with the same cursor.
            self.assertEqual(
                calls[:3],
                [
                    ("/v1/upload-session", None, b""),
                    ("/v1/upload-chunk", "Bearer cursor-0", b"synt"),
                    ("/v1/upload-chunk", "Bearer cursor-0", b"synt"),
                ],
            )
            self.assertEqual(calls[3], ("/v1/upload-chunk", "Bearer cursor-4", b"heti"))
        else:
            # The direct upload retries once with a fresh link.
            self.assertEqual(
                calls,
                [
                    ("/v1/upload-link", None, b""),
                    ("/collection", None, ARCHIVE),
                    ("/v1/upload-link", None, b""),
                    ("/collection", None, ARCHIVE),
                ],
            )

    def test_rejected_cursor_is_not_retried(self):
        def reply(handler, body):
            if handler.path == "/v1/upload-session":
                return 200, {"session": "token", "offset": 0, "chunk_size": 4}
            return 403, None

        broker = self.serve(reply)
        with self.assertRaises(upload.CampaignStatusError) as error:
            self.send(broker, 4)
        self.assertEqual(error.exception.status, 403)
        self.assertEqual(broker.paths(), ["/v1/upload-session", "/v1/upload-chunk"])

    def test_direct_failure_after_one_retry_raises(self):
        broker = self.serve(lambda handler, body: (503, None))
        with self.assertRaises(upload.CampaignStatusError):
            self.send(broker, 100)
        self.assertEqual(broker.paths(), ["/v1/upload-link", "/v1/upload-link"])

    def test_invalid_link_reply_is_rejected(self):
        for reply in (
            {"link": "https://www.dropbox.com/request/x"},
            {"link": None},
            {"link": 42},
            # Not a JSON object.
            ["link"],
        ):
            with self.subTest(reply=reply):
                broker = self.serve(lambda handler, body, reply=reply: (200, reply))
                with self.assertRaises(ValueError):
                    self.send(broker, 100)
                self.assertEqual(broker.paths(), ["/v1/upload-link"])

    def test_redirects_are_not_followed(self):
        broker = self.serve(lambda handler, body: (302, None))
        with self.assertRaises(upload.CampaignStatusError) as error:
            self.send(broker, 4)
        self.assertEqual(error.exception.status, 302)
        self.assertEqual(broker.paths(), ["/v1/upload-session"])

    def test_bad_receipt_is_a_failure(self):
        for receipt in (None, "", "a", "ab" * 31, "AB" * 32, "ab" * 32 + "\n", 12):
            with self.subTest(receipt=receipt):
                broker = self.serve(upload_reply(receipt=receipt))
                self.assertFalse(self.send(broker, 8))

    def test_invalid_session_is_a_failure(self):
        for session in (
            {"session": "", "offset": 0, "chunk_size": 8},
            {"session": "token", "offset": 1, "chunk_size": 8},
            {"session": "token", "offset": 0, "chunk_size": 0},
            {"session": "token", "offset": 0, "chunk_size": True},
            {"session": "token", "offset": 0, "chunk_size": 8 * 1024 * 1024 + 1},
            {"session": "jeton-é", "offset": 0, "chunk_size": 8},
        ):
            with self.subTest(session=session):
                broker = self.serve(lambda handler, body, s=session: (200, s))
                self.assertFalse(self.send(broker, 8))
                self.assertEqual(broker.paths(), ["/v1/upload-session"])

    def test_upload_links_stay_out_of_the_logs(self):
        def reply(handler, body):
            if handler.path == "/v1/upload-link":
                return 200, {"link": origin(handler) + "/apitul/1/one-time-token"}
            return 200, {"content-hash": "ab" * 32}

        broker = self.serve(reply)
        with patch.object(
            upload, "DROPBOX_UPLOAD_PREFIX", broker.origin + "/apitul/1/"
        ):
            with self.assertLogs("urllib3.connectionpool", "DEBUG") as logs:
                self.assertTrue(self.send(broker, 100))
        self.assertEqual(
            broker.paths(), ["/v1/upload-link", "/apitul/1/one-time-token"]
        )
        # The broker call is still logged, the Dropbox link is not.
        self.assertTrue(any("/v1/upload-link" in line for line in logs.output))
        self.assertFalse(any("one-time-token" in line for line in logs.output))

    def test_netrc_logins_are_not_sent(self):
        netrc = self.archive.with_name("netrc")
        netrc.write_text("machine 127.0.0.1 login netrc-user password netrc-secret\n")
        environment = patch.dict(os.environ, {"NETRC": str(netrc)})
        environment.start()
        self.addCleanup(environment.stop)
        for direct_limit in (100, 8):
            with self.subTest(direct_limit=direct_limit):
                broker = self.serve(upload_reply())
                self.assertTrue(self.send(broker, direct_limit))
                self.assertTrue(
                    all(
                        headers.get("Authorization", "Bearer ").startswith("Bearer ")
                        for _, headers, _ in broker.requests
                    )
                )

        def redirect(handler, body):
            return (307, None) if handler.path == "/start" else (200, {})

        for ignore in (False, True):
            with self.subTest(ignore=ignore):
                broker = self.serve(redirect)
                with requests.Session() as session:
                    if ignore:
                        upload.ignore_netrc(session)
                    session.post(broker.origin + "/start", timeout=5)
                self.assertEqual(broker.paths(), ["/start", "/elsewhere"])
                logins = [h.get("Authorization") for _, h, _ in broker.requests]
                if ignore:
                    self.assertEqual(logins, [None, None])
                else:
                    # Plain Requests sends the login, also after the redirect.
                    self.assertTrue(all(login.startswith("Basic ") for login in logins))

    def test_abort_never_raises_and_unwraps_tls_transports(self):
        class Socket:
            def __init__(self, error=None):
                self.error, self.shut = error, False

            def shutdown(self, how):
                self.shut = True
                if self.error:
                    raise self.error

        class Transport:
            """Like urllib3's SSLTransport: no shutdown(), wraps a socket."""

            def __init__(self, sock):
                self.socket = sock

        inner, closed = Socket(), Socket(OSError())
        connections = upload._Connections(Event())
        for sock in (Transport(inner), closed, object()):
            connections.add(sock)
        connections.abort()
        self.assertTrue(inner.shut and closed.shut)


class WorkerTests(UploadCase):
    def start(self, broker, direct_limit, begin=True, on_progress=lambda _: None):
        done, released = [], Event()
        worker = upload.CampaignUpload(
            self.archive,
            broker.origin + "/v1/upload-link",
            {"X-Collection-ID": "donor"},
            direct_limit,
            on_progress=on_progress,
            on_done=done.append,
            on_released=released.set,
        )
        if begin:
            worker.start()
        return worker, done, released

    def test_reports_the_result_then_releases(self):
        for direct_limit, reply, result in (
            (8, upload_reply(), True),
            (100, lambda handler, body: (403, None), False),
        ):
            with self.subTest(result=result):
                worker, done, released = self.start(self.serve(reply), direct_limit)
                self.assertTrue(released.wait(5))
                self.assertEqual(done, [result])

    def test_cancel_aborts_a_request_waiting_for_its_reply(self):
        # The fake broker holds each reply far longer than the test allows.
        cases = {
            "link": (100, ["/v1/upload-link"]),
            "session": (4, ["/v1/upload-session"]),
            "chunk": (4, ["/v1/upload-session", "/v1/upload-chunk"]),
            "direct upload": (100, ["/v1/upload-link", "/collection"]),
        }
        for waiting_for, (direct_limit, paths) in cases.items():
            with self.subTest(waiting_for=waiting_for):
                broker = self.serve(self.holding_reply(paths[-1]))
                self.assert_cancel_is_prompt(broker, direct_limit)
                # Nothing else is sent once cancelled.
                self.assertEqual(broker.paths(), paths)

    def test_cancel_aborts_a_request_through_a_proxy(self):
        # The fake broker also acts as the HTTP proxy for an unresolvable host.
        broker = self.serve(self.holding_reply("http://campaign.test/v1/upload-link"))
        proxy = {"http_proxy": broker.origin, "HTTP_PROXY": broker.origin}
        with patch.dict(os.environ, {**proxy, "no_proxy": "", "NO_PROXY": ""}):
            self.assert_cancel_is_prompt(
                broker, 100, broker_url="http://campaign.test/v1/upload-link"
            )
        self.assertEqual(broker.paths(), ["http://campaign.test/v1/upload-link"])

    def holding_reply(self, held_path):
        self.waiting, release = Event(), Event()
        self.addCleanup(release.set)

        def reply(handler, body):
            if handler.path == held_path:
                self.waiting.set()
                release.wait(60)
                return None
            if handler.path == "/v1/upload-session":
                return 200, {"session": "token", "offset": 0, "chunk_size": 4}
            return 200, {"link": origin(handler) + "/collection"}

        return reply

    def assert_cancel_is_prompt(self, broker, direct_limit, broker_url=None):
        released = Event()
        done = []
        worker = upload.CampaignUpload(
            self.archive,
            broker_url or broker.origin + "/v1/upload-link",
            {},
            direct_limit,
            on_progress=lambda _: None,
            on_done=done.append,
            on_released=released.set,
        )
        worker.start()
        self.assertTrue(self.waiting.wait(5))
        started = time.monotonic()
        worker.cancel()
        self.assertLess(time.monotonic() - started, 0.1, "cancel() blocked")
        self.assertTrue(released.wait(1), "on_released did not fire within 1 s")
        self.assertLess(time.monotonic() - started, 1)
        worker.thread.join(1)
        self.assertFalse(worker.thread.is_alive())
        self.assertEqual(done, [])

    def test_cancel_while_sending_stops_reading_the_archive(self):
        # Large enough to take several reads.
        self.archive.write_bytes(b"x" * (4 * 1024 * 1024))
        holder = {}

        def on_progress(percent):
            holder["worker"].cancel()

        worker, done, released = self.start(
            self.serve(upload_reply()), 10**9, begin=False, on_progress=on_progress
        )
        holder["worker"] = worker
        worker.start()
        self.assertTrue(released.wait(5))
        self.assertEqual(done, [])

    def test_cancel_during_retry_backoff_returns_promptly(self):
        answered = Event()

        def reply(handler, body):
            if handler.path == "/v1/upload-session":
                return 200, {"session": "token", "offset": 0, "chunk_size": 4}
            answered.set()
            return 502, None

        broker = self.serve(reply)
        with patch.object(upload, "RETRY_DELAYS", (30, 30, 30)):
            worker, done, released = self.start(broker, 4)
            self.assertTrue(answered.wait(5))
            time.sleep(0.2)
            started = time.monotonic()
            worker.cancel()
            self.assertTrue(released.wait(2))
            self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(done, [])
        self.assertEqual(broker.paths(), ["/v1/upload-session", "/v1/upload-chunk"])


if __name__ == "__main__":
    unittest.main()
