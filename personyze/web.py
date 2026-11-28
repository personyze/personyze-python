"""What every framework integration does per request, written once.

A request comes in, and the integration settles:

* **who the visitor is** - the id your ``identify`` returns, else Personyze's
  own visitor id (an :class:`~personyze.AnonymousId`, sent as ``pz_visitor_id``):
  the one the Personyze tag already gave this browser (with ``tracker``), else
  the one kept in the ``_pz_uid`` cookie, else a new one - and when the server
  answers with another id for it, that one, written to the cookie with the
  session it came with;
* **what the request says about them** - language and device type, sent with
  every call so targeting rules on them work;
* **where their session lives for this request** - read once, and written back
  as it changes, so a ``decide()`` and a ``report_executed()`` in one request
  share a session (a store that re-read the request's cookie opened a second
  one; see SPEC section 3);
* with ``inject``, **which document this page is** - decided as the request
  arrives, while your view renders.

The response goes out: with ``inject`` the decided actions' content goes into
the page's placeholders (:mod:`personyze.inject`); with ``tracker`` the
Personyze tag goes in too and takes the visit over (:mod:`personyze.handoff`).

The integrations - :mod:`~personyze.contrib.wsgi`, :mod:`~personyze.contrib.asgi`,
:mod:`~personyze.contrib.django`, :mod:`~personyze.contrib.flask` - differ only
in how they read a request and touch a response. Everything else is here, so
they cannot disagree. This mirrors the Node SDK's Express middleware rule for
rule; where it differs, the docstring says why.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import re
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import quote, unquote

from .decisions import Decisions
from .errors import AuthError, BadRequestError, PersonyzeError, TransportError
from .handoff import SnippetCache, choose_session, into_head, plain_ip, ssr_script, tag_identity
from .inject import ContentCatalog, inject_units
from .visitor_ids import AnonymousId, parse_visitor_id

__all__ = [
    "COOKIE_USER",
    "COOKIE_NEW",
    "COOKIE_SESSION",
    "CookieOptions",
    "Options",
    "RequestView",
    "Visitor",
    "AsyncVisitor",
    "Personalizer",
    "AsyncPersonalizer",
    "anonymous_id",
    "context_from_headers",
    "is_personalizable",
]

#: The Node middleware's cookie names, so a site running both SDKs has one visitor.
COOKIE_USER = "_pz_uid"
COOKIE_SESSION = "_pz_sid"

#: ``1`` while the guest id in ``_pz_uid`` was minted here and no answer has
#: named it - ``pz_visitor_new`` across requests, as the Node and PHP ports keep
#: it (SPEC section 3). Read back not new, an id whose first answer was lost (a
#: timeout, a 5xx) went out as a returning 32-bit visitor, while the server had
#: logged its first page under the 64-bit id it gave it: one visitor split in
#: two, and kept at 32 bits (the review of P7). Cleared once an answer names the
#: id; 1.0 ignores it.
COOKIE_NEW = "_pz_new"

# A numeric text `identify` returns goes as a number, as it always did: the
# server makes the same visitor of either (your own id, coerced to 32 bits).
_DIGITS = re.compile(r"\d{1,10}", re.ASCII)
_PHONE = re.compile(r"\bMobile\b|\biPhone\b|\bAndroid\b.*\bMobile\b", re.I)
_TABLET = re.compile(r"\biPad\b|\bTablet\b|\bAndroid\b", re.I)
_HTML = re.compile(r"^\s*text/html\b", re.I)
_CHARSET = re.compile(r"""charset\s*=\s*["']?([^"';\s]+)""", re.I)

# Decisions asked for as a request arrives run here, beside the view rendering
# the page; and the `executed` reports sent once a page is out.
_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=32, thread_name_prefix="personyze")


def _after_fork_in_child() -> None:
    """A forked worker inherits the pool's bookkeeping but none of its threads, and
    a submit() then starts none: the page's decision never ran (see transport.py)."""
    global _POOL
    _POOL = concurrent.futures.ThreadPoolExecutor(max_workers=32, thread_name_prefix="personyze")


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)

# Fire-and-forget tasks of the async side, kept referenced until done: asyncio
# holds only a weak reference to a task, and one collected mid-flight is lost.
_TASKS: "set[asyncio.Task[Any]]" = set()


