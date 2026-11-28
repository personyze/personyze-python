"""Where the ``session_id`` lives between requests.

This is the part a port has to get right (SPEC section 3). ``session_id`` *is*
the conversation: lose it and Personyze starts a new session, which can re-bucket
the user into the other A/B arm. Every number downstream then describes a user
who was in both arms.

So the storage choice is never implicit. A client without a store keeps sessions
in process memory, which is correct for a script and wrong for anything with more
than one worker — pass a real store on the way in.

Two operations, deliberately. ``load(key)`` and ``save(key, session_id)`` are
enough for a cookie, a Django session, Redis, or a row in your users table, and
anything richer would start dictating how you store state.

About ``key``: it is ``str(user_id)`` - for an :class:`~personyze.AnonymousId`,
its id, and when the server's answer names another id for that visitor the
session is saved under the new one. Stores that hang off a *framework* session
(:class:`DjangoSessionStore`, :class:`FlaskSessionStore`) ignore it, because that
session is already scoped to exactly one visitor — keying inside it by user id
would only matter if one browser session belonged to two users, and if that
happens you have a bigger problem than session ids.
"""

from __future__ import annotations

import abc
import math
import re
import threading
import time
import zlib
from decimal import Decimal
from typing import Any, Callable, Dict, Mapping, Optional

from .visitor_ids import AnonymousId

__all__ = [
    "SessionStore",
    "MemorySessionStore",
    "CookieSessionStore",
    "DjangoSessionStore",
    "FlaskSessionStore",
    "SESSION_TTL_SECONDS",
    "SESSION_EXPIRY_MARGIN_SECONDS",
    "session_start_time",
    "session_user",
    "server_user_id",
    "visitor_of",
    "is_session_expired",
]

#: Default name for the cookie / framework-session slot holding the session id.
DEFAULT_KEY_NAME = "personyze_session_id"

#: The server's own session timeout. A session idle for longer than this is
#: finished, and the next request has to open a new one explicitly.
SESSION_TTL_SECONDS = 90 * 60

#: A few seconds of slack, so a session standing right on the edge of expiry is
#: renewed deliberately here rather than rejected mid-flight by the server.
SESSION_EXPIRY_MARGIN_SECONDS = 5

#: Field 0 of the session string: the leading run of digits.
# Width-limited on purpose. An unbounded ``\d+`` turns a corrupted value like
# ``99999999999999999999 ...`` into a timestamp in the year 5138, which never
# compares as expired -- so ``new_session`` stays False, the server answers
# ``400 Invalid session_id``, and it does so on every request from then on. The
# recovery below depends on garbage reading as expired. A Unix second stays ten
# digits until 2286, so nothing legitimate is refused.
_LEADING_DIGITS = re.compile(r"\s*(\d{1,10})(?:\s|$)", re.ASCII)


def session_start_time(session_id: Optional[str]) -> int:
    """The Unix timestamp the session started, read out of the session string.

    The session string is opaque with exactly one exception: it is
    space-separated, and field 0 is the session start time. The server
    guarantees a client may read that field; everything after it stays opaque
    and must not be interpreted.

    Anything unparseable — ``None``, ``""``, whitespace, a truncated cookie, a
    value some other system wrote into the same slot — yields ``0``, which
    compares as "started in 1970" and therefore as long expired. That is what
    makes a corrupt stored session heal itself on the next request instead of
    answering ``400 Invalid session_id`` forever.
    """
    if not session_id or not isinstance(session_id, str):
        return 0
    match = _LEADING_DIGITS.match(session_id)
    if match is None:
        return 0
    try:
        return int(match.group(1))
    except ValueError:  # pragma: no cover - the regex already guarantees digits
        return 0


# Field 1 as the server writes it (parseUserId): up to 19 digits and a sign since
# protocol 2 - the ten this read before made a 64-bit visitor's session nobody's -
# no leading zeros, no '+', never 0.
_SESSION_USER = re.compile(r"-?[1-9]\d{0,18}", re.ASCII)
_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1

# What JavaScript's Number() accepts from a string, for server_user_id(). Decimal
# with an optional fraction and exponent, or a 0x / 0o / 0b literal (unsigned).
_JS_DECIMAL = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
_JS_RADIX = re.compile(r"0(?:[xX]([0-9a-fA-F]+)|[oO]([0-7]+)|[bB]([01]+))")
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")
# What JavaScript trims: its WhiteSpace and LineTerminator, BOM included. Not
# Python's str.strip(), which keeps the BOM and trims \x1c-\x1f.
_JS_SPACE = "\t\n\x0b\x0c\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"

