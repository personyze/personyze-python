"""The one place this package touches a socket.

Kept behind a two-value interface (request in, ``HttpResponse`` out) for two
reasons: the tests must never open a connection, and a caller who already has a
pooled ``requests``/``httpx`` session should be able to hand it to us. That is
also why there is no hard dependency here — both transports are stdlib only.

The contract a transport must honour:

* return an :class:`HttpResponse` for **any** HTTP status, 4xx and 5xx included.
  Deciding what a status means is the client's job, not the transport's;
* raise :class:`~personyze.errors.TransportError` only when there was no HTTP
  response at all — DNS, refused connection, TLS, timeout;
* return or raise within ``timeout`` seconds, **all of it**: name lookup,
  connect, TLS, sending, headers and body (SPEC section 5).

:class:`PooledTransport` is the default. :func:`urllib_transport` is the older
one, kept for callers who pass it explicitly; it opens a connection per call and
its timeout bounds each socket read rather than the attempt.
"""

from __future__ import annotations

import concurrent.futures
import heapq
import http.client
import itertools
import os
import select
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
import weakref
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

try:  # pragma: no cover - typing only
    from typing import Protocol
except ImportError:  # pragma: no cover - Python < 3.8
    Protocol = object  # type: ignore[assignment]

from .errors import TransportError

__all__ = [
    "HttpRequest",
    "HttpResponse",
    "Transport",
    "PooledTransport",
    "default_transport",
    "urllib_transport",
]


class HttpRequest(NamedTuple):
    """One HTTP attempt. ``timeout`` is the remaining budget, not the configured one."""

    method: str
    url: str
    headers: Mapping[str, str]
    body: Optional[bytes]
    timeout: float


class HttpResponse(NamedTuple):
    """Status plus the raw body text.

    Body stays a string because Personyze error bodies are plain text, not JSON
    (SPEC section 1); parsing is the client's decision, made per status.
    """

    status: int
    body: str


class Transport(Protocol):  # pragma: no cover - structural type
    def __call__(self, request: HttpRequest) -> HttpResponse: ...


def _decode(raw: bytes) -> str:
    # 'replace' rather than strict: a mangled error body must never turn into a
    # UnicodeDecodeError that masks the status code we actually needed to see.
    return raw.decode("utf-8", "replace")


# -- the default: pooled, and held to its deadline ---------------------------


class _Watchdog:
    """One thread that shuts down sockets whose request ran out of time.

    A socket timeout bounds each read, not the request: a server that keeps
    sending a byte every few hundred milliseconds never trips it. Measured with
    ``urllib``: 3.7 s for a call given 1 s. Shutting the socket down at the
    deadline wakes whatever read is blocked on it, wherever it is - in the TLS
    handshake, the status line, the headers or the body.

    One thread for every request in the process, sleeping until the nearest
    deadline, rather than a timer thread per request.

    The shutdown happens under the lock :meth:`disarm` takes. Outside it, a
    request finishing just as its deadline came could hand its connection back
    to the pool before the shutdown landed - on the next request to use it.
    """

    def __init__(self) -> None:
        self._reset()

    def _reset(self) -> None:
        """A fresh state - at construction, and in a forked child, which inherits
        the lock (possibly held) and the heap, but not the thread."""
        self._cond = threading.Condition()
        self._heap: List[Tuple[float, int, List[Any]]] = []
        self._seq = itertools.count()
        self._thread: Optional[threading.Thread] = None
        self._pid = os.getpid()

    def arm(self, deadline: float, sock: socket.socket) -> List[Any]:
        """Watch ``sock`` until :meth:`disarm`. The entry's second item turns True if it fired."""
        entry: List[Any] = [sock, False, False]  # socket, fired, done
        with self._cond:
            if self._thread is None or self._pid != os.getpid() or not self._thread.is_alive():
                # A forked worker inherits the heap but not the thread.
                self._heap = []
                self._pid = os.getpid()
                self._thread = threading.Thread(target=self._run, name="personyze-deadline", daemon=True)
                self._thread.start()
            heapq.heappush(self._heap, (deadline, next(self._seq), entry))
            self._cond.notify()
        return entry

    def disarm(self, entry: List[Any]) -> bool:
        """Stop watching. Returns True if the deadline had already shut the socket down."""
        with self._cond:
            entry[2] = True
            return bool(entry[1])

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._heap:
                    self._cond.wait()
                deadline, _, entry = self._heap[0]
                wait = deadline - time.monotonic()
                if wait > 0:
                    self._cond.wait(wait)
                    continue
                heapq.heappop(self._heap)
                if entry[2]:
                    continue
                entry[1] = True
                try:
                    # The base class's shutdown on purpose: SSLSocket.shutdown()
                    # also drops its SSL object, which the reading thread is still
                    # using. A shutdown does not block.
                    socket.socket.shutdown(entry[0], socket.SHUT_RDWR)
                except OSError:
                    pass


