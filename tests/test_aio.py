"""AsyncClient and its transport.

The client is the sync one's rules awaited, so these check that the rules made
it across - fail open, fail loud, the retry, the session - plus what only async
has: stores and callbacks that are coroutines, and a deadline that holds even
around a transport that ignores its own. The transport is checked against
servers on 127.0.0.1, like the sync one.
"""

from __future__ import annotations

import asyncio
import time
import unittest

from personyze import (
    AsyncClient,
    AsyncPooledTransport,
    AuthError,
    ConfigurationError,
    MemorySessionStore,
    ThrottledError,
    TransportError,
)
from personyze.transport import HttpRequest

from .loopback import Loopback
from .support import API_KEY, FakeTransport, ok, status

NOW = 1_800_000_000.0
SESSION = "1800000000 42 7 1 1800000000 0 491 0"


class AsyncFake:
    """FakeTransport, awaited."""

    def __init__(self, *outcomes, delay=0.0):
        self.fake = FakeTransport(*outcomes)
        self.delay = delay

    async def __call__(self, request):
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.fake(request)


class AsyncStore:
    def __init__(self):
        self.data = {}

    async def load(self, key):
        await asyncio.sleep(0)
        return self.data.get(key)

    async def save(self, key, session_id):
        await asyncio.sleep(0)
        self.data[key] = session_id


def client(transport, **kwargs):
    kwargs.setdefault("session_store", MemorySessionStore())
    kwargs.setdefault("on_error", lambda exc: None)
    kwargs.setdefault("wall_clock", lambda: NOW)
    return AsyncClient(API_KEY, transport=transport, **kwargs)


def run(coro):
    return asyncio.run(coro)


class TestAsyncClient(unittest.TestCase):
    def test_decide_then_report_in_one_session(self):
        transport = AsyncFake(ok({"session_id": SESSION, "actions": [{"id": 88}]}))
        c = client(transport)

        async def go():
            d = await c.decide(42, "doc")
            await c.report_executed(42, 88)
            return d

        d = run(go())
        self.assertTrue(d.has(88))
        self.assertEqual(transport.fake.body(0)["commands"], [["Navigate", "doc"]])
        self.assertEqual(transport.fake.body(1)["session_id"], SESSION)
        self.assertNotIn("new_session", transport.fake.body(1))

    def test_an_async_session_store(self):
        store = AsyncStore()
        transport = AsyncFake(ok({"session_id": SESSION}))
        c = client(transport, session_store=store)
        run(c.decide(42, "doc"))
        run(c.decide(42, "doc2"))
        self.assertEqual(store.data["42"], SESSION)
        self.assertEqual(transport.fake.body(1)["session_id"], SESSION)

    def test_fails_open_and_awaits_a_coroutine_on_error(self):
        heard = []

        async def on_error(exc):
            await asyncio.sleep(0)
            heard.append(exc)

        d = run(client(AsyncFake(TransportError("connection failed: refused")), on_error=on_error).decide(1, "doc"))
        self.assertTrue(d.failed)
        self.assertEqual([e.operation for e in heard], ["decide"])
        self.assertEqual(heard[0].user_id, 1)

    def test_fails_loud_on_401(self):
        with self.assertRaises(AuthError):
            run(client(AsyncFake(status(401, "Invalid API key"))).decide(1, "doc"))

    def test_429_fails_open_without_a_retry(self):
        transport = AsyncFake(status(429, "Tracking is paused"))
        d = run(client(transport).decide(1, "doc"))
        self.assertIsInstance(d.error, ThrottledError)
        self.assertEqual(transport.fake.calls, 1)

    def test_one_retry_on_503(self):
        transport = AsyncFake(status(503, ""), ok({"actions": [{"id": 5}]}))
        self.assertTrue(run(client(transport).decide(1, "doc")).has(5))
        self.assertEqual(transport.fake.calls, 2)

    def test_the_budget_holds_around_a_transport_that_ignores_it(self):
        started = time.monotonic()
        d = run(client(AsyncFake(ok(), delay=5), timeout=0.2).decide(1, "doc"))
        self.assertLess(time.monotonic() - started, 0.6)
        self.assertTrue(d.failed)

    def test_the_same_refusals(self):
        c = client(AsyncFake(ok()))
        with self.assertRaises(ConfigurationError):
            run(c.decide(None, "doc"))
        with self.assertRaises(ConfigurationError):
            run(c.decide(1, "doc", devise_type="phone"))

    def test_helpers_and_content_endpoints(self):
        transport = AsyncFake(ok())
        c = client(transport)

        async def go():
            await c.report_closed(1, 88)
            await c.report_purchase(1, "SKU", action_id=88)
            await c.set_profile(1, {"plan": "pro"})
            await c.track(1, [])

        run(go())
        self.assertEqual(
            [transport.fake.commands(i) for i in range(3)],
            [[["action status", 88, "close"]], [["Product Purchased", "SKU", "action_id", 88]], [["User Profile", "plan", "pro"]]],
        )
        rows = [{"id": 240}]
        self.assertEqual(run(client(AsyncFake(ok(rows))).actions([240])), rows)  # type: ignore[arg-type]
        self.assertEqual(run(client(AsyncFake(status(200, "<script></script>"))).tracker_code()), "<script></script>")

    def test_repr_hides_the_key(self):
        self.assertNotIn(API_KEY, repr(AsyncClient(API_KEY)))
        self.assertIn("AsyncClient", repr(AsyncClient(API_KEY)))


