"""The urllib transport, exercised with urllib.request.urlopen patched out.

Still no sockets: what matters here is the mapping from urllib's exception zoo to
"this is an HTTP answer" versus "there was no answer", because that mapping is
what decides retry and fail-open upstream.
"""

from __future__ import annotations

import io
import socket
import unittest
import urllib.error
from unittest import mock

from personyze import TransportError
from personyze.transport import HttpRequest, urllib_transport

REQUEST = HttpRequest(
    method="POST",
    url="https://app.personyze.com/rest/tracker-v1",
    headers={"Authorization": "Basic c2VjcmV0", "Content-Type": "application/json"},
    body=b"{}",
    timeout=1.0,
)


class FakeHTTPResponse(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(body)
        self._status = status

    def getcode(self):
        return self._status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class TestUrllibTransport(unittest.TestCase):
    def test_success(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeHTTPResponse(200, b'{"a":1}')):
            response = urllib_transport(REQUEST)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, '{"a":1}')

    def test_http_error_is_an_answer_not_an_exception(self):
        error = urllib.error.HTTPError(
            REQUEST.url, 400, "Bad Request", {}, io.BytesIO(b"Invalid session_id")
        )
        with mock.patch("urllib.request.urlopen", side_effect=error):
            response = urllib_transport(REQUEST)
        self.assertEqual(response.status, 400)
        self.assertEqual(response.body, "Invalid session_id")

    def test_timeout_becomes_a_transport_error(self):
        for exc in (socket.timeout(), urllib.error.URLError(socket.timeout())):
            with mock.patch("urllib.request.urlopen", side_effect=exc):
                with self.assertRaises(TransportError) as caught:
                    urllib_transport(REQUEST)
            self.assertIn("timed out", str(caught.exception))

    def test_connection_failure_becomes_a_transport_error_without_the_headers(self):
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError(ConnectionRefusedError("refused")),
        ):
            with self.assertRaises(TransportError) as caught:
                urllib_transport(REQUEST)
        message = str(caught.exception)
        self.assertIn("connection failed", message)
        self.assertNotIn("Authorization", message)
        self.assertNotIn("Basic", message)

    def test_undecodable_body_does_not_mask_the_status(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeHTTPResponse(200, b"\xff\xfe")):
            response = urllib_transport(REQUEST)
        self.assertEqual(response.status, 200)


if __name__ == "__main__":
    unittest.main()