_INT32_MIN = -0x80000000
_INT32_MAX = 0x7FFFFFFF


def session_user(session_id: Optional[str]) -> Optional[int]:
    """The visitor a session string belongs to: field 1, or ``None`` if unreadable.

    This is the field that decides who a request is about. Sent with a valid
    session, ``user_id`` is ignored: the server reads the visitor out of the
    session string (``tracker_v1.ts``, ``userId = parts[1]``). So a session
    stored for one visitor and sent for another makes the second one the first.

    Read exactly, at any width up to signed 64 bits - an ``int``, never a
    ``float``: two 64-bit visitors a double cannot tell apart would own each
    other's sessions. And only as the server writes it: ``0``, leading zeros, a
    ``+`` or past 64 bits is no visitor (``None``) - protocol 2 refuses such a
    session (``400 Invalid session_id``), so a session string holding one is
    nobody's this package would send it for.
    """
    if not session_id or not isinstance(session_id, str):
        return None
    parts = session_id.split(" ")
    if len(parts) < 2 or not _SESSION_USER.fullmatch(parts[1]):
        return None
    number = int(parts[1])
    return number if _INT64_MIN < number <= _INT64_MAX else None


def server_user_id(user_id: Any) -> Optional[int]:
    """The visitor id the server makes of ``user_id`` - your own id for a visitor -
    or ``None`` when it cannot be told.

    Mirrors the server's ``sdkUserIdOf`` (``LogVisitRequest.fromSdkTracker``),
    the same in both protocols and frozen there: a value JavaScript's ``Number()``
    reads as a non-zero 32-bit integer is that integer; anything else - a fraction
    included - is the CRC32 of its text (UTF-8), as a signed 32-bit integer.
    Checked against the server's ``sdkV1`` vectors. A text whose CRC32 is 0 names
    nobody (``None``), and so does a ``float``, which the client refuses.

    An ``int`` goes on the wire as a JSON number, which the server reads as a
    double: past 2^53 it is rounded before it is hashed, so the text hashed is
    JavaScript's for the rounded number - ``2**60`` is ``"1152921504606847000"``.
    This read ``str(user_id)``, and so never found such a visitor's session its
    own: every request opened a new one.
    """
    if user_id is None or isinstance(user_id, bool):
        return None
    if isinstance(user_id, int):
        number: Optional[float] = _js_double(user_id)
        text = _js_string(number)
    elif isinstance(user_id, float):
        return None
    else:
        text = str(user_id)
        number = _js_number(text)
    if number is not None and number != 0 and _INT32_MIN <= number <= _INT32_MAX and number.is_integer():
        return int(number)
    crc = zlib.crc32(_LONE_SURROGATE.sub("�", text).encode("utf-8"))
    if crc == 0:
        return None
    return crc - 0x100000000 if crc & 0x80000000 else crc


def visitor_of(user_id: Any) -> Optional[int]:
    """The visitor the server makes of a request about ``user_id``, or ``None``.

    An :class:`~personyze.AnonymousId` is its own id, exactly (``pz_visitor_id``);
    anything else is your own id, coerced by :func:`server_user_id`. Field 1 of
    the session a request sends must be this, or the session is another
    visitor's (SPEC section 3).
    """
    if isinstance(user_id, AnonymousId):
        return int(user_id.id)
    return server_user_id(user_id)


def _js_double(number: int) -> float:
    """The double JavaScript's ``JSON.parse`` reads an integer as: rounded past
    2^53, and Infinity past the largest double."""
    try:
        return float(number)
    except OverflowError:
        return math.inf if number > 0 else -math.inf


def _js_string(number: float) -> str:
    """JavaScript's ``String(number)``: the shortest digits that read back as the
    same double - what Python's ``repr`` finds - laid out as JavaScript lays
    them out (ECMA-262 Number::toString)."""
    if math.isnan(number):
        return "NaN"
    if math.isinf(number):
        return "-Infinity" if number < 0 else "Infinity"
    if number == 0:
        return "0"
    _, digit_tuple, exponent = Decimal(repr(abs(number))).normalize().as_tuple()
    digits = "".join(str(d) for d in digit_tuple)
    k = len(digits)
    n = int(exponent) + k
    if k <= n <= 21:
        text = digits + "0" * (n - k)
    elif 0 < n <= 21:
        text = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        text = "0." + "0" * -n + digits
    else:
        e = n - 1
        text = digits[0] + ("." + digits[1:] if k > 1 else "") + "e" + ("+" if e >= 0 else "-") + str(abs(e))
    return "-" + text if number < 0 else text