_WATCHDOG = _Watchdog()

# Name lookups run here so a hung resolver can be waited on with a timeout. A
# lookup that outlives its request finishes in the background and is discarded.
_RESOLVER = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="personyze-dns")

# Every PooledTransport, for the fork hook below.
_TRANSPORTS: "weakref.WeakSet[PooledTransport]" = weakref.WeakSet()


def _after_fork_in_child() -> None:
    """A forked child (gunicorn --preload, uWSGI without lazy-apps, Celery prefork)
    inherits the executors' bookkeeping but none of their threads: a submit()
    then counts on an idle thread that does not exist and starts none, and every
    name lookup waits out its whole budget - every call failing open, for the
    life of the worker. Locks held by another thread at the fork stay held in the
    child forever. So all of it starts again, empty."""
    global _RESOLVER, _DEFAULT_LOCK
    _RESOLVER = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="personyze-dns")
    _WATCHDOG._reset()
    _DEFAULT_LOCK = threading.Lock()
    for transport in list(_TRANSPORTS):
        transport._forked()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


class _Connection:
    """An open connection, and when it was last used."""

    __slots__ = ("http", "idle_since")

    def __init__(self, http_conn: http.client.HTTPConnection) -> None:
        self.http = http_conn
        self.idle_since = time.monotonic()


