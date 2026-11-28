"""The default transport, against servers on 127.0.0.1.

What it promises and urllib did not: connections kept between calls (measured
296 ms -> 118 ms per decide() from Europe), and the whole attempt held to its
timeout - a body sent a byte at a time took urllib 3.7 s with a 1 s budget.
"""

from __future__ import annotations

import gc
import os
import socket
import time
import unittest
import warnings
from unittest import mock

from personyze import TransportError
from personyze.transport import HttpRequest, PooledTransport, urllib_transport

from .loopback import Loopback, free_port

BUDGET = 0.4


def request(url, timeout=BUDGET, method="POST", body=b"{}"):
    return HttpRequest(method, url + "/rest/tracker-v1", {"Content-Type": "application/json"}, body, timeout)


class TransportCase(unittest.TestCase):
    def transport(self):
        transport = PooledTransport()
        self.addCleanup(transport.close)
        return transport


class TestKeepsConnections(TransportCase):
    def test_one_connection_for_several_calls(self):
        with Loopback(lambda x: x.send(body=b'{"n": %d}' % x.number)) as server:
            transport = self.transport()
            answers = [transport(request(server.url)).body for _ in range(3)]
        self.assertEqual(answers, ['{"n": 1}', '{"n": 2}', '{"n": 3}'])
        self.assertEqual(server.connections, 1)

    def test_an_answer_that_closes_is_not_kept(self):
        with Loopback(lambda x: x.send(headers=["Connection: close"])) as server:
            transport = self.transport()
            transport(request(server.url))
            transport(request(server.url))
        self.assertEqual(server.connections, 2)

    def test_a_connection_closed_while_idle_is_replaced_once(self):
        # The far end closed the kept connection without a word; the next call
        # fails at once on it, before any answer, and goes out on a new one.
        with Loopback(lambda x: x.send(), close_after=1) as server:
            transport = self.transport()
            transport(request(server.url))
            time.sleep(0.05)
            self.assertEqual(transport(request(server.url)).status, 200)
        self.assertEqual(server.connections, 2)

    def test_a_forked_worker_does_not_use_the_parents_connections(self):
        with Loopback(lambda x: x.send()) as server:
            transport = self.transport()
            transport(request(server.url))
            with mock.patch("os.getpid", return_value=os.getpid() + 1):
                transport(request(server.url))
        self.assertEqual(server.connections, 2)

    def test_errors_are_answers(self):
        with Loopback(lambda x: x.send(400, b"Invalid session_id")) as server:
            response = self.transport()(request(server.url))
        self.assertEqual((response.status, response.body), (400, "Invalid session_id"))


class TestHoldsTheDeadline(TransportCase):
    def assertWithinBudget(self, started):
        self.assertLess(time.monotonic() - started, BUDGET + 0.25)

    def test_a_body_sent_a_byte_at_a_time(self):
        with Loopback(lambda x: x.trickle(b'{"session_id": null, "actions": []}', 0.05)) as server:
            started = time.monotonic()
            with self.assertRaises(TransportError) as caught:
                self.transport()(request(server.url))
        self.assertWithinBudget(started)
        self.assertIn("timed out", str(caught.exception))

    def test_a_server_that_never_answers(self):
        with Loopback(lambda x: None) as server:
            started = time.monotonic()
            with self.assertRaises(TransportError):
                self.transport()(request(server.url))
        self.assertWithinBudget(started)

    def test_a_name_lookup_that_hangs(self):
        real = socket.getaddrinfo

        def slow(*args, **kwargs):
            time.sleep(BUDGET + 0.5)
            return real(*args, **kwargs)

        with mock.patch("socket.getaddrinfo", slow):
            started = time.monotonic()
            with self.assertRaises(TransportError) as caught:
                self.transport()(request("http://example.invalid"))
        self.assertWithinBudget(started)
        self.assertIn("name lookup", str(caught.exception))

    def test_a_refused_connection_fails_at_once(self):
        started = time.monotonic()
        with self.assertRaises(TransportError) as caught:
            self.transport()(request("http://127.0.0.1:{0}".format(free_port())))
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertIn("connection failed", str(caught.exception))

    def test_the_connection_of_a_timed_out_call_is_not_reused(self):
        replies = iter(["silent", "ok"])

        def respond(x):
            if next(replies) == "ok":
                x.send()

        with Loopback(respond) as server:
            transport = self.transport()
            with self.assertRaises(TransportError):
                transport(request(server.url))
            self.assertEqual(transport(request(server.url)).status, 200)
        self.assertEqual(server.connections, 2)


class TestUrllibTransportClosesErrors(unittest.TestCase):
    def test_no_resource_warning_on_a_4xx(self):
        with Loopback(lambda x: x.send(401, b"Invalid API key", ["Connection: close"])) as server:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                response = urllib_transport(request(server.url, timeout=2))
                gc.collect()
        self.assertEqual(response.status, 401)
        self.assertEqual([w for w in caught if issubclass(w.category, ResourceWarning)], [])


if __name__ == "__main__":
    unittest.main()
