"""The client: one endpoint, a few calls, and a very opinionated failure policy.

:class:`Client` is synchronous; :class:`~personyze.aio.AsyncClient` is the same
client for ``asyncio``. Everything they share - configuration, validation, what
goes on the wire, what a status means, how a failure is reported - lives in
:class:`_ClientBase`, so the two cannot drift apart.
"""

from __future__ import annotations

import base64
import json
import logging
import numbers
import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Union
from urllib.parse import quote, urlsplit

from .decisions import Decisions
from .errors import (
    AuthError,
    BadRequestError,
    ConfigurationError,
    EventsNotLoggedError,
    PersonyzeError,
    ThrottledError,
    TransportError,
    redact,
)
from .sessions import MemorySessionStore, SessionStore, is_session_expired, session_start_time, session_user, visitor_of
from .transport import HttpRequest, HttpResponse, Transport, default_transport
from .visitor_ids import PROTOCOL, AnonymousId

__all__ = ["Client"]

logger = logging.getLogger("personyze")

DEFAULT_BASE_URL = "https://app.personyze.com"
DEFAULT_TIMEOUT = 1.0

#: SPEC section 5: at most one retry, full stop. Larger values are clamped rather
#: than honoured — a retry storm against a personalization endpoint turns a slow
#: minute into an outage.
MAX_RETRIES = 1

#: A retry is only worth starting if a useful slice of the budget survives.
#: Below this, the retry would just time out too and double the latency the page
#: already paid.
MIN_RETRY_BUDGET_FRACTION = 0.1

#: Extra request fields the wire understands. Enumerated so a typo raises here
#: instead of being posted, ignored, and quietly costing you a targeting rule.
CONTEXT_FIELDS = frozenset(
    {
        "languages",
        "time_zone",
        "screen",
        "os",
        "platform",
        "device_type",
        "noti_enabled",
        "past_sessions",
    }
)

#: What a handoff may say about the browser's request (SPEC section 10.1).
HANDOFF_FIELDS = frozenset({"url", "referrer", "user_agent", "accept_language", "ip"})

#: What ``actions()`` asks of ``GET /rest/actions``: enough to render an action
#: (SPEC section 10) - the same request the Android SDK makes.
ACTION_COLUMNS = (
    "id",
    "content_type",
    "content_param",
    "content_begin",
    "content_end",
    "placeholders",
    "placeholder_order",
)

#: What ``placeholders()`` asks for unless told otherwise.
PLACEHOLDER_COLUMNS = ("id", "name", "html_id", "units_count_max")

_COLUMN = re.compile(r"[a-z][a-z0-9_]*")

#: Who a call is about: your own id for the visitor (an ``int`` or a ``str``, sent
#: as ``user_id``), or - for a visitor you have none for - an :class:`AnonymousId`,
#: Personyze's own (sent as ``pz_visitor_id``).
UserId = Union[int, str, AnonymousId]
Command = Sequence[Any]
ErrorHandler = Callable[[PersonyzeError], Any]

# What the client writes itself; `extra` may not put another in their place - a
# `user_id` beside `pz_visitor_id` is refused (400), and a `protocol` but 2 is too.
_VISITOR_FIELDS = ("protocol", "user_id", "pz_visitor_id", "pz_visitor_new")


class _IdWidth:
    """The width the account mints visitor ids at, as its last answer said (``id_bits``).

    One per client, shared by every copy :meth:`_ClientBase.with_session_store`
    makes of it: a framework integration makes one per request, and what one
    request's answer said is what the next request's guest is minted at. 32 until
    an answer says otherwise - per process, so the first mint after a start is 32
    bits with ``pz_visitor_new``, which the server mints again at 64 where the
    account does (SPEC section 1).
    """

    __slots__ = ("bits",)

    def __init__(self) -> None:
        self.bits = 32