def anonymous_id(bits: int = 32) -> AnonymousId:
    """A new visitor nothing is known about: Personyze's visitor id, minted at ``bits``.

    An :class:`~personyze.AnonymousId`, sent as ``pz_visitor_id`` - it used to be
    an ``int`` sent as ``user_id``, which the server hashes to 32 bits like any
    id of yours. The integrations mint at the width the account's last answer
    said (``client.anonymous_id()``); 32 bits is right for a process that has
    heard nothing yet - the server mints it again at 64 where the account does.
    """
    return AnonymousId.mint(bits)


def context_from_headers(user_agent: Optional[str], accept_language: Optional[str]) -> Dict[str, str]:
    """Language and device type, read out of the request.

    Crude on purpose, as in the Node SDK: the alternative is bundling a
    user-agent database that needs updating forever. This covers the distinction
    Personyze targets on; a caller who needs better passes its own context.
    """
    context: Dict[str, str] = {}
    language = (accept_language or "").split(",")[0].strip()
    if language:
        context["languages"] = language
    if _PHONE.search(user_agent or ""):
        context["device_type"] = "phone"
    elif _TABLET.search(user_agent or ""):
        context["device_type"] = "tablet"
    elif user_agent:
        context["device_type"] = "regular"
    return context


def is_personalizable(status: int, content_type: Optional[str], content_encoding: Optional[str]) -> bool:
    """A response the content can go into: a 200 with an uncompressed UTF-8 HTML body.

    Anything else - JSON, a redirect, a file, a gzipped page - goes through as
    if the integration were not there. A compressed page is passed through, not
    decompressed: mount the integration inside any compression.
    """
    if status != 200 or not content_type or not _HTML.match(content_type) or content_encoding:
        return False
    charset = _CHARSET.search(content_type)
    return not charset or charset.group(1).lower() in ("utf-8", "utf8")


def encode_cookie(value: str) -> str:
    """A cookie value as the Node SDK writes it (``encodeURIComponent``).

    A session id has spaces, which a cookie value may not; frameworks each quote
    them their own way. Percent-encoding them here keeps one format for both SDKs
    and every framework.
    """
    return quote(value, safe="-_.!~*'()")


