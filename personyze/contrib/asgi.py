"""ASGI middleware: FastAPI, Starlette, Quart, Django under ASGI - async all the way.

::

    from personyze.contrib.asgi import PersonyzeASGI

    app.add_middleware(PersonyzeASGI, api_key=os.environ["PERSONYZE_API_KEY"], inject=True)   # Starlette, FastAPI
    # or: app = PersonyzeASGI(app, api_key=..., inject=True)

In a handler the visitor is ``request.state.personyze``
(:class:`~personyze.web.AsyncVisitor`), on an :class:`~personyze.AsyncClient`:
``await request.state.personyze.decide(document)``. Nothing here blocks the
event loop - the synchronous client in an async view froze the loop for the
whole round trip, every other request on it included.

``inject`` and ``tracker`` work as in the WSGI middleware: the page is decided
as the request arrives, while the handler renders, and its HTML response gets
the content (and the tag) before it leaves. Mount it inside any compression
middleware.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict, List, MutableMapping, Optional, Tuple, Union

from ..aio import AsyncClient
from ..web import AsyncPersonalizer, AsyncVisitor, CookieOptions, Options, RequestView, is_personalizable
from .wsgi import parse_cookies

__all__ = ["PersonyzeASGI", "STATE_KEY"]

#: The key in ``scope["state"]`` - ``request.state.personyze`` in Starlette.
STATE_KEY = "personyze"

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]


def scope_view(scope: Scope) -> RequestView:
    headers: Dict[str, str] = {}
    for name, value in scope.get("headers") or []:
        key = name.decode("latin-1").lower()
        text = value.decode("latin-1")
        headers[key] = headers[key] + ", " + text if key in headers else text
    host = headers.get("host")
    if not host:
        server = scope.get("server") or ("localhost", None)
        host = server[0] + ("" if not server[1] or server[1] in (80, 443) else ":{0}".format(server[1]))
    query = (scope.get("query_string") or b"").decode("latin-1")
    # `path` alone, as Starlette builds its URL: servers put `root_path` into it
    # (uvicorn does), and adding it again named /shop/cart as /shop/shop/cart -
    # the document, URL targeting and the handoff all wrong behind --root-path.
    path = scope.get("path") or "/"
    url = "{0}://{1}{2}{3}".format(scope.get("scheme", "http"), host, path, "?" + query if query else "")
    client = scope.get("client")
    return RequestView(
        scope,
        method=scope.get("method", "GET"),
        url=url,
        headers=headers,
        cookies=parse_cookies(headers.get("cookie", "")),
        client_ip=client[0] if client else None,
    )


class PersonyzeASGI:
    """Wraps an ASGI application. The arguments are :class:`~personyze.contrib.wsgi.PersonyzeWSGI`'s;
    ``identify``, ``document`` and ``on_inject`` are given the ASGI ``scope``,
    and ``client`` is an :class:`~personyze.AsyncClient`."""

    def __init__(
        self,
        app: Callable[[Scope, Receive, Send], Awaitable[None]],
        api_key: Optional[str] = None,
        *,
        client: Optional[AsyncClient] = None,
        identify: Optional[Callable[[Any], Any]] = None,
        inject: bool = False,
        document: Optional[Callable[[Any], Optional[str]]] = None,
        on_inject: Optional[Callable[[Dict[str, Any], Any], Any]] = None,
        tracker: bool = False,
        cookie: Union[CookieOptions, Dict[str, Any], None] = None,
        **client_options: Any,
    ) -> None:
        self.app = app
        self.client = client or AsyncClient(api_key, **client_options)  # type: ignore[arg-type]
        self.options = Options(
            identify=identify,
            inject=inject,
            document=document,
            on_inject=on_inject,
            tracker=tracker,
            cookie=cookie if isinstance(cookie, CookieOptions) else CookieOptions(**(cookie or {})),
        )
        self.personalizer = AsyncPersonalizer(self.client, self.options)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        try:
            view = scope_view(scope)
            visitor = self.personalizer.begin(view)
        except Exception as exc:
            await self.personalizer._areport(self.client, exc, "middleware", None)
            await self.app(scope, receive, send)
            return
        scope.setdefault("state", {})[STATE_KEY] = visitor
        await self.app(scope, receive, _Sender(self, view, visitor, send))


class _Sender:
    """The application's ``send``: passed through, or held until the content is in the page."""

    def __init__(self, middleware: PersonyzeASGI, view: RequestView, visitor: AsyncVisitor, send: Send) -> None:
        self.middleware = middleware
        self.view = view
        self.visitor = visitor
        self.send = send
        self.held: Optional[Message] = None
        self.chunks: List[bytes] = []

    async def __call__(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = list(message.get("headers") or [])
            names = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in headers}
            if self.visitor._page is not None and is_personalizable(message.get("status", 200), names.get("content-type"), names.get("content-encoding")):
                self.held = message
                return
            await self.send(dict(message, headers=headers + await self._cookies()))
            return
        if message["type"] == "http.response.body" and self.held is not None:
            self.chunks.append(message.get("body", b""))
            if message.get("more_body"):
                return
            await self._release()
            return
        if self.held is not None:
            # Anything but a body - `http.response.pathsend` from a FileResponse,
            # trailers - must not overtake the start held back: send the response
            # as it is, untouched.
            await self._release_untouched()
        await self.send(message)

    async def _release(self) -> None:
        held, self.held = self.held, None
        assert held is not None
        body = b"".join(self.chunks)
        headers: List[Tuple[bytes, bytes]] = list(held.get("headers") or [])
        try:
            html = body.decode("utf-8")
            out = await self.middleware.personalizer.transform(self.visitor, html, self.view)
            if out != html:
                body = out.encode("utf-8")
                headers = [(k, v) for k, v in headers if k.lower() not in (b"content-length", b"etag")]
                headers.append((b"content-length", str(len(body)).encode("latin-1")))
        except UnicodeDecodeError:
            pass
        await self.send(dict(held, headers=headers + await self._cookies()))
        await self.send({"type": "http.response.body", "body": body, "more_body": False})

    async def _release_untouched(self) -> None:
        held, self.held = self.held, None
        assert held is not None
        await self.send(dict(held, headers=list(held.get("headers") or []) + await self._cookies()))
        if self.chunks:
            await self.send({"type": "http.response.body", "body": b"".join(self.chunks), "more_body": True})
            self.chunks = []

    async def _cookies(self) -> List[Tuple[bytes, bytes]]:
        cookie = self.middleware.options.cookie
        return [(b"set-cookie", cookie.header(name, value).encode("latin-1")) for name, value in (await self.visitor.finish()).items()]