class _ClientBase:
    """Configuration and every rule the sync and async clients share."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = MAX_RETRIES,
        session_store: Optional[Any] = None,
        on_error: Optional[ErrorHandler] = None,
        raise_config_errors: bool = True,
        transport: Optional[Any] = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise ConfigurationError("api_key is required")
        self._api_key = api_key.strip()
        self._base_url = self._validate_base_url(base_url)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ConfigurationError("timeout must be a positive number of seconds")
        self._timeout = float(timeout)
        self._retries = max(0, min(int(retries), MAX_RETRIES))
        self._session_store = session_store or MemorySessionStore()
        self._on_error = on_error
        self._raise_config_errors = bool(raise_config_errors)
        self._transport = transport or self._default_transport()
        self._clock = clock
        self._wall_clock = wall_clock
        self._width = _IdWidth()
        # Built once. Kept out of every other attribute so that dumping the
        # object cannot leak the key by accident.
        self._auth_header = "Basic " + base64.b64encode(
            ("api:" + self._api_key).encode("utf-8")
        ).decode("ascii")

    @staticmethod
    def _default_transport() -> Any:
        return default_transport()

    @staticmethod
    def _validate_base_url(base_url: str) -> str:
        """Reject anything that would put the key on the wire in clear text.

        This is a construction-time refusal, not a request-time one: by the time
        a request is in flight the key has already left the process, and "we
        raised on the second call" is not a security property.
        """
        if not isinstance(base_url, str) or not base_url.strip():
            raise ConfigurationError("base_url is required")
        parts = urlsplit(base_url.strip())
        if parts.scheme == "http":
            raise ConfigurationError(
                "refusing to send the API key over plain http; use https:// in base_url"
            )
        if parts.scheme != "https":
            raise ConfigurationError(
                "base_url must be an https:// URL (got scheme {0!r})".format(parts.scheme)
            )
        if not parts.netloc:
            raise ConfigurationError("base_url must include a host")
        path = parts.path.rstrip("/")
        if path.endswith("/rest"):
            # Tolerate the form people copy out of the wiki's curl examples.
            path = path[: -len("/rest")]
        return "{0}://{1}{2}".format(parts.scheme, parts.netloc, path)

    def __repr__(self) -> str:
        # No api_key, ever. This object ends up in Django debug pages, Sentry
        # frames and `print(client)` while debugging.
        return "<personyze.{0} base_url={1!r} timeout={2!r} retries={3!r}>".format(
            type(self).__name__, self._base_url, self._timeout, self._retries
        )

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def timeout(self) -> float:
        """Seconds for a whole call, retry included."""
        return self._timeout

    @property
    def session_store(self) -> Any:
        return self._session_store

    @property
    def id_bits(self) -> int:
        """The width the account mints new visitor ids at, as its last answer said: 32 or 64.

        32 until an answer has said. Shared with every copy
        :meth:`with_session_store` makes.
        """
        return self._width.bits

    def anonymous_id(self) -> AnonymousId:
        """A new visitor nothing is known about, minted at :attr:`id_bits` (SPEC section 3).

        Pass it as the ``user_id`` of the calls for that visitor, and keep its
        ``id`` once they are done - the first answer may name another one,
        which the client adopts into it. The framework integrations do all of
        that for a guest, in the ``_pz_uid`` cookie.
        """
        return AnonymousId.mint(self._width.bits)

    def with_session_store(self, session_store: Any) -> Any:
        """A copy of this client bound to a different session store.

        The per-request move for web frameworks: build one client at startup with
        the shared configuration, then hand each request a copy wired to *that*
        request's session. Copying is a few attribute assignments — no key
        re-derivation, no connection setup; connections stay shared.
        """
        clone = object.__new__(type(self))
        clone.__dict__.update(self.__dict__)
        clone._session_store = session_store
        return clone

    # -- what goes on the wire ---------------------------------------------

    @staticmethod
    def _check_user_id(user_id: Any) -> UserId:
        """Refuse a visitor that is no visitor.

        ``None`` used to be sent as ``null`` - and the README's Django example
        passed ``request.user.pk``, which is ``None`` for every guest. The server
        mints a random visitor for a missing id, and a store keyed by user id
        then hands that visitor's session to the next guest: measured, two
        ``decide(None, ...)`` calls continued one visitor, so every guest of the
        site was the same person. A guest needs an id of its own - an
        :class:`AnonymousId`, which the framework integrations keep in a cookie.
        """
        if user_id is None or isinstance(user_id, bool):
            raise ConfigurationError(
                "user_id is required: your own id for the visitor, or an AnonymousId for one you "
                "have none for - client.anonymous_id() (the framework integrations do that for you)"
            )
        if isinstance(user_id, AnonymousId):
            return user_id
        if isinstance(user_id, numbers.Integral):
            return int(user_id)
        if isinstance(user_id, str):
            if not user_id.strip():
                raise ConfigurationError("user_id is required, and empty text is no id")
            return user_id
        raise ConfigurationError("user_id must be an int or a str, not {0}".format(type(user_id).__name__))

    @staticmethod
    def _owned_session(stored: Optional[str], user_id: UserId) -> Optional[str]:
        """The stored session, unless it is another visitor's.

        Sent with a valid session, ``user_id`` is ignored: the server reads the
        visitor out of field 1 of the session string. So a session stored for one
        visitor and sent for another turns the second into the first - which is
        what happened on every login: a browser session store (Flask's, Django's,
        a cookie) holds the anonymous visitor's session, the page then decides
        for the logged-in user, and the answer and every report after it were the
        anonymous visitor's. Treated as absent, the request asks for a session of
        the right visitor.

        Both sides exactly, at any width (:func:`~personyze.sessions.visitor_of`):
        an :class:`AnonymousId` is its own id, your own id is what the server
        coerces it to. A session string - field 0 reads as a start time - whose
        field 1 is no visitor id the server writes (``0``, leading zeros, past
        64 bits) is another visitor's too (SPEC section 3): sent, protocol 2
        answers ``400 Invalid session_id``, and ``decide()`` raised that for the
        rest of the session's 90 minutes. A stored value that is no session
        string at all is kept, and left to the expiry rule.
        """
        if not stored:
            return None
        owner = session_user(stored)
        if owner is None:
            return None if session_start_time(stored) > 0 else stored
        expected = visitor_of(user_id)
        if owner is not None and expected is not None and owner != expected:
            return None
        return stored

    @staticmethod
    def _context_payload(
        context: Mapping[str, Any], extra: Optional[Mapping[str, Any]]
    ) -> Dict[str, Any]:
        unknown = sorted(set(context) - CONTEXT_FIELDS)
        if unknown:
            raise ConfigurationError(
                "unknown request field(s) {0}; known fields are {1}. "
                "Pass extra={{...}} to send something this version does not model.".format(
                    ", ".join(unknown), ", ".join(sorted(CONTEXT_FIELDS))
                )
            )
        payload = {k: v for k, v in context.items() if v is not None}
        if extra:
            payload.update(extra)
        return payload

    @staticmethod
    def _handoff_payload(handoff: Optional[Mapping[str, Any]]) -> Optional[Dict[str, str]]:
        if handoff is None:
            return None
        unknown = sorted(set(handoff) - HANDOFF_FIELDS)
        if unknown:
            raise ConfigurationError(
                "unknown handoff field(s) {0}; known fields are {1}".format(
                    ", ".join(unknown), ", ".join(sorted(HANDOFF_FIELDS))
                )
            )
        if not handoff.get("url"):
            raise ConfigurationError("a handoff needs the page's url")
        return {k: str(v) for k, v in handoff.items() if v is not None}

    def _body(
        self,
        user_id: UserId,
        stored: Optional[str],
        commands: List[Any],
        payload: Dict[str, Any],
        new_session: Optional[bool],
        handoff: Optional[Dict[str, str]],
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = dict(payload)
        for name in _VISITOR_FIELDS:
            body.pop(name, None)
        # Protocol 2 (SPEC section 1): Personyze's visitor id goes as text, at
        # any width, in a field of its own; `user_id` is the customer's and is
        # coerced as it always was. Never both.
        body["protocol"] = PROTOCOL
        if isinstance(user_id, AnonymousId):
            # One snapshot: read apart, an answer adopted on another thread in
            # between sent the old id without pz_visitor_new.
            visitor_id, new = user_id._state
            body["pz_visitor_id"] = visitor_id
            if new:
                body["pz_visitor_new"] = True
        else:
            body["user_id"] = user_id
        if stored:
            body["session_id"] = stored
        if new_session is None:
            # SPEC section 3: computed here, never hard-coded.
            #
            # `new_session: true` next to a live session does not mean "recover
            # if stale" — it means start a new session, and the server obeys by
            # zeroing the start time and bumping the session counter. Sending it
            # unconditionally opens a new session on every request, which
            # re-buckets the visitor in any per-session A/B rotation and pins
            # bounce rate at 100%. Omitting it unconditionally is the other
            # failure: a stale or corrupt id then answers 400 Invalid session_id.
            new_session = is_session_expired(stored, self._wall_clock())
        if new_session:
            body["new_session"] = True
        # Absent means false on the wire (`input.get('new_session', false)`), so
        # a computed False simply leaves the key off.
        body["commands"] = [list(c) for c in commands]
        if handoff:
            body["handoff"] = handoff
        return body

    def _heard(self, user_id: UserId, decisions: Decisions) -> str:
        """What an answer says besides the decision; returns the store key its session goes under.

        ``id_bits`` is kept for the next guest minted. For an
        :class:`AnonymousId`, ``pz_visitor_id`` is the visitor from now on: a
        new id the server minted again at the account's width, or one it
        replaced. It is adopted here, and the caller saves the answer's session
        under it right after - one step, so a store keyed by visitor finds the
        session under the id the next call sends, and the next call sends the
        id beside the session that names it. An answer that names the same id
        still ends ``pz_visitor_new``: the server has it now.

        An answer with no ``pz_visitor_id`` comes from a server before protocol
        2, which ignores ``pz_visitor_id`` and logs a request without a
        ``user_id`` under a visitor of its own. Field 1 of its session names
        that one, and is adopted the same way - a safety net only (SPEC section
        1, "The server first"): without it every request was a new visitor, its
        session thrown away each time as somebody else's.
        """
        bits = decisions.id_bits
        if bits is not None:
            self._width.bits = bits
        if isinstance(user_id, AnonymousId):
            named = decisions.pz_visitor_id
            if named is None:
                owner = session_user(decisions.session_id)
                named = None if owner is None else str(owner)
            if named is not None:
                user_id._named(named)
        return str(user_id)

    @staticmethod
    def _unlogged(sent: Optional[int], commands: Sequence[Any], decisions: Decisions, operation: str) -> Optional[EventsNotLoggedError]:
        """Events the server answered 200 for and logged nothing of (SPEC section 1).

        A request with no Navigate whose visitor the server replaced - a new
        guest given an id at the account's width, one the account does not
        take - logs nothing: its events were the old id's, and the new visitor
        has no page view for them. The answer says so by two signs only: it
        names another ``pz_visitor_id`` (``sent`` is the visitor the request
        named), and no session. Counted as sent, a report or a purchase made
        before a new guest's first decision vanished without a word.
        """
        named = decisions.pz_visitor_id
        if named is None or decisions.session_id or (sent is not None and int(named) == sent):
            return None
        if any(str(c[0]).strip().lower() == "navigate" for c in commands if c):
            return None
        return EventsNotLoggedError(
            "{0} event(s) not logged: the server replaced this new visitor with another id ({1}), which has "
            "no page view yet - a new visitor's events must follow a Navigate (its first decide())".format(len(commands), named),
            commands=[list(c) for c in commands],
            pz_visitor_id=named,
            operation=operation,
        )

    def _hold(self, user_id: UserId, deadline: float) -> bool:
        """Wait for a call already naming this new visitor; True when this call
        is the one naming it now, and must release it (SPEC section 1).

        Two calls at once for a guest nobody has named - a page's decision and
        its view's ``report_executed()``, two threads of one request - each went
        out with ``pz_visitor_new``, and each answer brought a session of its
        own: the last saved won. Held, the second waits for the first answer and
        goes with the id and session it named. The wait is spent out of the
        call's own budget (``deadline``): one that outlasts it leaves the call to
        fail open as timed out - the server derives the same replacement for
        the same id, so a later call is still the same visitor.
        """
        if not isinstance(user_id, AnonymousId) or not user_id.new:
            return False
        remaining = deadline - self._clock()
        if not (user_id._lock.acquire(True, remaining) if remaining > 0 else user_id._lock.acquire(False)):
            return False
        if user_id.new:
            return True
        user_id._lock.release()
        return False

    @staticmethod
    def _is_write(commands: Sequence[Any]) -> bool:
        """Anything but a Navigate records an outcome, and outcomes are not idempotent.

        Such a request is not retried when no answer came back: the server may
        well have recorded it, and a double-counted purchase is worse than a
        missing one (SPEC section 5). A ``decide()`` carrying a purchase is a
        write too - it used to be retried like a bare Navigate.
        """
        return any(str(c[0]).strip().lower() != "navigate" for c in commands if c)

    def _headers(self, has_body: bool) -> Dict[str, str]:
        headers = {
            "Authorization": self._auth_header,
            "Accept": "application/json",
            "User-Agent": _user_agent(),
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _classify(self, response: HttpResponse, operation: str, expect: str) -> Any:
        """What an answer means. Returns the payload or raises.

        Raises :class:`AuthError` / :class:`BadRequestError` for the
        integration's own mistakes, :class:`ThrottledError` for 429, and
        :class:`TransportError` for anything else - its ``status`` says whether
        a retry could help (only a 5xx).
        """
        status = response.status
        text = redact(response.body or "", self._api_key)
        if status == 200:
            if expect == "text":
                return response.body or ""
            try:
                parsed = json.loads(response.body or ("[]" if expect == "array" else "{}"))
            except ValueError as exc:
                # A 200 we cannot read is, to the caller, the same event as no
                # answer: render the default.
                raise TransportError(
                    "malformed JSON in response: {0}".format(exc), status=200, operation=operation
                ) from None
            wanted = list if expect == "array" else dict
            if not isinstance(parsed, wanted):
                raise TransportError(
                    "expected a JSON {0}, got {1}".format("array" if expect == "array" else "object", type(parsed).__name__),
                    status=200,
                    operation=operation,
                )
            return parsed
        if status == 401:
            raise AuthError("401 unauthorized: check the API key" + _suffix(text), operation=operation)
        if status == 429:
            raise ThrottledError("429 throttled" + _suffix(text), operation=operation)
        if 300 <= status < 500:
            # 3xx included: /rest is not served where base_url points (the
            # marketing site answers 301), which is a configuration error.
            raise BadRequestError(
                "{0} {1}{2}".format(status, "redirect: is base_url an API host?" if status < 400 else "bad request", _suffix(text)),
                status=status,
                operation=operation,
            )
        raise TransportError("server error {0}{1}".format(status, _suffix(text)), status=status, operation=operation)

    @staticmethod
    def _retryable(exc: TransportError, is_write: bool) -> bool:
        """At most one retry, only for what a second attempt could fix (SPEC section 5)."""
        if exc.status is None:
            # No answer at all: retried unless the request recorded something.
            return not is_write
        return exc.status >= 500

    def _next_attempt(self, attempts_left: int, deadline: float, exc: TransportError, is_write: bool) -> bool:
        if attempts_left <= 0 or not self._retryable(exc, is_write):
            return False
        # Not enough budget left for the retry to plausibly succeed; spending it
        # only makes the page slower before it gives up.
        return deadline - self._clock() >= self._timeout * MIN_RETRY_BUDGET_FRACTION

    def _report_error(self, exc: PersonyzeError) -> Any:
        """Announce a failure without ever becoming one.

        Fires for every failure — swallowed or re-raised — so a single handler
        sees the whole picture. Wrapped in ``except Exception`` because a
        callback that raises would turn "personalization was slow" into "the
        checkout page 500s", which is the exact outcome fail-open exists to
        prevent. Returns what the callback returned, so the async client can
        await a coroutine callback.
        """
        try:
            if self._on_error is not None:
                return self._on_error(exc)
            logger.warning("personyze %s failed: %s", exc.operation or "call", exc)
        except Exception:  # pragma: no cover - defensive
            logger.exception("personyze on_error callback raised")
        return None

    @staticmethod
    def _tag(exc: PersonyzeError, operation: str, user_id: Any) -> PersonyzeError:
        exc.operation = exc.operation or operation
        exc.user_id = user_id
        return exc

    # -- other endpoints ---------------------------------------------------

    def _verdict_url(self, condition_id: Union[int, str]) -> str:
        try:
            cid = int(condition_id)
        except (TypeError, ValueError):
            raise ConfigurationError("condition_id must be an integer campaign id") from None
        return "{0}/rest/ab_test/where/condition_id={1}".format(self._base_url, quote(str(cid)))

    def _ids_url(self, object_name: str, ids: Sequence[Any], columns: Sequence[str]) -> Optional[str]:
        try:
            numbers_ = [int(i) for i in ids]
        except (TypeError, ValueError):
            raise ConfigurationError("{0} ids must be integers".format(object_name)) from None
        if not numbers_:
            return None
        for column in columns:
            if not _COLUMN.fullmatch(column):
                raise ConfigurationError("not a column name: {0!r}".format(column))
        return "{0}/rest/{1}/columns/{2}/where/id:{3}".format(
            self._base_url, object_name, ",".join(columns), ",".join(str(n) for n in numbers_)
        )


class Client(_ClientBase):
    """Talks to ``POST /rest/tracker-v1``.

    Thread-safe and cheap: it holds configuration, not connections (those are
    pooled by the transport, and shared), so one instance per process is the
    intended shape (see :meth:`with_session_store` for the per-request framework
    case).

    Args:
        api_key: Account API key. Account-wide read/write, so it is a secret —
            it never appears in :func:`repr`, log output, or exception text.
        base_url: Override for white labels and testing. Must be ``https``.
            ``/rest`` is served on ``app.personyze.com``, ``api.personyze.com``,
            ``counter*.personyze.com`` and ``segment.personyze.com`` — but *not*
            on ``personyze.com`` or ``qa.personyze.com``, which answer 301/404.
        timeout: Seconds for the **whole call**, retry included - name lookup,
            connect, TLS, headers and body. 1 s by default because this call sits
            in front of a page render; if it cannot answer in a second, the
            default content is the better answer.
        retries: 0 or 1. See :data:`MAX_RETRIES`.
        session_store: Where to keep ``session_id`` between requests. Defaults to
            in-process memory, which is right for scripts and wrong for a
            multi-worker web server — see :mod:`personyze.sessions`.
        on_error: Called with the exception for every failure, including the ones
            that are swallowed and the ones that are then raised. The exception
            carries ``.operation`` and ``.user_id``. Defaults to a warning on the
            ``personyze`` logger, because a dropped conversion report that nobody
            hears about is how A/B results go quietly wrong.
        raise_config_errors: The explicit opt-out from SPEC section 5. Leave it
            True: 400/401 mean the integration is broken, and swallowing that
            gives you a site that serves default content forever and looks fine.
        transport: Injection point for the HTTP call — tests, or a pooled
            ``requests``/``httpx`` session. Defaults to the shared
            :class:`~personyze.transport.PooledTransport`.
        clock: Monotonic source for the request time budget. Injected so retry
            and deadline rules can be tested without sleeping.
        wall_clock: Unix-time source for deciding whether the stored session has
            expired. Separate from ``clock`` on purpose: session start times are
            wall-clock timestamps read out of the session string, and
            :func:`time.monotonic` is not comparable with those.
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = MAX_RETRIES,
        session_store: Optional[SessionStore] = None,
        on_error: Optional[ErrorHandler] = None,
        raise_config_errors: bool = True,
        transport: Optional[Transport] = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(
            api_key,
            base_url=base_url,
            timeout=timeout,
            retries=retries,
            session_store=session_store,
            on_error=on_error,
            raise_config_errors=raise_config_errors,
            transport=transport,
            clock=clock,
            wall_clock=wall_clock,
        )

    # -- public API --------------------------------------------------------

    def decide(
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
        """Ask what this user should see at ``document``. Never raises on a bad network.

        ``user_id`` is your own id for the visitor - or, for one you have none
        for, an :class:`~personyze.AnonymousId` (:meth:`anonymous_id`), whose
        ``id`` the answer may change: keep it after the call.

        ``document`` is any URL-encoded text — ``"urn:personyze:doc:checkout"``,
        a path, a screen name — and shows up in the dashboard. It is sent
        verbatim, so encode anything exotic yourself.

        A ``Navigate`` command is always sent, because Personyze will not execute
        the same action twice on the same "page" and only answers with new
        actions when it sees one (SPEC section 4). Anything in ``commands`` is
        sent *before* it, in order, so "log the add-to-cart and then tell me what
        to show" is one round trip rather than two::

            decisions = client.decide(
                user_id, "urn:personyze:doc:cart",
                commands=[["Product Added to cart", "SKU-1"]],
            )

        On timeout, connection failure, 5xx or 429 this returns an empty
        :class:`~personyze.decisions.Decisions` and reports through
        ``on_error``: a personalization call must never take down the page it
        personalizes. The page takes the same branch as for "no actions
        matched"; :attr:`Decisions.failed` tells the two apart for a caller who
        cares. 400 and 401 still raise — those are bugs in the integration, not
        weather.

        ``handoff`` is for a page that will also carry the Personyze tag: what
        the browser's request looked like (``url``, ``referrer``,
        ``user_agent``, ``accept_language``, ``ip``), so the page is decided as
        the tag's own page view would be, and the answer carries
        ``raw["handoff"]`` for the tag (SPEC section 10.1). The framework
        integrations' ``tracker`` option does all of that.

        ``new_session`` defaults to ``None``, which means **compute it** from the
        stored session (:func:`~personyze.sessions.is_session_expired`), and that
        default is the correct one for essentially every caller.

        It is not a "recover if stale" flag. Sent alongside a **valid** session,
        ``new_session: true`` tells the server to *start a new session*, and the
        server does: it zeroes the session start time and increments the session
        counter. A client that sends it every time therefore opens a new session
        on every request — three calls come back with session counters 1, 2, 3
        instead of 1, 1, 1. So the parameter is a **force override**, not a
        default:

        * ``None`` (default) — new session only when nothing is stored, the
          stored one has passed the server's 90 minute timeout, or it belongs to
          another visitor;
        * ``True`` — force a new session even if the stored one is live. Use it
          when *your* application decided the visit is new (a logout, a fresh
          checkout), not to be safe;
        * ``False`` — never ask for a new session, so a stale or corrupt stored
          id raises ``400 Invalid session_id`` instead of healing.
        """
        user_id = self._check_user_id(user_id)
        payload = self._context_payload(context, extra)
        batch: List[Any] = list(commands or [])
        batch.append(["Navigate", document])
        return self._exchange(user_id, batch, payload, new_session, self._handoff_payload(handoff), operation="decide")

    def report_executed(self, user_id: UserId, action_id: Union[int, str]) -> Decisions:
        """Tell Personyze you actually rendered ``action_id``.

        **This is the step that makes the test scorable.** An action never
        reported ``executed`` looks like it never ran: its arm has no
        denominator, so it shows no traffic and no conversion rate, and the test
        will never conclude. Report it on the same request path that rendered the
        variant, not from a queue you might drop.
        """
        return self._status(user_id, action_id, "executed", "report_executed")

    def report_engaged(self, user_id: UserId, action_id: Union[int, str]) -> Decisions:
        """Report engagement — ``["action status", id, "target"]``.

        Feeds the **Clicks** winner criterion and nothing else. If your test is
        scored on *Products purchased*, this will not move it; report the
        purchase with attribution instead (:meth:`report_purchase`). Sending
        ``target`` and expecting a purchase-scored test to react is the single
        most common way a server-side test ends up looking like it produced
        nothing.
        """
        return self._status(user_id, action_id, "target", "report_engaged")

    def report_closed(self, user_id: UserId, action_id: Union[int, str]) -> Decisions:
        """The visitor dismissed the action — ``["action status", id, "close"]``."""
        return self._status(user_id, action_id, "close", "report_closed")

    def report_purchase(
        self,
        user_id: UserId,
        product_id: str,
        *,
        action_id: Optional[Union[int, str]] = None,
        quantity: Optional[int] = None,
    ) -> Decisions:
        """A purchase, attributed to the action that led to it.

        ``action_id`` is what feeds the **Products purchased** winner criterion.
        Omitting it still records the purchase, but the A/B test cannot credit it
        to an arm, so a test scored on purchases stays at zero.
        """
        user_id = self._check_user_id(user_id)
        return self._exchange(user_id, [_purchase_command(product_id, action_id, quantity)], {}, None, None, operation="report_purchase")

    def set_profile(self, user_id: UserId, fields: Mapping[str, Any]) -> Decisions:
        """Write fields onto the visitor's profile — ``["User Profile", name, value, ...]``."""
        user_id = self._check_user_id(user_id)
        command = _profile_command(fields)
        if command is None:
            return Decisions.empty()
        return self._exchange(user_id, [command], {}, None, None, operation="set_profile")

    def track(
        self,
        user_id: UserId,
        commands: Sequence[Command],
        *,
        new_session: Optional[bool] = None,
        extra: Optional[Mapping[str, Any]] = None,
        **context: Any,
    ) -> Decisions:
        """Send arbitrary commands with no ``Navigate``: events in, no new actions out.

        The escape hatch. Everything the wire accepts and the typed helpers do
        not model goes here — cart and catalog events, article events — so that
        "the SDK doesn't have a method for it" never becomes a reason to
        hand-roll HTTP with the API key::

            client.track(user_id, [
                ["Product Added to cart", "SKU-1", "quantity", 2],
                ["Products Purchased"],
            ])

        No commands, no request. Fails open like :meth:`decide`, but never
        silently: ``on_error`` fires, because a dropped conversion is invisible
        in the results rather than obviously broken.

        ``new_session`` behaves exactly as in :meth:`decide` — leave it ``None``
        so it is computed. Forcing ``True`` here splits the visitor's session in
        two around an event they never navigated for.
        """
        user_id = self._check_user_id(user_id)
        payload = self._context_payload(context, extra)
        if not commands:
            return Decisions.empty()
        return self._exchange(user_id, list(commands), payload, new_session, None, operation="track")

    def verdict(self, condition_id: Union[int, str]) -> Dict[str, Any]:
        """Read the A/B verdict for one campaign — ``GET /rest/ab_test``.

        Read-only and session-free: it never promotes a winner and never touches
        the user's session. Returns the response verbatim; ``has_winner`` is the
        headline and ``message`` says what is still missing when there is none
        ("not enough sessions", "minimum duration not reached"), which is the
        field worth putting on a dashboard.

        Unlike :meth:`decide`, this one **raises** on failure. It runs in
        dashboards and cron jobs, not in front of a render, and a verdict that
        silently reads as "no winner" because the call failed is worse than an
        exception.
        """
        return self._get(self._verdict_url(condition_id), "verdict", "object")

    def actions(self, ids: Sequence[int]) -> List[Dict[str, Any]]:
        """Action content by id — what ``GET /rest/actions`` says about rendering each one.

        The HTML (``content_begin`` and ``content_end`` around the visitor's
        ``data``), the placeholders it goes into and its order among them: what
        content injection places with. Not per visitor, so it may be cached by
        ``cache_version`` (:class:`~personyze.inject.ContentCatalog` does).
        Raises on failure, like :meth:`verdict`, but leaves ``on_error`` to the
        caller - see :meth:`_get`.
        """
        url = self._ids_url("actions", ids, ACTION_COLUMNS)
        return self._get(url, "actions", "array", report=False) if url else []

    def placeholders(self, ids: Sequence[int], columns: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        """Placeholder definitions by id: where on a page an action's content goes. Raises on failure."""
        url = self._ids_url("placeholders", ids, columns or PLACEHOLDER_COLUMNS)
        return self._get(url, "placeholders", "array", report=False) if url else []

    def tracker_code(self) -> str:
        """The account's tracker snippet - the ``<script>`` a site pastes to install the tag.

        Not per visitor; cache it (:class:`~personyze.handoff.SnippetCache`
        does). Raises on failure.
        """
        return self._get("{0}/rest/tracker_code".format(self._base_url), "tracker_code", "text", report=False)

    # -- internals ---------------------------------------------------------

    def _status(self, user_id: UserId, action_id: Union[int, str], status: str, operation: str) -> Decisions:
        user_id = self._check_user_id(user_id)
        # Computed new_session, like every other call: reporting an outcome must
        # land in the session the action was shown in, not open a fresh one.
        return self._exchange(user_id, [["action status", action_id, status]], {}, None, None, operation=operation)

    def _exchange(
        self,
        user_id: UserId,
        commands: List[Any],
        payload: Dict[str, Any],
        new_session: Optional[bool],
        handoff: Optional[Dict[str, str]],
        *,
        operation: str,
    ) -> Decisions:
        """Build, send, store the session (under the visitor the answer names), and apply the fail-open policy.

        One budget for the whole call: a wait for a new guest's first answer
        (:meth:`_hold`) is spent out of it, not added to it - a held call took up
        to twice the timeout (the confirm review of P7)."""
        deadline = self._clock() + self._timeout
        held = self._hold(user_id, deadline)
        try:
            return self._exchange_held(user_id, commands, payload, new_session, handoff, operation=operation, deadline=deadline)
        finally:
            if held:
                user_id._lock.release()  # type: ignore[union-attr]

    def _exchange_held(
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
        stored = self._owned_session(self._load_session(key, user_id), user_id)
        body = self._body(user_id, stored, commands, payload, new_session, handoff)
        url = "{0}/rest/tracker-v1".format(self._base_url)
        try:
            raw = self._request("POST", url, body, operation=operation, is_write=self._is_write(commands), expect="object", deadline=deadline)
        except (AuthError, BadRequestError) as exc:
            self._report_error(self._tag(exc, operation, user_id))
            if self._raise_config_errors:
                raise
            return Decisions.failure(exc)
        except TransportError as exc:
            self._report_error(self._tag(exc, operation, user_id))
            return Decisions.failure(exc)

        decisions = Decisions(raw)
        key = self._heard(user_id, decisions)
        if decisions.session_id:
            self._save_session(key, decisions.session_id, user_id)
        unlogged = self._unlogged(sent, commands, decisions, operation)
        if unlogged is not None:
            self._report_error(self._tag(unlogged, operation, user_id))
            return Decisions(raw, unlogged)
        return decisions

    def _get(self, url: str, operation: str, expect: str, report: bool = True) -> Any:
        """A GET that raises on failure. ``verdict()`` also tells ``on_error``; the
        content endpoints do not, as in the Node SDK: their callers decide what a
        failure means - the content catalog expects a 400 from a server older
        than the placement columns and falls back, and reporting that as a
        failure on every start put a false alarm in front of the real ones."""
        try:
            return self._request("GET", url, None, operation=operation, is_write=False, expect=expect)
        except PersonyzeError as exc:
            if report:
                self._report_error(self._tag(exc, operation, None))
            raise

    def _load_session(self, key: str, user_id: UserId) -> Optional[str]:
        try:
            return self._session_store.load(key)
        except Exception as exc:  # a store outage must not break the page
            self._report_error(self._tag(TransportError("session store load failed: {0}".format(exc)), "session", user_id))
            return None

    def _save_session(self, key: str, session_id: str, user_id: UserId) -> None:
        try:
            self._session_store.save(key, session_id)
        except Exception as exc:
            # Losing the id costs continuity, not correctness of this response —
            # but it can re-bucket the user next time, so it is worth hearing.
            self._report_error(self._tag(TransportError("session store save failed: {0}".format(exc)), "session", user_id))

    def _request(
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
        """One call, with at most one retry inside a single time budget."""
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
                response = self._transport(HttpRequest(method, url, headers, encoded, remaining))
                return self._classify(response, operation, expect)
            except TransportError as exc:
                exc.operation = operation
                last = exc
            if not self._next_attempt(attempts_left, deadline, last, is_write):
                break
        raise last


def _purchase_command(product_id: Any, action_id: Any, quantity: Any) -> List[Any]:
    command: List[Any] = ["Product Purchased", str(product_id)]
    if action_id is not None:
        command += ["action_id", action_id]
    if quantity is not None:
        command += ["quantity", quantity]
    return command


def _profile_command(fields: Mapping[str, Any]) -> Optional[List[Any]]:
    command: List[Any] = ["User Profile"]
    for key, value in fields.items():
        command += [str(key), value]
    return command if len(command) > 1 else None


def _suffix(text: str) -> str:
    """Attach the server's plain-text explanation, trimmed. Bodies are text, not JSON."""
    text = (text or "").strip().replace("\n", " ")
    if not text:
        return ""
    if len(text) > 200:
        text = text[:200] + "..."
    return ": " + text


def _user_agent() -> str:
    from . import __version__

    return "personyze-python/{0}".format(__version__)