def call(transport, url, timeout=0.4):
    return transport(HttpRequest("POST", url + "/rest/tracker-v1", {"Content-Type": "application/json"}, b"{}", timeout))


def closing(transport, coro):
    """Run ``coro``, then close the transport's connections before the loop goes."""

    async def go():
        try:
            return await coro
        finally:
            await transport.aclose()

    return asyncio.run(go())


class TestAsyncPooledTransport(unittest.TestCase):
    def test_keeps_one_connection(self):
        with Loopback(lambda x: x.send(body=b'{"n": %d}' % x.number)) as server:
            transport = AsyncPooledTransport()

            async def go():
                return [(await call(transport, server.url)).body for _ in range(3)]

            self.assertEqual(closing(transport, go()), ['{"n": 1}', '{"n": 2}', '{"n": 3}'])
        self.assertEqual(server.connections, 1)

    def test_chunked_and_close_delimited_bodies(self):
        def respond(x):
            if x.number == 1:
                x.sock.sendall(b"HTTP/1.1 200 X\r\nTransfer-Encoding: chunked\r\n\r\n4\r\n{\"a\"\r\n3\r\n: 1\r\n1\r\n}\r\n0\r\n\r\n")
            else:
                x.sock.sendall(b"HTTP/1.1 200 X\r\nConnection: close\r\n\r\n{\"b\": 2}")
                x.sock.shutdown(2)

        with Loopback(respond) as server:
            transport = AsyncPooledTransport()

            async def go():
                return (await call(transport, server.url)).body, (await call(transport, server.url)).body

            self.assertEqual(closing(transport, go()), ('{"a": 1}', '{"b": 2}'))

    def test_a_trickled_body_times_out_within_the_budget(self):
        with Loopback(lambda x: x.trickle(b'{"session_id": null, "actions": []}', 0.05)) as server:
            started = time.monotonic()
            with self.assertRaises(TransportError) as caught:
                transport = AsyncPooledTransport()
                closing(transport, call(transport, server.url))
        self.assertLess(time.monotonic() - started, 0.7)
        self.assertIn("timed out", str(caught.exception))

    def test_a_connection_closed_while_idle_is_replaced(self):
        with Loopback(lambda x: x.send(), close_after=1) as server:
            transport = AsyncPooledTransport()

            async def go():
                await call(transport, server.url)
                await asyncio.sleep(0.05)
                return (await call(transport, server.url)).status

            self.assertEqual(closing(transport, go()), 200)
        self.assertEqual(server.connections, 2)

    def test_each_event_loop_has_its_own_connections(self):
        # A stream belongs to the loop that opened it; asyncio.run() makes a new one.
        with Loopback(lambda x: x.send()) as server:
            transport = AsyncPooledTransport()
            closing(transport, call(transport, server.url))
            self.assertEqual(closing(transport, call(transport, server.url)).status, 200)
        self.assertEqual(server.connections, 2)


if __name__ == "__main__":
    unittest.main()