def decode_cookie(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    return unquote(value.strip('"'))


@dataclass
class CookieOptions:
    """Attributes of the cookies the integrations set (``_pz_uid``, ``_pz_sid``).

    ``secure`` defaults to True - these identify a visitor and have no business
    travelling in clear. Safari drops Secure cookies on plain-http localhost, so
    turn it off for local development over http. ``httponly`` applies to the
    session cookie only: ``_pz_uid`` and ``_pz_new`` are never HttpOnly (see
    :meth:`kwargs_for`).
    """

    secure: bool = True
    samesite: Optional[str] = "Lax"
    path: str = "/"
    max_age: int = 365 * 24 * 60 * 60
    domain: Optional[str] = None
    httponly: bool = True

    def kwargs(self) -> Dict[str, Any]:
        """The keywords of Django's and Werkzeug's ``set_cookie``."""
        return {
            "max_age": self.max_age or None,
            "path": self.path,
            "domain": self.domain,
            "secure": self.secure,
            "httponly": self.httponly,
            "samesite": self.samesite,
        }

    def kwargs_for(self, name: str, value: str) -> Dict[str, Any]:
        """:meth:`kwargs` for one cookie: the visitor's ``_pz_uid`` and ``_pz_new``
        are never ``HttpOnly`` (SPEC section 1, as every web port writes them):
        a script on the page may have to rewrite them, and a site moving
        between ports on one domain must never be left with one it cannot
        write - the tag's own visitor cookie is script-readable anyway. Only the
        session cookie follows ``httponly``. An empty value clears the cookie
        (``Max-Age=0``)."""
        kwargs = self.kwargs()
        if name in (COOKIE_USER, COOKIE_NEW):
            kwargs["httponly"] = False
        if value == "":
            kwargs["max_age"] = 0
        return kwargs

    def header(self, name: str, value: str) -> str:
        """The ``Set-Cookie`` header value - as :meth:`kwargs_for` says for ``name`` and ``value``."""
        kwargs = self.kwargs_for(name, value)
        parts = ["{0}={1}".format(name, encode_cookie(value)), "Path=" + self.path]
        if self.domain:
            parts.append("Domain=" + self.domain)
        if kwargs["max_age"] is not None:
            parts.append("Max-Age={0}".format(kwargs["max_age"]))
        if kwargs["httponly"]:
            parts.append("HttpOnly")
        if self.samesite:
            parts.append("SameSite=" + self.samesite)
        if self.secure:
            parts.append("Secure")
        return "; ".join(parts)


@dataclass
class Options:
    """What an integration does besides binding a client to the visitor.

    Attributes:
        identify: ``identify(request)`` returns your own id for the visitor, or
            ``None``. Give it whenever you know it: an anonymous cookie id is
            per browser, so the same person on a phone and a laptop is two
            visitors with two independent A/B assignments. It may also return
            an :class:`~personyze.AnonymousId` you keep yourself; the
            ``_pz_uid`` cookie is then left alone.
        inject: Put each decided action's content into the page's placeholders
            before it is sent, and report each placed action ``executed``.
        document: ``document(request)`` names the decision point for this
            request, or returns ``None`` to leave it alone. The default injects
            into GET requests that accept HTML and names the document by its
            full URL - what the browser tag reports, so URL and page-group
            targeting work as on a tagged page.
        on_inject: ``on_inject(report, request)`` - what was placed where, and
            what was not and why. Called once per injected response.
        tracker: Also put the Personyze tag on every injected page and hand the
            visit over to it (SPEC section 10.1). Implies ``inject``.
        cookie: Attributes of the cookies set.
    """

    identify: Optional[Callable[[Any], Any]] = None
    inject: bool = False
    document: Optional[Callable[[Any], Optional[str]]] = None
    on_inject: Optional[Callable[[Dict[str, Any], Any], Any]] = None
    tracker: bool = False
    cookie: CookieOptions = field(default_factory=CookieOptions)

    def __post_init__(self) -> None:
        if self.tracker:
            self.inject = True


class RequestView:
    """What the shared code needs of a request; each integration supplies one.

    ``native`` is the framework's own request object - what ``identify``,
    ``document`` and ``on_inject`` are given.
    """

    def __init__(
        self,
        native: Any,
        *,
        method: str,
        url: str,
        headers: Mapping[str, str],
        cookies: Mapping[str, str],
        client_ip: Optional[str],
    ) -> None:
        self.native = native
        self.method = method.upper()
        self.url = url
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.cookies = cookies
        self.client_ip = client_ip or ""

    def header(self, name: str) -> Optional[str]:
        return self.headers.get(name.lower())

    def cookie(self, name: str) -> Optional[str]:
        return self.cookies.get(name)


class _RequestSession:
    """The session for the length of one request: read once, written back once.

    Every call of the request goes through this, so a later call reads what an
    earlier one saved - whatever the backing store is. The backing store is
    read on the request's own thread (:meth:`prime`) and written there too, by
    :meth:`flush` as the response goes out - not by the call that saved, which
    may run on a pool thread: a Django session or a store of your own was being
    written from a thread other than the request's, while the view used it.
    Locked, because the page's decision may be made on another thread while the
    view runs.
    """

    def __init__(self, load: Callable[[], Optional[str]], save: Callable[[str], Any]) -> None:
        self._load = load
        self._save = save
        self._lock = threading.Lock()
        self._loaded = False
        self._value: Optional[str] = None
        self._dirty = False

    def prime(self) -> None:
        """Read the backing store now, on the request's own thread."""
        self.load("")

    def load(self, key: str) -> Optional[str]:
        with self._lock:
            if not self._loaded:
                self._value = self._load()
                self._loaded = True
            return self._value

    def save(self, key: str, session_id: str) -> None:
        with self._lock:
            if session_id != self._value:
                self._value = session_id
                self._dirty = True
            self._loaded = True

    def flush(self) -> None:
        """Write the newest session to the backing store, if it changed."""
        with self._lock:
            dirty, self._dirty = self._dirty, False
            value = self._value
        if dirty and value:
            self._save(value)


@dataclass
class _Begun:
    """What ``begin()`` settled for a request, before the visitor object exists."""

    user_id: Union[int, str, AnonymousId]
    context: Dict[str, str]
    session: _RequestSession
    cookies: List[Tuple[str, str]]
    document: Optional[str]
    handoff: Optional[Dict[str, str]]
    #: The guest's id the integration keeps in the ``_pz_uid`` cookie - ``None``
    #: when ``identify`` named the visitor - and what that cookie and ``_pz_new``
    #: held.
    anonymous: Optional[AnonymousId] = None
    from_cookie: Optional[str] = None
    new_cookie: bool = False


class _Common:
    """The parts of a personalizer that do not care whether the client is sync or async."""

    def __init__(self, client: Any, options: Options) -> None:
        self.client = client
        self.options = options
        self.catalog = ContentCatalog() if options.inject else None
        self.snippet = SnippetCache() if options.tracker else None

    def _settle_request(
        self,
        view: RequestView,
        session_load: Optional[Callable[[], Optional[str]]],
        session_save: Optional[Callable[[str], Any]],
    ) -> _Begun:
        cookies: List[Tuple[str, str]] = []
        tag = tag_identity(lambda name: decode_cookie(view.cookie(name))) if self.options.tracker else None
        user_id: Any = self.options.identify(view.native) if self.options.identify else None
        anonymous: Optional[AnonymousId] = None
        from_cookie: Optional[str] = None
        new_cookie = False
        if user_id is None or (isinstance(user_id, str) and not user_id.strip()):
            # A guest is Personyze's own visitor id, sent as pz_visitor_id at any
            # width. With the tag on the page, the visitor it already knows is
            # the visitor: its id outlives ours on pages of the site the SDK
            # does not render, and is not new - the tag minted it. Ours is new
            # while _pz_new says so: minted on an earlier page and never named
            # by an answer (SPEC section 1, "never infer new" - this is known,
            # not inferred). The cookie is read at any width too: it was ten
            # digits at most, so a 64-bit guest the server had named was minted
            # again on every page.
            from_cookie = parse_visitor_id(decode_cookie(view.cookie(COOKIE_USER)))
            new_cookie = decode_cookie(view.cookie(COOKIE_NEW)) == "1"
            if tag is not None and tag.uid:
                anonymous = AnonymousId(tag.uid)
            elif from_cookie:
                anonymous = AnonymousId(from_cookie, new=new_cookie)
            else:
                anonymous = self.client.anonymous_id()
            user_id = anonymous
        elif isinstance(user_id, str) and _DIGITS.fullmatch(user_id.strip()):
            user_id = int(user_id)
        visitor = user_id

        def save_cookie(session_id: str) -> None:
            cookies.append((COOKIE_SESSION, session_id))

        load = session_load or (lambda: decode_cookie(view.cookie(COOKIE_SESSION)))
        save = session_save or save_cookie
        if tag is not None:
            backing = load

            def load() -> Optional[str]:  # noqa: F811 - the tracker's choice wraps the store's
                return choose_session(backing(), visitor, tag)

        session = _RequestSession(load, save)
        context = context_from_headers(view.header("user-agent"), view.header("accept-language"))
        document = None
        if self.options.inject:
            document = self.options.document(view.native) if self.options.document else _default_document(view)
        handoff = _browser_of(view) if document is not None and self.options.tracker else None
        return _Begun(user_id, context, session, cookies, document, handoff, anonymous, from_cookie, new_cookie)

    def _report(self, client: Any, exc: BaseException, operation: str, user_id: Any) -> Any:
        if not isinstance(exc, PersonyzeError):
            wrapped = PersonyzeError("{0} failed: {1}: {2}".format(operation, type(exc).__name__, exc), operation=operation)
            wrapped.__cause__ = exc
            exc = wrapped
        exc.operation = exc.operation or operation
        exc.user_id = user_id
        return client._report_error(exc)

    def _on_inject(self, report: Dict[str, Any], view: RequestView) -> None:
        if self.options.on_inject is None:
            return
        try:
            self.options.on_inject(report, view.native)
        except Exception:  # pragma: no cover - a logger that throws must not become the failure
            pass


def _default_document(view: RequestView) -> Optional[str]:
    """A GET that accepts HTML, named by its full URL."""
    if view.method != "GET" or "text/html" not in (view.header("accept") or ""):
        return None
    return view.url


def _browser_of(view: RequestView) -> Dict[str, str]:
    """The browser's request, for a decision made on its behalf (SPEC section 10.1).

    The address is the framework's reading of it, which honours its proxy
    configuration - the only safe way to take a client address from behind a
    proxy; a raw X-Forwarded-For is whatever the client typed. An IPv4-mapped
    IPv6 address goes as plain IPv4, as the tag's own requests carry it.
    """
    return {
        "url": view.url,
        "referrer": view.header("referer") or "",
        "user_agent": view.header("user-agent") or "",
        "accept_language": view.header("accept-language") or "",
        "ip": plain_ip(view.client_ip),
    }


def _executed(report: Dict[str, Any]) -> List[List[Any]]:
    return [["action status", i["action_id"], "executed"] for i in report["injected"]]


_DECIDE_OPTIONS = ("commands", "new_session", "handoff", "extra")


def _split(context: Mapping[str, Any], kwargs: Mapping[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """A visitor's ``decide()`` keywords: the client's options, and the context over the request's."""
    options = {k: v for k, v in kwargs.items() if k in _DECIDE_OPTIONS}
    merged = dict(context)
    merged.update({k: v for k, v in kwargs.items() if k not in _DECIDE_OPTIONS})
    return options, merged


_EMPTY_REPORT: Dict[str, Any] = {"injected": [], "skipped": []}


class _Bound:
    """What :class:`Visitor` and :class:`AsyncVisitor` share: who the visitor is,
    and the guest's id cookie."""

    def __init__(self, client: Any, begun: _Begun, page: Any) -> None:
        self._user_id = begun.user_id
        #: The client bound to this request's session. Calls made straight on it
        #: need the user id, and are not ordered after the page's decision.
        self.client = client
        self.context = begun.context
        #: The document this page was decided as, with ``inject``.
        self.document = begun.document
        self.cookies = begun.cookies
        self._session = begun.session
        self._page = page
        self._anonymous = begun.anonymous
        self._from_cookie = begun.from_cookie
        self._new_cookie = begun.new_cookie
        # Whether the visitor's id has gone anywhere - into a call, or to the
        # application through `user_id`. A guest's id is kept in the cookie only
        # then: one minted on a page that called nothing was never sent, and
        # kept it would come back on the next page not new, so a guest whose
        # first call is on a later page would never be minted again at the
        # account's width (SPEC section 1, "pz_visitor_new").
        self._used = page is not None

    @property
    def user_id(self) -> Any:
        """Who this visitor is to the client: what every call for them is made with.

        Your own id when ``identify`` named one; else, for a guest, an
        :class:`~personyze.AnonymousId` - Personyze's visitor id, sent as
        ``pz_visitor_id`` at any width - whose ``id`` the server's answer may
        change (the cookie follows). Pass the object itself to calls made
        straight on :attr:`client`, not its text: text is taken for your own id,
        and hashed to 32 bits.

        A new guest's is read once the page's decision is in (with ``inject``),
        so its ``id`` is the one the answer named - read while it was on its
        way, it was the id the server was replacing. Your own id, or a guest an
        answer has named, cannot change and is read at once. (:class:`AsyncVisitor`
        cannot wait in a property: ``await visitor.page()`` before keeping
        ``user_id.id``.) Settable, as in 1.0 - to your own id once you know it,
        say.
        """
        self._used = True
        anonymous = self._anonymous
        if anonymous is not None and self._user_id is anonymous and anonymous.new:
            self._wait_for_page()
        return self._user_id

    @user_id.setter
    def user_id(self, value: Any) -> None:
        self._user_id = value

    def _wait_for_page(self) -> None:
        """Wait for the page's decision, where a property can."""

    def _keep_anonymous(self) -> None:
        """The guest's id into its cookie, if it changed - written with the
        session in the same response: kept apart, the next request would send
        the old id beside the new session, and be a new visitor. And ``_pz_new``
        beside it while nothing has named the id; cleared once something has."""
        anonymous = self._anonymous
        if anonymous is None or not self._used:
            return
        visitor_id, new = anonymous._state
        if visitor_id != self._from_cookie:
            self.cookies.append((COOKIE_USER, visitor_id))
            self._from_cookie = visitor_id
        if new != self._new_cookie:
            self.cookies.append((COOKIE_NEW, "1" if new else ""))
            self._new_cookie = new

    def __repr__(self) -> str:
        return "<personyze.{0} user_id={1!r} document={2!r}>".format(type(self).__name__, self._user_id, self.document)


# -- sync ----------------------------------------------------------------------


class Visitor(_Bound):
    """A client bound to one visitor: ``request.personyze`` and its kin.

    Handlers never pass a user id around, and so cannot pass the wrong one. The
    request's language and device go with every call.
    """

    def __init__(self, client: Any, begun: _Begun, page: Optional["concurrent.futures.Future[Decisions]"], wait: float) -> None:
        super().__init__(client, begun, page)
        # One deadline for every wait of the request: each wait used to get the
        # whole budget again, and a slow pool could hold a page for it three or
        # four times over.
        self._deadline = time.monotonic() + wait

    def _remaining(self) -> float:
        return max(0.0, self._deadline - time.monotonic())

    def _wait_for_page(self) -> None:
        self._settle()

    @property
    def page(self) -> Optional[Decisions]:
        """With ``inject``: the decision the integration asked for this page as the request arrived.

        Use it rather than calling :meth:`decide` for the same document -
        Personyze never executes an action twice on one document, so a second
        ``decide()`` comes back empty. ``None`` for a request with no document
        to decide. Raises only as ``decide()`` raises: a bad key or a malformed
        request.
        """
        if self._page is None:
            return None
        try:
            return self._page.result(timeout=self._remaining())
        except concurrent.futures.TimeoutError:
            return Decisions.failure(TransportError("the page's decision did not come in time", operation="decide"))

    def _settle(self) -> None:
        # Every call of the request after the page's decision: they share one
        # session, and the decision may still be on its way, on another thread.
        if self._page is not None:
            try:
                self._page.result(timeout=self._remaining())
            except Exception:
                pass

    def finish(self) -> Dict[str, str]:
        """The cookies to set on the response, once the page's decision is in.

        Waited for even when the response is not one the content goes into (a
        redirect, a 404): the decision's session is written back when it
        arrives, and a session cookie left behind on a first visit made the next
        page open another session, counted as another new visitor.
        """
        self._settle()
        # The session goes to its store here, on the request's thread, before the
        # response is final - written by the call that saved it, it went from a
        # pool thread, and after the response it was lost. The guest's id goes
        # with it: the answer that brought the session may have named another.
        self._session.flush()
        self._keep_anonymous()
        return dict(self.cookies)

    def decide(self, document: str, **kwargs: Any) -> Decisions:
        """:meth:`personyze.Client.decide` for this visitor, with the request's context."""
        self._settle()
        options, context = _split(self.context, kwargs)
        return self.client.decide(self.user_id, document, **options, **context)

    def report_executed(self, action_id: Union[int, str]) -> Decisions:
        self._settle()
        return self.client.report_executed(self.user_id, action_id)

    def report_engaged(self, action_id: Union[int, str]) -> Decisions:
        """The Clicks criterion, and only that one."""
        self._settle()
        return self.client.report_engaged(self.user_id, action_id)

    def report_closed(self, action_id: Union[int, str]) -> Decisions:
        self._settle()
        return self.client.report_closed(self.user_id, action_id)

    def report_purchase(self, product_id: str, *, action_id: Optional[Union[int, str]] = None, quantity: Optional[int] = None) -> Decisions:
        self._settle()
        return self.client.report_purchase(self.user_id, product_id, action_id=action_id, quantity=quantity)

    def set_profile(self, fields: Mapping[str, Any]) -> Decisions:
        self._settle()
        return self.client.set_profile(self.user_id, fields)

    def track(self, commands: Sequence[Sequence[Any]]) -> Decisions:
        self._settle()
        return self.client.track(self.user_id, commands)


class Personalizer(_Common):
    """The per-request work of a synchronous integration (WSGI, Django, Flask).

    One per integration instance: it holds the shared client and the caches
    that are the same for every visitor - action content, placeholders, the tag
    snippet. Never a decision: those are per visitor and per document (SPEC
    section 8).
    """

    def begin(
        self,
        view: RequestView,
        *,
        session_load: Optional[Callable[[], Optional[str]]] = None,
        session_save: Optional[Callable[[str], Any]] = None,
    ) -> Visitor:
        """Settle who the visitor is for this request, and start the page's decision.

        ``session_load`` / ``session_save`` put the session somewhere other than
        the ``_pz_sid`` cookie - the framework's own session. The cookies to set
        accumulate on ``visitor.cookies``; the integration writes them.
        """
        begun = self._settle_request(view, session_load, session_save)
        # Read the store here, on the request's thread: a Django session backed by
        # the database must not be loaded from the pool's thread.
        begun.session.prime()
        client = self.client.with_session_store(begun.session)
        page = None
        if begun.document is not None:
            page = _POOL.submit(client.decide, begun.user_id, begun.document, handoff=begun.handoff, **begun.context)
        # The client's own budget, plus room for a busy pool.
        return Visitor(client, begun, page, self.client.timeout + 2.0)

    def transform(self, visitor: Visitor, html: str, view: RequestView) -> str:
        """The page with the content in it - and the tag, with ``tracker``. Fails open: any
        failure sends the page as it was, and reaches ``on_error``."""
        if visitor._page is None:
            return html
        try:
            if self.options.tracker:
                return self._with_tracker(visitor, html, view)
            decisions = visitor.page
            if decisions is None or not decisions:
                self._on_inject(dict(_EMPTY_REPORT), view)
                return html
            units, skipped = self.catalog.units(visitor.client, decisions)  # type: ignore[union-attr]
            out, report = inject_units(html, units)
            report["skipped"][:0] = skipped
            if report["injected"]:
                self._later(visitor, _executed(report))
            self._on_inject(report, view)
            return out
        except (AuthError, BadRequestError):
            # The decision's own failure, already reported by the client.
            return html
        except Exception as exc:
            self._report(visitor.client, exc, "inject", visitor.user_id)
            return html

    def _with_tracker(self, visitor: Visitor, html: str, view: RequestView) -> str:
        """The page with the tag on it, and the visit handed over to it.

        Units go in marked for adoption, templates included, and are not
        reported executed here: the tag reports them as it adopts them, and
        reporting here too would count each one twice. Without the snippet (it
        could not be fetched) the page gets plain injection; without a decision
        the page still gets the tag, which then logs and decides the page itself.
        """
        try:
            code = self.snippet.get(visitor.client)  # type: ignore[union-attr]
        except Exception as exc:
            self._report(visitor.client, exc, "tracker", visitor.user_id)
            code = ""
        try:
            decisions = visitor.page
        except (AuthError, BadRequestError):
            decisions = None  # already reported by the client
        except Exception as exc:
            self._report(visitor.client, exc, "decide", visitor.user_id)
            decisions = None
        out, report = html, dict(_EMPTY_REPORT)
        if decisions:
            units, skipped = self.catalog.units(visitor.client, decisions, templates=bool(code))  # type: ignore[union-attr]
            out, report = inject_units(html, units, mark=bool(code))
            report["skipped"][:0] = skipped
            if not code and report["injected"]:
                self._later(visitor, _executed(report))
        self._on_inject(report, view)
        if not code:
            return out
        handoff = decisions.raw.get("handoff") if decisions else None
        return into_head(out, (ssr_script(handoff) if handoff else "") + code)

    def _later(self, visitor: Visitor, commands: List[List[Any]]) -> None:
        """Sent once the page is: one round trip fewer in front of the render."""

        def send() -> None:
            try:
                visitor.client.track(visitor.user_id, commands)
            except Exception as exc:  # track() raises only configuration errors
                self._report(visitor.client, exc, "inject", visitor.user_id)

        _POOL.submit(send)


# -- async ---------------------------------------------------------------------


class AsyncVisitor(_Bound):
    """:class:`Visitor` for ``asyncio`` - ``request.state.personyze`` under ASGI."""

    def __init__(self, client: Any, begun: _Begun, page: Optional["asyncio.Task[Decisions]"]) -> None:
        super().__init__(client, begun, page)

    async def page(self) -> Optional[Decisions]:
        """See :attr:`Visitor.page`."""
        if self._page is None:
            return None
        return await asyncio.shield(self._page)

    async def _settle(self) -> None:
        if self._page is not None:
            try:
                await asyncio.shield(self._page)
            except Exception:
                pass

    async def finish(self) -> Dict[str, str]:
        """See :meth:`Visitor.finish`."""
        await self._settle()
        self._session.flush()
        self._keep_anonymous()
        return dict(self.cookies)

    async def decide(self, document: str, **kwargs: Any) -> Decisions:
        await self._settle()
        options, context = _split(self.context, kwargs)
        return await self.client.decide(self.user_id, document, **options, **context)

    async def report_executed(self, action_id: Union[int, str]) -> Decisions:
        await self._settle()
        return await self.client.report_executed(self.user_id, action_id)

    async def report_engaged(self, action_id: Union[int, str]) -> Decisions:
        await self._settle()
        return await self.client.report_engaged(self.user_id, action_id)

    async def report_closed(self, action_id: Union[int, str]) -> Decisions:
        await self._settle()
        return await self.client.report_closed(self.user_id, action_id)

    async def report_purchase(self, product_id: str, *, action_id: Optional[Union[int, str]] = None, quantity: Optional[int] = None) -> Decisions:
        await self._settle()
        return await self.client.report_purchase(self.user_id, product_id, action_id=action_id, quantity=quantity)

    async def set_profile(self, fields: Mapping[str, Any]) -> Decisions:
        await self._settle()
        return await self.client.set_profile(self.user_id, fields)

    async def track(self, commands: Sequence[Sequence[Any]]) -> Decisions:
        await self._settle()
        return await self.client.track(self.user_id, commands)


class AsyncPersonalizer(_Common):
    """:class:`Personalizer` for an :class:`~personyze.AsyncClient` (ASGI)."""

    def begin(
        self,
        view: RequestView,
        *,
        session_load: Optional[Callable[[], Optional[str]]] = None,
        session_save: Optional[Callable[[str], Any]] = None,
    ) -> AsyncVisitor:
        """See :meth:`Personalizer.begin`. Call it from inside the event loop."""
        begun = self._settle_request(view, session_load, session_save)
        client = self.client.with_session_store(begun.session)
        page = None
        if begun.document is not None:
            page = asyncio.ensure_future(client.decide(begun.user_id, begun.document, handoff=begun.handoff, **begun.context))
        return AsyncVisitor(client, begun, page)

    async def transform(self, visitor: AsyncVisitor, html: str, view: RequestView) -> str:
        """See :meth:`Personalizer.transform`."""
        if visitor._page is None:
            return html
        try:
            if self.options.tracker:
                return await self._with_tracker(visitor, html, view)
            decisions = await visitor.page()
            if decisions is None or not decisions:
                self._on_inject(dict(_EMPTY_REPORT), view)
                return html
            units, skipped = await self.catalog.aunits(visitor.client, decisions)  # type: ignore[union-attr]
            out, report = inject_units(html, units)
            report["skipped"][:0] = skipped
            if report["injected"]:
                self._later(visitor, _executed(report))
            self._on_inject(report, view)
            return out
        except (AuthError, BadRequestError):
            # The decision's own failure, already reported by the client.
            return html
        except Exception as exc:
            await self._areport(visitor.client, exc, "inject", visitor.user_id)
            return html

    async def _with_tracker(self, visitor: AsyncVisitor, html: str, view: RequestView) -> str:
        """See :meth:`Personalizer._with_tracker`. The snippet and the decision are awaited together."""

        async def snippet() -> str:
            try:
                return await self.snippet.aget(visitor.client)  # type: ignore[union-attr]
            except Exception as exc:
                await self._areport(visitor.client, exc, "tracker", visitor.user_id)
                return ""

        async def decision() -> Optional[Decisions]:
            try:
                return await visitor.page()
            except (AuthError, BadRequestError):
                return None  # already reported by the client
            except Exception as exc:
                await self._areport(visitor.client, exc, "decide", visitor.user_id)
                return None

        code, decisions = await asyncio.gather(snippet(), decision())
        out, report = html, dict(_EMPTY_REPORT)
        if decisions:
            units, skipped = await self.catalog.aunits(visitor.client, decisions, templates=bool(code))  # type: ignore[union-attr]
            out, report = inject_units(html, units, mark=bool(code))
            report["skipped"][:0] = skipped
            if not code and report["injected"]:
                self._later(visitor, _executed(report))
        self._on_inject(report, view)
        if not code:
            return out
        handoff = decisions.raw.get("handoff") if decisions else None
        return into_head(out, (ssr_script(handoff) if handoff else "") + code)

    async def _areport(self, client: Any, exc: BaseException, operation: str, user_id: Any) -> None:
        result = self._report(client, exc, operation, user_id)
        if asyncio.iscoroutine(result):
            try:
                await result
            except Exception:  # pragma: no cover
                pass

    def _later(self, visitor: AsyncVisitor, commands: List[List[Any]]) -> None:
        async def send() -> None:
            try:
                await visitor.client.track(visitor.user_id, commands)
            except Exception as exc:
                await self._areport(visitor.client, exc, "inject", visitor.user_id)

        task = asyncio.ensure_future(send())
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)