def _js_number(text: str) -> Optional[float]:
    """JavaScript's ``Number(text)``, with ``None`` for NaN and 0 for blank. ASCII
    digits only: Python's ``\\d`` and ``float()`` also take other scripts' digits,
    which JavaScript reads as NaN."""
    stripped = text.strip(_JS_SPACE)
    if not stripped:
        return 0.0
    if _JS_DECIMAL.fullmatch(stripped):
        return float(stripped)
    m = _JS_RADIX.fullmatch(stripped)
    if m:
        digits, base = next((g, b) for g, b in zip(m.groups(), (16, 8, 2)) if g)
        return float(int(digits, base))
    if stripped.lstrip("+-") == "Infinity":
        return float("-inf") if stripped.startswith("-") else float("inf")
    return None


def is_session_expired(session_id: Optional[str], now: Optional[float] = None) -> bool:
    """Whether the next request has to open a **new** session.

    This is the whole of the ``new_session`` decision, and it belongs on the
    client because the server offers no middle setting.

    ``new_session: true`` sent alongside a **valid** session does not mean
    "recover if this one is stale". It means *start a new session*, and the
    server obeys: it zeroes ``sessionStartTime`` and increments
    ``sessionCounter``. So a client that hard-codes ``true`` opens a new session
    on **every request** — measured against the live endpoint, three calls
    produced session counters 1, 2, 3 instead of 1, 1, 1. Any A/B test rotating
    per session then re-buckets the visitor on every call, bounce rate becomes
    100% because every session holds a single page view, and session-scoped
    targeting and frequency capping stop working.

    Hard-coding ``false`` (or omitting the flag) is no better: a stale or
    corrupt ``session_id`` without it answers ``400 Invalid session_id``.

    Both properties are only reachable by deciding here — the same rule the
    Android and iOS SDKs use:

        new when nothing is stored, or when the stored session has passed the
        server's 90 minute timeout.

    Args:
        session_id: What the session store handed back, if anything.
        now: Unix time in seconds. Defaults to :func:`time.time`; pass it in to
            test the boundary without waiting 90 minutes.

    Returns:
        True when the request must carry ``new_session: true``.
    """
    if not session_id:
        return True
    if now is None:
        now = time.time()
    expires_at = session_start_time(session_id) + SESSION_TTL_SECONDS
    return expires_at - SESSION_EXPIRY_MARGIN_SECONDS <= now


class SessionStore(abc.ABC):
    """Two-method interface: load the last session id, save the newest one.

    Implementations must be safe to call from whatever concurrency model the host
    uses, and must tolerate a missing value by returning ``None`` rather than
    raising — a first-time visitor is the normal case, not an error.
    """

    @abc.abstractmethod
    def load(self, key: str) -> Optional[str]:
        """Return the stored session id for ``key``, or ``None`` if there is none."""

    @abc.abstractmethod
    def save(self, key: str, session_id: str) -> None:
        """Store the newest session id. Called after every successful response."""


