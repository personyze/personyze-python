"""The defects an independent review of the transports and integrations found,
each reproduced and then pinned here (2026-10-23).
"""

from __future__ import annotations

import asyncio
import gc
import os
import socket
import threading
import unittest
import warnings
from io import BytesIO

from personyze import AsyncClient, DjangoSessionStore, TransportError
from personyze.aio import AsyncPooledTransport
from personyze.contrib.asgi import PersonyzeASGI, scope_view
from personyze.contrib.wsgi import PersonyzeWSGI
from personyze.sessions import server_user_id
from personyze.transport import HttpRequest, PooledTransport

from .loopback import Loopback
from .support import API_KEY, AsyncRouted
from .test_web import client, routed


def post(url, body=b"{}", timeout=1.0):
    return HttpRequest("POST", url + "/rest/tracker-v1", {"Content-Type": "application/json"}, body, timeout)


def read_then_close(x):
    """Answer the first request; read the second and close without a word."""
    if x.number == 1:
        x.send()
    else:
        x.sock.shutdown(socket.SHUT_RDWR)


class TestNeverSentTwice(unittest.TestCase):
    """A request the server read must not go out again from the transport: it
    resent a purchase the server had read and then closed on, and with the
    client's own retry one decide() reached the server four times."""

    def test_sync(self):
        with Loopback(read_then_close) as server:
            transport = PooledTransport()
            self.addCleanup(transport.close)
            transport(post(server.url, b"navigate"))
            with self.assertRaises(TransportError):
                transport(post(server.url, b"purchase"))
        self.assertEqual(server.requests, 2)

    def test_async(self):
        with Loopback(read_then_close) as server:
            transport = AsyncPooledTransport()

            async def go():
                try:
                    await transport(post(server.url, b"navigate"))
                    with self.assertRaises(TransportError):
                        await transport(post(server.url, b"purchase"))
                finally:
                    await transport.aclose()

            asyncio.run(go())
        self.assertEqual(server.requests, 2)


class TestAsyncTransportLetsLoopsGo(unittest.TestCase):
    def test_a_closed_loops_connections_are_closed_and_forgotten(self):
        # Each asyncio.run() is a new loop: a WeakKeyDictionary kept every one.
        with Loopback(lambda x: x.send()) as server:
            transport = AsyncPooledTransport()
            for _ in range(20):
                asyncio.run(transport(post(server.url)))
            self.assertLessEqual(len(transport._pools), 1)
            asyncio.run(transport.aclose())
        # Their sockets are closed already; asyncio still warns as it collects
        # the stream objects of a closed loop. Collected here, so the warnings
        # do not land in another test's count.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            gc.collect()

    def test_a_truncated_chunked_body_is_an_error(self):
        def respond(x):
            x.sock.sendall(b"HTTP/1.1 200 X\r\nTransfer-Encoding: chunked\r\n\r\n5\r\n<scri\r\n")
            x.sock.shutdown(socket.SHUT_RDWR)

        with Loopback(respond) as server:
            with self.assertRaises(TransportError):
                asyncio.run(AsyncPooledTransport()(post(server.url)))


@unittest.skipUnless(hasattr(os, "fork"), "no fork here")
class TestForkedWorker(unittest.TestCase):
    def test_a_forked_child_has_working_threads(self):
        # The parent's executors had threads; the child inherited their count,
        # not the threads, and its name lookups and page decisions never ran.
        from personyze import web

        with Loopback(lambda x: x.send()) as server:
            parent = PooledTransport()
            self.addCleanup(parent.close)
            parent(post(server.url))
            web._POOL.submit(lambda: None).result()
            pid = os.fork()
            if pid == 0:  # pragma: no cover - the child
                code = 1
                try:
                    if PooledTransport()(post(server.url)).status == 200 and web._POOL.submit(lambda: 7).result(timeout=2) == 7:
                        code = 0
                finally:
                    os._exit(code)
            _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else status >> 8, 0)


class AsyncOnlySession(dict):
    """A Django session whose synchronous access is refused, as in an async view."""

    def get(self, *args):
        raise RuntimeError("You cannot call this from an async context")

    def __setitem__(self, key, value):
        raise RuntimeError("You cannot call this from an async context")

    async def aget(self, key, default=None):
        return dict.get(self, key, default)

    async def aset(self, key, value):
        dict.__setitem__(self, key, value)