class PooledTransport:
    """HTTPS with connections kept open between calls, and every call held to its time.

    Opening a connection per call - TCP, then TLS - costs a round trip or two
    before the request is even sent. Measured from a server in Europe against
    ``app.personyze.com``: a median of 296 ms per ``decide()`` with a new
    connection each time, 118 ms over a kept one. On a page that waits for the
    answer, that difference is the page.

    Thread-safe: a connection is used by one request at a time, taken out of the
    pool while in use. Fork-safe: a worker process forked from a parent that
    already held connections starts with an empty pool rather than sharing the
    parent's sockets, and with threads of its own.

    A request is never sent twice. A kept connection the far end closed while
    idle is noticed before anything is sent on it; one that fails while the
    request is being written did not deliver it, and the request goes out once
    more on a new connection. Once the request is written, any failure is the
    request's: the client's retry rule decides, which never resends a report.

    Args:
        max_idle: Idle connections kept per host.
        max_idle_seconds: A connection idle longer than this is closed rather
            than reused - the far end will have closed it by then.
        ssl_context: Override for certificate configuration (a private CA).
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
        self._idle: Dict[Tuple[str, str, int], List[_Connection]] = {}
        self._pid = os.getpid()
        _TRANSPORTS.add(self)

    def _forked(self) -> None:
        """In a forked child: a lock of our own, and none of the parent's connections.
        Closing our copies sends nothing - the parent still holds the connection -
        and close() sends no TLS close_notify."""
        self._lock = threading.Lock()
        idle, self._idle = self._idle, {}
        self._pid = os.getpid()
        for pool in idle.values():
            for conn in pool:
                conn.http.close()

    def __call__(self, request: HttpRequest) -> HttpResponse:
        deadline = time.monotonic() + max(0.0, request.timeout)
        url = urlsplit(request.url)
        if url.scheme not in ("https", "http") or not url.hostname:
            raise TransportError("cannot request {0!r}".format(url.scheme + "://" + (url.hostname or "")))
        port = url.port or (443 if url.scheme == "https" else 80)
        key = (url.scheme, url.hostname, port)
        target = url.path or "/"
        if url.query:
            target += "?" + url.query
        headers = dict(request.headers)
        headers.setdefault("Connection", "keep-alive")

        # A kept connection that fails while the request is being written did not
        # deliver it: it goes out again on a new connection - once. Any later
        # failure is the request's own (see the class docstring).
        for pooled in (True, False):
            conn = self._take(key) if pooled else self._connect(url.scheme, url.hostname, port, deadline)
            if conn is None:
                continue
            try:
                response, keep = self._exchange(conn, request.method, target, headers, request.body, deadline, pooled)
            except _StaleConnection:
                conn.http.close()
                continue
            except BaseException:
                conn.http.close()
                raise
            if keep:
                self._give(key, conn)
            else:
                conn.http.close()
            return response
        raise TransportError("connection failed: the connection closed")  # pragma: no cover - loop always returns

    def close(self) -> None:
        """Close every idle connection."""
        with self._lock:
            pools, self._idle = self._idle, {}
        for pool in pools.values():
            for conn in pool:
                conn.http.close()

    # -- pool --------------------------------------------------------------

    def _take(self, key: Tuple[str, str, int]) -> Optional[_Connection]:
        stale: List[_Connection] = []
        found: Optional[_Connection] = None
        with self._lock:
            if self._pid != os.getpid():
                # Forked: the parent's sockets are not ours to use - two processes
                # writing requests into one TLS stream corrupt it for both. Closing
                # our copies is harmless: the parent still holds the connection,
                # so nothing is sent, and close() sends no TLS close_notify.
                for pool in self._idle.values():
                    stale.extend(pool)
                self._idle = {}
                self._pid = os.getpid()
            pool = self._idle.get(key) or []
            now = time.monotonic()
            while pool:
                conn = pool.pop()
                if now - conn.idle_since > self._max_idle_seconds or not _quiet(conn):
                    stale.append(conn)
                    continue
                found = conn
                break
        for conn in stale:
            conn.http.close()
        return found

    def _give(self, key: Tuple[str, str, int], conn: _Connection) -> None:
        conn.idle_since = time.monotonic()
        with self._lock:
            if self._pid != os.getpid():
                return
            pool = self._idle.setdefault(key, [])
            if len(pool) < self._max_idle:
                pool.append(conn)
                return
        conn.http.close()

    # -- one connection ----------------------------------------------------

    def _connect(self, scheme: str, host: str, port: int, deadline: float) -> _Connection:
        addresses = self._resolve(host, port, deadline)
        last: Optional[BaseException] = None
        sock: Optional[socket.socket] = None
        for family, type_, proto, _, address in addresses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TransportError("request timed out")
            try:
                sock = socket.socket(family, type_, proto)
                sock.settimeout(remaining)
                sock.connect(address)
                break
            except socket.timeout:
                sock.close()
                raise TransportError("request timed out") from None
            except OSError as exc:
                sock.close()
                sock = None
                last = exc
        if sock is None:
            raise TransportError("connection failed: {0}".format(last or "no address")) from None
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if scheme == "https":
            # The handshake needs no watchdog: given a socket timeout, CPython
            # holds the whole handshake to it (one deadline, not one per read) -
            # measured, a handshake record sent in a trickle timed out on time.
            try:
                sock.settimeout(max(0.001, deadline - time.monotonic()))
                sock = self._context.wrap_socket(sock, server_hostname=host)
            except (OSError, ssl.SSLError) as exc:
                sock.close()
                if isinstance(exc, socket.timeout):
                    raise TransportError("request timed out") from None
                raise TransportError("connection failed: {0}".format(exc)) from None
            http_conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, context=self._context)
        else:
            http_conn = http.client.HTTPConnection(host, port)
        # Handing http.client a connected socket: it only connects when it has none.
        http_conn.sock = sock
        return _Connection(http_conn)

    def _resolve(self, host: str, port: int, deadline: float) -> List[Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TransportError("request timed out")
        future = _RESOLVER.submit(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM)
        try:
            return future.result(timeout=remaining)
        except concurrent.futures.TimeoutError:
            raise TransportError("request timed out (name lookup)") from None
        except OSError as exc:
            raise TransportError("connection failed: {0}".format(exc)) from None

    def _exchange(
        self,
        conn: _Connection,
        method: str,
        target: str,
        headers: Dict[str, str],
        body: Optional[bytes],
        deadline: float,
        pooled: bool,
    ) -> Tuple[HttpResponse, bool]:
        sock = conn.http.sock
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TransportError("request timed out")
        sock.settimeout(remaining)
        entry = _WATCHDOG.arm(deadline, sock)
        sent = False
        try:
            conn.http.request(method, target, body=body, headers=headers)
            sent = True
            response = conn.http.getresponse()
            data = response.read()
        except BaseException as exc:
            fired = _WATCHDOG.disarm(entry)
            if fired or isinstance(exc, socket.timeout):
                raise TransportError("request timed out") from None
            # Only a failure while writing proves the request was not delivered.
            # A close or a reset after it - even with no answer yet - may follow a
            # request the server read and acted on: a purchase sent twice.
            if pooled and not sent and isinstance(exc, _CLOSED_BY_PEER):
                raise _StaleConnection() from None
            if isinstance(exc, (OSError, http.client.HTTPException, ssl.SSLError)):
                raise TransportError("connection failed: {0}".format(exc)) from None
            raise
        # The answer is whole, but if the deadline came as it finished, the
        # watchdog has shut the socket down: use the answer, never the connection.
        fired = _WATCHDOG.disarm(entry)
        return HttpResponse(response.status, _decode(data)), not response.will_close and not fired


class _StaleConnection(Exception):
    """A kept connection the far end had closed; the request did not reach it."""


# How writing to a connection the far end has closed fails.
_CLOSED_BY_PEER = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


def _quiet(conn: _Connection) -> bool:
    """An idle kept connection with nothing to read - neither the far end's close
    (readable, at end of stream) nor stray bytes. Checked before anything is sent
    on it, so the common case of a connection the server closed while idle is
    caught before a request could be lost or doubled."""
    sock = conn.http.sock
    if sock is None:
        return False
    try:
        if isinstance(sock, ssl.SSLSocket) and sock.pending():
            return False
        readable, _, _ = select.select([sock], [], [], 0)
    except (OSError, ValueError):
        return False
    return not readable


_DEFAULT: Optional[PooledTransport] = None
_DEFAULT_LOCK = threading.Lock()


def default_transport() -> PooledTransport:
    """The process-wide :class:`PooledTransport` every client uses unless given another.

    Shared, so that clients built per request (the framework integrations do)
    still share connections.
    """
    global _DEFAULT
    with _DEFAULT_LOCK:
        if _DEFAULT is None:
            _DEFAULT = PooledTransport()
        return _DEFAULT


# -- the old one ---------------------------------------------------------------


def urllib_transport(request: HttpRequest) -> HttpResponse:
    """``urllib.request``, a new connection per call.

    Its timeout bounds each socket read, not the call: a slowly sent answer can
    take longer than ``request.timeout``. Prefer the default
    :class:`PooledTransport`, which keeps connections and the deadline both.
    """
    req = urllib.request.Request(url=request.url, data=request.body, method=request.method)
    for name, value in request.headers.items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=request.timeout) as response:
            return HttpResponse(response.getcode(), _decode(response.read()))
    except urllib.error.HTTPError as exc:
        # An HTTP status *is* an answer, even a 500 one. Hand it back and let the
        # client decide retry/raise/fail-open. Closed here: an HTTPError holds the
        # response open, and left to the garbage collector that was one socket
        # and a ResourceWarning per 4xx/5xx.
        try:
            body = _decode(exc.read())
        except Exception:  # pragma: no cover - body already consumed/closed
            body = ""
        finally:
            exc.close()
        return HttpResponse(exc.code, body)
    except (socket.timeout, TimeoutError) as exc:
        raise TransportError("request timed out") from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise TransportError("request timed out") from exc
        # Only the reason, never the request: the URL is safe but the headers
        # carry the API key and repr() of an exception is a log line waiting to
        # happen.
        raise TransportError("connection failed: {0}".format(reason)) from exc
    except OSError as exc:  # socket-level failures urllib did not wrap
        raise TransportError("connection failed: {0}".format(exc)) from exc
