"""WSGI middleware: any WSGI application - Flask, Django, Pyramid, Bottle, Falcon.

::

    from personyze.contrib.wsgi import PersonyzeWSGI

    app = PersonyzeWSGI(app, api_key=os.environ["PERSONYZE_API_KEY"], inject=True)

In the application, ``environ["personyze"]`` is the visitor
(:class:`~personyze.web.Visitor`): ``decide(document)``, ``report_executed(id)``
and the rest, bound to this request's visitor and session. The visitor is the
id ``identify(environ)`` returns, else an anonymous one in the ``_pz_uid``
cookie; the session is in the ``_pz_sid`` cookie - the Node SDK's names, so a
site running both has one visitor.

With ``inject=True``, each GET that accepts HTML is decided as it arrives - by
its full URL, what the browser tag reports - while the application renders, and
the decided actions' content goes into the page's placeholders before it is
sent. With ``tracker=True`` the Personyze tag goes in too and takes the visit
over. Mount it inside any compression middleware: a compressed body passes
through untouched.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple, Union
from wsgiref.util import request_uri

from ..client import Client
from ..web import CookieOptions, Options, Personalizer, RequestView, Visitor, is_personalizable

__all__ = ["PersonyzeWSGI", "ENVIRON_KEY", "parse_cookies"]

#: The ``environ`` key the visitor is put under.
ENVIRON_KEY = "personyze"


def parse_cookies(header: str) -> Dict[str, str]:
    """``name=value; ...`` - lenient, as browsers send it; values as sent."""
    out: Dict[str, str] = {}
    for part in (header or "").split(";"):
        name, eq, value = part.partition("=")
        if eq and name.strip():
            out.setdefault(name.strip(), value.strip())
    return out


def environ_view(environ: Dict[str, Any]) -> RequestView:
    headers = {key[5:].replace("_", "-"): value for key, value in environ.items() if key.startswith("HTTP_")}
    if environ.get("CONTENT_TYPE"):
        headers["content-type"] = environ["CONTENT_TYPE"]
    return RequestView(
        environ,
        method=environ.get("REQUEST_METHOD", "GET"),
        url=request_uri(environ, include_query=True),
        headers=headers,
        cookies=parse_cookies(environ.get("HTTP_COOKIE", "")),
        client_ip=environ.get("REMOTE_ADDR"),
    )


class PersonyzeWSGI:
    """Wraps a WSGI application.

    Args:
        app: The WSGI application.
        api_key: The account's API key - or pass ``client``.
        client: A configured :class:`~personyze.Client` to use instead.
        identify: ``identify(environ)`` -> your id for the visitor, or None.
        inject, document, on_inject, tracker: see :class:`~personyze.web.Options`;
            ``document`` and ``on_inject`` are given the ``environ``.
        cookie: :class:`~personyze.web.CookieOptions`, or a dict of its fields.
        session: An object with ``load(environ)`` and ``save(environ, session_id)``
            to keep the session somewhere other than the ``_pz_sid`` cookie -
            server-side sessions you already have.
        **client_options: For the :class:`~personyze.Client` built from
            ``api_key``: ``base_url``, ``timeout``, ``on_error`` ...
    """

    def __init__(
        self,
        app: Callable[..., Iterable[bytes]],
        api_key: Optional[str] = None,
        *,
        client: Optional[Client] = None,
        identify: Optional[Callable[[Any], Any]] = None,
        inject: bool = False,
        document: Optional[Callable[[Any], Optional[str]]] = None,
        on_inject: Optional[Callable[[Dict[str, Any], Any], Any]] = None,
        tracker: bool = False,
        cookie: Union[CookieOptions, Dict[str, Any], None] = None,
        session: Optional[Any] = None,
        **client_options: Any,
    ) -> None:
        self.app = app
        self.client = client or Client(api_key, **client_options)  # type: ignore[arg-type]
        self.options = Options(
            identify=identify,
            inject=inject,
            document=document,
            on_inject=on_inject,
            tracker=tracker,
            cookie=cookie if isinstance(cookie, CookieOptions) else CookieOptions(**(cookie or {})),
        )
        self.personalizer = Personalizer(self.client, self.options)
        self.session = session

    def __call__(self, environ: Dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        try:
            view = environ_view(environ)
            visitor = self.personalizer.begin(
                view,
                session_load=(lambda: self.session.load(environ)) if self.session else None,
                session_save=(lambda sid: self.session.save(environ, sid)) if self.session else None,
            )
        except Exception as exc:
            # A misconfiguration fails at startup, not here; if one gets here
            # anyway, the request goes on without personalization.
            self.personalizer._report(self.client, exc, "middleware", None)
            return self.app(environ, start_response)
        environ[ENVIRON_KEY] = visitor
        return _Response(self, view, visitor, start_response).run()


class _Response:
    """One response: passed through, or held until the content is in it."""

    def __init__(self, middleware: PersonyzeWSGI, view: RequestView, visitor: Visitor, start_response: Callable[..., Any]) -> None:
        self.middleware = middleware
        self.view = view
        self.visitor = visitor
        self.start_response = start_response
        self.held: Optional[Tuple[str, List[Tuple[str, str]], Any]] = None
        self.written: List[bytes] = []
        self.started = False
        # The application replaced the held 200 with an error (start_response
        # again, with exc_info): its response goes out as it is.
        self.replaced = False

    def run(self) -> Iterable[bytes]:
        result = self.middleware.app(self.view.native, self._start)
        iterator = iter(result)
        first: List[bytes] = []
        if not self.started:
            # A generator application calls start_response on its first step.
            for chunk in iterator:
                first.append(chunk)
                break
        if self.held is None:
            return _Chained(first, iterator, result)
        try:
            body = b"".join(self.written + first + list(iterator))
        finally:
            if hasattr(result, "close"):
                result.close()
        status, headers, exc_info = self.held
        data = body
        try:
            html = body.decode("utf-8")
            out = html if self.replaced else self.middleware.personalizer.transform(self.visitor, html, self.view)
            if out != html:
                data = out.encode("utf-8")
                headers = [(k, v) for k, v in headers if k.lower() not in ("content-length", "etag")]
                headers.append(("Content-Length", str(len(data))))
        except UnicodeDecodeError:
            pass
        self.start_response(status, headers + self._cookies(), exc_info)
        return [data]

    def _start(self, status: str, headers: List[Tuple[str, str]], exc_info: Any = None) -> Callable[[bytes], Any]:
        self.started = True
        if exc_info is not None and self.held is not None:
            # PEP 3333: a second call with exc_info replaces headers not yet sent.
            # Ours were held, so nothing went out: the error response replaces the
            # held one, and goes out untouched once the body is in.
            self.held = (status, list(headers), exc_info)
            self.replaced = True
            self.written = []
            return self.written.append
        names = {k.lower(): v for k, v in headers}
        code = int(status.split(" ", 1)[0])
        if self.visitor._page is not None and exc_info is None and is_personalizable(code, names.get("content-type"), names.get("content-encoding")):
            self.held = (status, list(headers), exc_info)
            return self.written.append
        return self.start_response(status, list(headers) + self._cookies(), exc_info)

    def _cookies(self) -> List[Tuple[str, str]]:
        cookie = self.middleware.options.cookie
        return [("Set-Cookie", cookie.header(name, value)) for name, value in self.visitor.finish().items()]


class _Chained:
    """The application's body, with the chunk already taken put back in front."""

    def __init__(self, first: List[bytes], rest: Iterator[bytes], result: Iterable[bytes]) -> None:
        self.first = first
        self.rest = rest
        self.result = result

    def __iter__(self) -> Iterator[bytes]:
        yield from self.first
        yield from self.rest

    def close(self) -> None:
        if hasattr(self.result, "close"):
            self.result.close()