class TestDjangoSessionStoreInAsyncCode(unittest.TestCase):
    def test_async_client_uses_aget_and_aset(self):
        session = AsyncOnlySession()
        store = object.__new__(DjangoSessionStore)
        store._session = session
        store._name = "personyze_session_id"
        errors = []
        transport = routed(decision={"session_id": "1800000000 7 2 1 1800000000 0 491 0", "actions": []})
        c = AsyncClient(API_KEY, transport=AsyncRouted(transport), session_store=store, on_error=errors.append, wall_clock=lambda: 1_800_000_000.0)
        asyncio.run(c.decide(7, "doc"))
        asyncio.run(c.decide(7, "doc2"))
        self.assertEqual(errors, [])
        self.assertEqual(dict.get(session, "personyze_session_id"), "1800000000 7 2 1 1800000000 0 491 0")
        self.assertEqual(transport.bodies()[1]["session_id"], "1800000000 7 2 1 1800000000 0 491 0")


class TestAsgi(unittest.TestCase):
    def test_root_path_is_not_counted_twice(self):
        # uvicorn puts root_path into path; adding it again named /shop/cart /shop/shop/cart.
        scope = {"type": "http", "scheme": "https", "root_path": "/shop", "path": "/shop/cart", "query_string": b"", "headers": [(b"host", b"example.com")]}
        self.assertEqual(scope_view(scope).url, "https://example.com/shop/cart")

    def test_a_pathsend_does_not_overtake_the_held_start(self):
        sent = []

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/html")]})
            await send({"type": "http.response.pathsend", "path": "/tmp/page.html"})

        async def record(message):
            sent.append(message["type"])

        middleware = PersonyzeASGI(app, client=AsyncClient(API_KEY, transport=AsyncRouted(routed())), inject=True)
        scope = {"type": "http", "method": "GET", "scheme": "http", "path": "/", "query_string": b"", "headers": [(b"host", b"x"), (b"accept", b"text/html")]}
        asyncio.run(middleware(scope, None, record))
        self.assertEqual(sent, ["http.response.start", "http.response.pathsend"])


class TestWsgi(unittest.TestCase):
    def test_an_error_replacing_a_held_200_goes_out_once(self):
        import sys

        def app(environ, start_response):
            start_response("200 OK", [("Content-Type", "text/html")])
            try:
                raise ValueError("while rendering")
            except ValueError:
                start_response("500 Internal Server Error", [("Content-Type", "text/html")], sys.exc_info())
            return [b"<p>error page</p>"]

        calls = []

        def start_response(status, headers, exc_info=None):
            calls.append(status)
            return lambda data: None

        middleware = PersonyzeWSGI(app, client=client(routed()), inject=True)
        environ = {"REQUEST_METHOD": "GET", "PATH_INFO": "/", "QUERY_STRING": "", "SERVER_NAME": "x", "SERVER_PORT": "80", "HTTP_HOST": "x", "wsgi.url_scheme": "http", "wsgi.input": BytesIO(b""), "HTTP_ACCEPT": "text/html"}
        body = b"".join(middleware(environ, start_response))
        self.assertEqual(calls, ["500 Internal Server Error"])
        self.assertEqual(body, b"<p>error page</p>")

    def test_the_session_is_written_on_the_requests_thread(self):
        # The page's decision saves on a pool thread; the store - a Django
        # session, a store of your own - was written from there, mid-view.
        writes = []

        class Store:
            def load(self, environ):
                return None

            def save(self, environ, session_id):
                writes.append((session_id, threading.get_ident()))

        def app(environ, start_response):
            environ["personyze"].page
            start_response("200 OK", [("Content-Type", "text/html")])
            return [b"<html><body></body></html>"]

        middleware = PersonyzeWSGI(app, client=client(routed()), inject=True, session=Store())
        environ = {"REQUEST_METHOD": "GET", "PATH_INFO": "/", "QUERY_STRING": "", "SERVER_NAME": "x", "SERVER_PORT": "80", "HTTP_HOST": "x", "wsgi.url_scheme": "http", "wsgi.input": BytesIO(b""), "HTTP_ACCEPT": "text/html"}
        b"".join(middleware(environ, lambda status, headers, exc_info=None: None))
        self.assertEqual([thread for _, thread in writes], [threading.get_ident()])


class TestServerUserIdIsJavascripts(unittest.TestCase):
    def test_digits_and_spaces_are_javascripts(self):
        # Python reads other scripts' digits; JavaScript's Number() does not.
        self.assertNotEqual(server_user_id("١٢٣"), 123)
        # JavaScript trims a BOM; Python's strip() does not.
        self.assertEqual(server_user_id("﻿12"), 12)
        # Python trims \x1c; JavaScript does not.
        self.assertNotEqual(server_user_id("\x1c12"), 12)


if __name__ == "__main__":
    unittest.main()