class MemorySessionStore(SessionStore):
    """Single-process store, for scripts, tests and one-shot jobs.

    **Not** for a web server: with more than one worker process a user's session
    id depends on which worker answered, so returning users are re-bucketed at
    random. Use a framework store or your own Redis/database one there.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: Dict[str, str] = {}

    def load(self, key: str) -> Optional[str]:
        with self._lock:
            return self._data.get(key)

    def save(self, key: str, session_id: str) -> None:
        with self._lock:
            self._data[key] = session_id

    def clear(self) -> None:
        """Forget everything. Useful between tests; equivalent to every user being new."""
        with self._lock:
            self._data.clear()


class CookieSessionStore(SessionStore):
    """Keep the session id in the visitor's browser, for a stateless server.

    Framework-agnostic on purpose: you pass in the request's cookies and a
    callable that sets a response cookie, so this works under bare WSGI, ASGI, or
    a framework this package has never heard of::

        store = CookieSessionStore(request.cookies, lambda name, value: response.set_cookie(name, value))

    The value is opaque and carries no personal data, but it does identify a
    session, so set the cookie ``HttpOnly`` and ``Secure`` in your callback.

    Build one per request: it remembers what it saved, and a later call in the
    same request reads that rather than the request's cookie. The request's
    cookies are what the browser sent, which a save cannot change - so a
    ``decide()`` followed by ``report_executed()`` on a first visit used to send
    the report with no session at all, and the tracker logged it as a new
    visitor's new session, with a visit of its own. The decision's session was
    left with one page view and its action never executed.
    """

    def __init__(
        self,
        cookies: Mapping[str, str],
        set_cookie: Callable[[str, str], Any],
        *,
        name: str = DEFAULT_KEY_NAME,
    ) -> None:
        self._cookies = cookies
        self._set_cookie = set_cookie
        self._name = name
        self._saved: Optional[str] = None

    def load(self, key: str) -> Optional[str]:
        if self._saved is not None:
            return self._saved
        value = self._cookies.get(self._name)
        return value or None

    def save(self, key: str, session_id: str) -> None:
        current = self.load(key)
        self._saved = session_id
        # Only write when it actually changed: an unnecessary Set-Cookie on every
        # response defeats downstream caching for no benefit.
        if current != session_id:
            self._set_cookie(self._name, session_id)


class DjangoSessionStore(SessionStore):
    """Store the session id inside Django's own session.

    Django already solved "keep a value for this visitor across requests",
    including the cookie, the signing and the backend choice. Reusing it means
    the Personyze session expires exactly when the user's session does, which is
    the behaviour people expect and the one that keeps A/B arms stable for as
    long as the login does.

    Construct with the request (or its ``session`` directly)::

        store = DjangoSessionStore(request)
    """

    def __init__(self, request_or_session: Any, *, name: str = DEFAULT_KEY_NAME) -> None:
        self._require_django()
        session = getattr(request_or_session, "session", request_or_session)
        if not hasattr(session, "__setitem__"):
            raise TypeError(
                "DjangoSessionStore needs a request with .session, or a session object"
            )
        self._session = session
        self._name = name

    @staticmethod
    def _require_django() -> None:
        # Imported here, not at module import: the package must stay
        # dependency-free, and importing Django as a side effect of importing
        # `personyze` would blow up every non-Django caller.
        try:
            import django  # noqa: F401
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise ImportError(
                "DjangoSessionStore requires Django; install it or use another SessionStore"
            ) from exc

    def load(self, key: str) -> Optional[str]:
        value = self._session.get(self._name)
        return value if isinstance(value, str) and value else None

    def save(self, key: str, session_id: str) -> None:
        if self._session.get(self._name) == session_id:
            return
        self._session[self._name] = session_id
        # SessionBase sets this itself on __setitem__; belt and braces for the
        # dict-like sessions people substitute in tests.
        try:
            self._session.modified = True
        except AttributeError:  # pragma: no cover - plain dict in tests
            pass

    # For AsyncClient, which prefers these. In an async view, a database-backed
    # session's own load is a query Django refuses to run ("You cannot call this
    # from an async context"): the session was never read nor written, and every
    # page opened a new one - the visitor re-bucketed on each.

    async def aload(self, key: str) -> Optional[str]:
        aget = getattr(self._session, "aget", None)
        value = await aget(self._name) if aget is not None else await _off_loop(self._session.get, self._name)
        return value if isinstance(value, str) and value else None

    async def asave(self, key: str, session_id: str) -> None:
        if await self.aload(key) == session_id:
            return
        aset = getattr(self._session, "aset", None)
        if aset is not None:
            await aset(self._name, session_id)
        else:
            await _off_loop(self._session.__setitem__, self._name, session_id)


async def _off_loop(fn: Callable[..., Any], *args: Any) -> Any:
    """A synchronous call from async code, through asgiref (Django's) when present."""
    try:
        from asgiref.sync import sync_to_async
    except ImportError:  # pragma: no cover - no asgiref, no async Django either
        return fn(*args)
    return await sync_to_async(fn)(*args)


class FlaskSessionStore(SessionStore):
    """Store the session id inside Flask's signed-cookie session.

    Defaults to the request-bound ``flask.session`` proxy, so **one instance is
    safe to share across requests and threads** — the proxy resolves to the
    current request's session on each call. That is what lets the Flask extension
    build a single :class:`~personyze.Client` at startup instead of one per
    request.
    """

    def __init__(self, session: Optional[Any] = None, *, name: str = DEFAULT_KEY_NAME) -> None:
        self._explicit = session
        self._name = name
        if session is None:
            self._require_flask()

    @staticmethod
    def _require_flask() -> None:
        try:
            import flask  # noqa: F401
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise ImportError(
                "FlaskSessionStore requires Flask; install it or pass a session object"
            ) from exc

    @property
    def _session(self) -> Any:
        if self._explicit is not None:
            return self._explicit
        from flask import session  # lazy: see DjangoSessionStore._require_django

        return session

    def load(self, key: str) -> Optional[str]:
        value = self._session.get(self._name)
        return value if isinstance(value, str) and value else None

    def save(self, key: str, session_id: str) -> None:
        session = self._session
        if session.get(self._name) == session_id:
            return
        session[self._name] = session_id
