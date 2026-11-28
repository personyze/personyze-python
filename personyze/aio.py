"""The same client for ``asyncio``: FastAPI, Starlette, Django's async views, aiohttp.

Calling the synchronous :class:`~personyze.Client` from async code works and is
wrong: the call blocks the event loop, and with it every other request that loop
is serving. Measured: one ``decide()`` froze a loop for 284 ms - the whole round
trip. :class:`AsyncClient` awaits instead.

Same constructor, same rules, same answers as :class:`~personyze.Client` (both
are built on one base class, so the failure policy, the session rule and the
wire format cannot drift apart); every call is a coroutine. Session stores may
be the ordinary synchronous ones or have ``async`` ``load``/``save`` - a Redis
or database store usually will.

No dependency: the default transport speaks HTTP/1.1 over ``asyncio`` streams,
keeps its connections, and holds every attempt to its time budget.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import ssl
import threading
import time
import weakref
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import urlsplit

from .client import (
    _ClientBase,
    _profile_command,
    _purchase_command,
    ACTION_COLUMNS,
    PLACEHOLDER_COLUMNS,
    Command,
    UserId,
)
from .decisions import Decisions
from .errors import AuthError, BadRequestError, PersonyzeError, TransportError
from .transport import HttpRequest, HttpResponse, _decode
from .sessions import visitor_of
from .visitor_ids import AnonymousId

__all__ = ["AsyncClient", "AsyncPooledTransport", "default_async_transport"]

_MAX_HEADERS = 100
_HEX = re.compile(rb"[0-9A-Fa-f]{1,16}")


class _AsyncConnection:
    __slots__ = ("reader", "writer", "idle_since")

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self.idle_since = time.monotonic()

    def close(self) -> None:
        try:
            self.writer.close()
        except Exception:  # pragma: no cover - already closed
            pass

    def abandon(self) -> None:
        """Close the socket of a connection whose event loop is closed.

        ``writer.close()`` needs a live loop. Left to the garbage collector the
        socket stayed open until a collection - one per ``asyncio.run()`` or per
        request of an async view under asgiref, enough to run a process out of
        file descriptors. asyncio hands out only a wrapper of the socket, without
        ``close()``; the socket inside it is closed, so a later collection cannot
        close a descriptor number reused by then.
        """
        wrapper = self.writer.get_extra_info("socket")
        raw = getattr(wrapper, "_sock", None)
        if raw is not None:
            try:
                raw.close()
            except OSError:  # pragma: no cover
                pass

    @property
    def usable(self) -> bool:
        """Kept, and the far end has not closed it while it was idle. Checked before
        anything is sent on it: once a request is written, a failure cannot tell
        whether the server read it, and a write is never sent twice."""
        return not self.writer.is_closing() and not self.reader.at_eof()


class AsyncPooledTransport:
    """HTTPS over ``asyncio`` streams, connections kept, every attempt held to its time.

    ``asyncio.wait_for`` bounds the whole attempt - name lookup, connect, TLS,
    request, headers and body - and cancels it at the deadline, closing its
    connection. Connections are kept per event loop: a stream belongs to the loop
    that opened it. Those of a loop that has closed are closed on the next call
    from any loop.

    A request is sent once: a kept connection the far end closed while idle is
    left before anything is written on it, and any failure after that is the
    request's own - the client's retry rule decides.
    """

    def __init__(
        self,
        *,
        max_idle: int = 8,
        max_idle_seconds: float = 30.0,
        ssl_context: Optional[ssl.SSLContext] = None,
    ) -> None:
        self._max_idle = max_idle
        self._max_idle_seconds = max_idle_seconds
        self._context = ssl_context or ssl.create_default_context()
        self._lock = threading.Lock()
        # Keyed by the loop itself, and purged of closed loops on every call. A
        # WeakKeyDictionary never let go: its values - streams, their transport -
        # hold the loop, so every loop and its sockets stayed for good.
        self._pools: Dict[asyncio.AbstractEventLoop, Dict[Tuple[str, str, int], List[_AsyncConnection]]] = {}
        _TRANSPORTS.add(self)

    async def __call__(self, request: HttpRequest) -> HttpResponse:
        try:
            return await asyncio.wait_for(self._attempt(request), timeout=max(0.001, request.timeout))
        except asyncio.TimeoutError:
            raise TransportError("request timed out") from None

    async def aclose(self) -> None:
        """Close the idle connections of the running loop - at shutdown (a FastAPI
        lifespan, say), so none is left open when the loop closes - and those of
        every loop that has closed already."""
        loop = asyncio.get_running_loop()
        self._pool()  # closes those of closed loops
        with self._lock:
            pool = self._pools.pop(loop, None) or {}
        for idle in pool.values():
            for conn in idle:
                conn.close()
                try:
                    await conn.writer.wait_closed()
                except Exception:  # pragma: no cover - already gone
                    pass

    async def _attempt(self, request: HttpRequest) -> HttpResponse:
        url = urlsplit(request.url)
        if url.scheme not in ("https", "http") or not url.hostname:
            raise TransportError("cannot request {0!r}".format(url.scheme + "://" + (url.hostname or "")))
        port = url.port or (443 if url.scheme == "https" else 80)
        key = (url.scheme, url.hostname, port)
        target = (url.path or "/") + ("?" + url.query if url.query else "")
        host = url.hostname if port == (443 if url.scheme == "https" else 80) else "{0}:{1}".format(url.hostname, port)
        head = ["{0} {1} HTTP/1.1".format(request.method, target), "Host: " + host]
        for name, value in request.headers.items():
            head.append("{0}: {1}".format(name, value))
        if request.body is not None:
            head.append("Content-Length: {0}".format(len(request.body)))
        head.append("Connection: keep-alive")
        data = ("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + (request.body or b"")

        conn = self._take(key) or await self._connect(url.scheme, url.hostname, port)
        done = False
        try:
            status, body, keep = await self._exchange(conn, data, request.method)
            done = True
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError) as exc:
            raise TransportError("connection failed: {0}".format(exc or type(exc).__name__)) from None
        finally:
            # Cancelled at the deadline, or failed: the connection is in an
            # unknown state and must not be handed to the next request.
            if not done:
                conn.close()
        if keep:
            self._give(key, conn)
        else:
            conn.close()
        return HttpResponse(status, _decode(body))

    async def _connect(self, scheme: str, host: str, port: int) -> _AsyncConnection:
        try:
            if scheme == "https":
                reader, writer = await asyncio.open_connection(host, port, ssl=self._context, server_hostname=host)
            else:
                reader, writer = await asyncio.open_connection(host, port)
        except OSError as exc:
            raise TransportError("connection failed: {0}".format(exc)) from None
        return _AsyncConnection(reader, writer)

    async def _exchange(self, conn: _AsyncConnection, data: bytes, method: str) -> Tuple[int, bytes, bool]:
        conn.writer.write(data)
        await conn.writer.drain()
        line = await conn.reader.readline()
        if not line:
            raise TransportError("connection failed: the server closed the connection without answering")
        while True:
            version, status = _status_line(line)
            headers = await _read_headers(conn.reader)
            # 1xx answers are interim: the real one follows.
            if 100 <= status < 200 and status != 101:
                line = await conn.reader.readline()
                continue
            break
        connection = headers.get("connection", "").lower()
        keep = (version == "HTTP/1.1" and "close" not in connection) or (version == "HTTP/1.0" and "keep-alive" in connection)
        if method == "HEAD" or status in (204, 304):
            return status, b"", keep
        if "chunked" in headers.get("transfer-encoding", "").lower():
            return status, await _read_chunked(conn.reader), keep
        if "content-length" in headers:
            length = int(headers["content-length"])
            if length < 0:
                raise ValueError("a negative Content-Length")
            return status, await conn.reader.readexactly(length), keep
        # Neither length nor chunks: the body ends when the connection does.
        return status, await conn.reader.read(), False

    def _pool(self) -> Dict[Tuple[str, str, int], List[_AsyncConnection]]:
        loop = asyncio.get_running_loop()
        dead: List[_AsyncConnection] = []
        with self._lock:
            for other in [other for other in self._pools if other is not loop and other.is_closed()]:
                for idle in self._pools.pop(other).values():
                    dead.extend(idle)
            pool = self._pools.setdefault(loop, {})
        for conn in dead:
            conn.abandon()
        return pool

    def _take(self, key: Tuple[str, str, int]) -> Optional[_AsyncConnection]:
        idle = self._pool().get(key) or []
        now = time.monotonic()
        while idle:
            conn = idle.pop()
            if conn.usable and now - conn.idle_since <= self._max_idle_seconds:
                return conn
            conn.close()
        return None

    def _give(self, key: Tuple[str, str, int], conn: _AsyncConnection) -> None:
        conn.idle_since = time.monotonic()
        idle = self._pool().setdefault(key, [])
        if len(idle) < self._max_idle:
            idle.append(conn)
        else:
            conn.close()


def _status_line(line: bytes) -> Tuple[str, int]:
    parts = line.decode("latin-1").strip().split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/") or not parts[1].isdigit():
        raise ValueError("not an HTTP status line: {0!r}".format(line[:60]))
    return parts[0], int(parts[1])


async def _read_headers(reader: asyncio.StreamReader) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for _ in range(_MAX_HEADERS + 1):
        line = await reader.readline()
        if line in (b"\r\n", b"\n"):
            return headers
        if not line:
            raise ValueError("the headers ended early")
        name, _, value = line.decode("latin-1").partition(":")
        name = name.strip().lower()
        headers[name] = (headers[name] + ", " + value.strip()) if name in headers else value.strip()
    raise ValueError("too many headers")


async def _read_chunked(reader: asyncio.StreamReader) -> bytes:
    """A chunked body, refused unless it is whole.

    The end of the stream used to read as the last chunk: a body cut off mid-way
    came back as a 200 with half of it - a tag snippet cut short would have been
    cached for an hour and put on every page.
    """
    out = bytearray()
    while True:
        size_line = await reader.readline()
        if not size_line.endswith(b"\n"):
            raise ValueError("the body ended early")
        field = size_line.split(b";", 1)[0].strip()
        if not _HEX.fullmatch(field):
            raise ValueError("not a chunk size: {0!r}".format(field[:20]))
        size = int(field, 16)
        if size == 0:
            # Trailers, then the blank line.
            while True:
                line = await reader.readline()
                if not line:
                    raise ValueError("the body ended early")
                if line in (b"\r\n", b"\n"):
                    return bytes(out)
        out += await reader.readexactly(size)
        if await reader.readexactly(2) != b"\r\n":
            raise ValueError("a chunk without its end")


_DEFAULT: Optional[AsyncPooledTransport] = None
_DEFAULT_LOCK = threading.Lock()
_TRANSPORTS: "weakref.WeakSet[AsyncPooledTransport]" = weakref.WeakSet()


def _after_fork_in_child() -> None:
    """A forked child keeps none of the parent's loops, and a lock another thread
    held at the fork stays held in it: fresh locks, and no connections."""
    global _DEFAULT_LOCK
    _DEFAULT_LOCK = threading.Lock()
    for transport in list(_TRANSPORTS):
        transport._lock = threading.Lock()
        transport._pools = {}


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


def default_async_transport() -> AsyncPooledTransport:
    """The process-wide :class:`AsyncPooledTransport` every async client uses unless given another."""
    global _DEFAULT
    with _DEFAULT_LOCK:
        if _DEFAULT is None:
            _DEFAULT = AsyncPooledTransport()
        return _DEFAULT


async def _maybe(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class AsyncClient(_ClientBase):
    """:class:`~personyze.Client` for ``asyncio``. Every call is a coroutine.

    ::

        personyze = AsyncClient(os.environ["PERSONYZE_API_KEY"], session_store=store)

        @app.get("/checkout")
        async def checkout(request):
            decisions = await personyze.decide(user_id, "urn:personyze:doc:checkout")
            if decisions.has(88):
                await personyze.report_executed(user_id, 88)

    The constructor takes what :class:`~personyze.Client` takes. ``transport``
    is an async callable (``HttpRequest`` in, ``HttpResponse`` out); every
    attempt is also held to the remaining budget here, so a transport that
    ignores its timeout still cannot hold the page. ``on_error`` may be a plain
    function or a coroutine function.
    """

    @staticmethod
    def _default_transport() -> Any:
        return default_async_transport()

    async def decide(
        self,
        user_id: UserId,
        document: str,
        *,
        commands: Optional[Sequence[Command]] = None,
        new_session: Optional[bool] = None,
        handoff: Optional[Mapping[str, Any]] = None,
        extra: Optional[Mapping[str, Any]] = None,
        **context: Any,
    ) -> Decisions:
        """See :meth:`personyze.Client.decide`."""
        user_id = self._check_user_id(user_id)
        payload = self._context_payload(context, extra)
        batch: List[Any] = list(commands or [])
        batch.append(["Navigate", document])
        return await self._exchange(user_id, batch, payload, new_session, self._handoff_payload(handoff), operation="decide")

    async def report_executed(self, user_id: UserId, action_id: Union[int, str]) -> Decisions:
        """See :meth:`personyze.Client.report_executed`."""
        return await self._status(user_id, action_id, "executed", "report_executed")

    async def report_engaged(self, user_id: UserId, action_id: Union[int, str]) -> Decisions:
        """See :meth:`personyze.Client.report_engaged` - the Clicks criterion only."""
        return await self._status(user_id, action_id, "target", "report_engaged")

    async def report_closed(self, user_id: UserId, action_id: Union[int, str]) -> Decisions:
        """See :meth:`personyze.Client.report_closed`."""
        return await self._status(user_id, action_id, "close", "report_closed")

    async def report_purchase(
        self,
        user_id: UserId,
        product_id: str,
        *,
        action_id: Optional[Union[int, str]] = None,
        quantity: Optional[int] = None,
    ) -> Decisions:
        """See :meth:`personyze.Client.report_purchase`."""
        user_id = self._check_user_id(user_id)
        return await self._exchange(user_id, [_purchase_command(product_id, action_id, quantity)], {}, None, None, operation="report_purchase")

    async def set_profile(self, user_id: UserId, fields: Mapping[str, Any]) -> Decisions:
        """See :meth:`personyze.Client.set_profile`."""
        user_id = self._check_user_id(user_id)
        command = _profile_command(fields)
        if command is None:
            return Decisions.empty()
        return await self._exchange(user_id, [command], {}, None, None, operation="set_profile")

    async def track(
        self,
        user_id: UserId,
        commands: Sequence[Command],
        *,
        new_session: Optional[bool] = None,
        extra: Optional[Mapping[str, Any]] = None,
        **context: Any,
    ) -> Decisions:
        """See :meth:`personyze.Client.track`."""
        user_id = self._check_user_id(user_id)
        payload = self._context_payload(context, extra)
        if not commands:
            return Decisions.empty()
        return await self._exchange(user_id, list(commands), payload, new_session, None, operation="track")

    async def verdict(self, condition_id: Union[int, str]) -> Dict[str, Any]:
        """See :meth:`personyze.Client.verdict`. Raises on failure."""
        return await self._get(self._verdict_url(condition_id), "verdict", "object")

    async def actions(self, ids: Sequence[int]) -> List[Dict[str, Any]]:
        """See :meth:`personyze.Client.actions`. Raises on failure."""
        url = self._ids_url("actions", ids, ACTION_COLUMNS)
        return await self._get(url, "actions", "array", report=False) if url else []

    async def placeholders(self, ids: Sequence[int], columns: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        """See :meth:`personyze.Client.placeholders`. Raises on failure."""
        url = self._ids_url("placeholders", ids, columns or PLACEHOLDER_COLUMNS)
        return await self._get(url, "placeholders", "array", report=False) if url else []

    async def tracker_code(self) -> str:
        """See :meth:`personyze.Client.tracker_code`. Raises on failure."""
        return await self._get("{0}/rest/tracker_code".format(self._base_url), "tracker_code", "text", report=False)

    # -- internals ---------------------------------------------------------

    async def _status(self, user_id: UserId, action_id: Union[int, str], status: str, operation: str) -> Decisions:
        user_id = self._check_user_id(user_id)
        return await self._exchange(user_id, [["action status", action_id, status]], {}, None, None, operation=operation)

    async def _exchange(
        self,
        user_id: UserId,
        commands: List[Any],
        payload: Dict[str, Any],
        new_session: Optional[bool],
        handoff: Optional[Dict[str, str]],
        *,
        operation: str,
    ) -> Decisions:
        deadline = self._clock() + self._timeout  # one budget for the wait and the call
        mine = await self._ahold(user_id, deadline)
        try:
            return await self._exchange_held(user_id, commands, payload, new_session, handoff, operation=operation, deadline=deadline)
        finally:
            if mine is not None:
                if user_id._pending is mine:  # type: ignore[union-attr]
                    user_id._pending = None  # type: ignore[union-attr]
                if not mine.done():
                    mine.set_result(None)

    async def _ahold(self, user_id: UserId, deadline: float) -> "Optional[asyncio.Future[None]]":
        """:meth:`~personyze.Client._hold` for coroutines: wait for a call already
        naming this new visitor, then, if it is still new, be the one naming it -
        the future returned is resolved when this call is done. ``asyncio.gather``
        of two calls for a new guest sent both with ``pz_visitor_new``."""
        if not isinstance(user_id, AnonymousId):
            return None
        loop = asyncio.get_running_loop()
        while user_id.new:
            waiting = user_id._pending
            if waiting is None or waiting.done() or waiting.get_loop() is not loop:
                mine: "asyncio.Future[None]" = loop.create_future()
                user_id._pending = mine
                return mine
            remaining = deadline - self._clock()
            if remaining <= 0:
                return None
            await asyncio.wait({waiting}, timeout=remaining)
        return None

    async def _exchange_held(
        self,
        user_id: UserId,
        commands: List[Any],
        payload: Dict[str, Any],
        new_session: Optional[bool],
        handoff: Optional[Dict[str, str]],
        *,
        operation: str,
        deadline: float,
    ) -> Decisions:
        key = str(user_id)
        sent = visitor_of(user_id)  # before an answer can name another
        stored = self._owned_session(await self._load_session(key, user_id), user_id)
        body = self._body(user_id, stored, commands, payload, new_session, handoff)
        url = "{0}/rest/tracker-v1".format(self._base_url)
        try:
            raw = await self._request("POST", url, body, operation=operation, is_write=self._is_write(commands), expect="object", deadline=deadline)
        except (AuthError, BadRequestError) as exc:
            await self._report(self._tag(exc, operation, user_id))
            if self._raise_config_errors:
                raise
            return Decisions.failure(exc)
        except TransportError as exc:
            await self._report(self._tag(exc, operation, user_id))
            return Decisions.failure(exc)
        decisions = Decisions(raw)
        key = self._heard(user_id, decisions)
        if decisions.session_id:
            await self._save_session(key, decisions.session_id, user_id)
        unlogged = self._unlogged(sent, commands, decisions, operation)
        if unlogged is not None:
            await self._report(self._tag(unlogged, operation, user_id))
            return Decisions(raw, unlogged)
        return decisions

    async def _get(self, url: str, operation: str, expect: str, report: bool = True) -> Any:
        try:
            return await self._request("GET", url, None, operation=operation, is_write=False, expect=expect)
        except PersonyzeError as exc:
            if report:
                await self._report(self._tag(exc, operation, None))
            raise

    async def _report(self, exc: PersonyzeError) -> None:
        result = self._report_error(exc)
        if inspect.isawaitable(result):
            try:
                await result
            except Exception:  # pragma: no cover - defensive, as _report_error
                pass

    async def _load_session(self, key: str, user_id: UserId) -> Optional[str]:
        # `aload`/`asave` first: a store with both (DjangoSessionStore) has a
        # synchronous load that must not run in async code.
        store = self._session_store
        try:
            return await (store.aload(key) if hasattr(store, "aload") else _maybe(store.load(key)))
        except Exception as exc:
            await self._report(self._tag(TransportError("session store load failed: {0}".format(exc)), "session", user_id))
            return None

    async def _save_session(self, key: str, session_id: str, user_id: UserId) -> None:
        store = self._session_store
        try:
            await (store.asave(key, session_id) if hasattr(store, "asave") else _maybe(store.save(key, session_id)))
        except Exception as exc:
            await self._report(self._tag(TransportError("session store save failed: {0}".format(exc)), "session", user_id))

    async def _request(
        self,
        method: str,
        url: str,
        body: Optional[Dict[str, Any]],
        *,
        operation: str,
        is_write: bool,
        expect: str,
        deadline: Optional[float] = None,
    ) -> Any:
        encoded = json.dumps(body).encode("utf-8") if body is not None else None
        headers = self._headers(encoded is not None)
        if deadline is None:
            deadline = self._clock() + self._timeout
        attempts_left = self._retries + 1
        last: TransportError = TransportError("request timed out", operation=operation)
        while attempts_left > 0:
            attempts_left -= 1
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            try:
                try:
                    response = await asyncio.wait_for(_maybe(self._transport(HttpRequest(method, url, headers, encoded, remaining))), timeout=remaining)
                except asyncio.TimeoutError:
                    raise TransportError("request timed out") from None
                return self._classify(response, operation, expect)
            except TransportError as exc:
                exc.operation = operation
                last = exc
            if not self._next_attempt(attempts_left, deadline, last, is_write):
                break
        raise last
