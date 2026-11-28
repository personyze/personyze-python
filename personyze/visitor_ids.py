"""Personyze's own visitor id, at any width - protocol 2 (SPEC sections 1 and 3).

A visitor id is a signed 64-bit integer on an account that mints them (the tag
mints them there too), and a 32-bit one elsewhere. Version 1 of the endpoint had
one field for two ids: ``user_id`` was the customer's own id *and* the anonymous
one an SDK minted, both coerced to 32 bits - so a 64-bit visitor could not pass
through it: its text became a CRC32, somebody else. And this package read every
visitor id as ten digits at most, so the tag's 64-bit visitor, handed over in its
cookie, was not read at all: the SDK minted a visitor of its own beside it and
handed THAT to the tag - one person split in two.

Protocol 2 names the two apart. ``user_id`` is still your own id for a visitor,
coerced exactly as before (:func:`~personyze.sessions.server_user_id`); a visitor
you have no id for - a guest - is an :class:`AnonymousId`, sent as
``pz_visitor_id``.

Ids are text. Python's ``int`` is exact at any size, so an id is compared as an
``int`` and goes on the wire and into a cookie as its canonical decimal - never
through a ``float``, which is exact only to 2^53: what a JSON number becomes in
JavaScript and in most JSON libraries, and why the server takes ``pz_visitor_id``
only as text.
"""

from __future__ import annotations

import numbers
import re
import secrets
import threading
from typing import Any, Callable, Optional, Tuple

from .errors import ConfigurationError

__all__ = [
    "PROTOCOL",
    "AnonymousId",
    "parse_visitor_id",
    "visitor_id_from_bytes",
    "mint_visitor_id",
]

#: The protocol of ``/rest/tracker-v1`` this package speaks: sent as ``"protocol": 2``
#: on every request. Without it the server answers as version 1, byte for byte.
PROTOCOL = 2

_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1
_INT32_MIN = -(1 << 31)

# Ids below this are reserved (WConf::$user_id_reserved_range): the server's own
# range. Nothing an SDK or the tag mints at 32 bits is below it.
_RESERVED = 500_000_000

# A decimal of up to 19 digits and a sign, with the spaces, '+' and leading zeros
# the server's userIdFrom() tolerates in an input. ASCII only: Python's \d also
# matches other scripts' digits, and int() reads them, but nothing else does.
_LENIENT = re.compile(r"[ \t\n\r\f\v]*([+-]?)0*(\d{1,19})[ \t\n\r\f\v]*", re.ASCII)


def parse_visitor_id(value: Any) -> Optional[str]:
    """The canonical decimal of the visitor id ``value`` names, or ``None``.

    Canonical is how the server writes one: ``-?[1-9]\\d{0,18}`` within signed 64
    bits, no ``+``, no leading zeros. Takes an integer, or text with spaces
    around it, a ``+`` and leading zeros. No id: 0 ("no visitor"), -2^63 (nothing
    mints it), anything past 64 bits, a fraction, an exponent, a float - a float
    past 2^53 has been rounded to somebody else's id already - and a bool.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, numbers.Integral):
        number = int(value)
    elif isinstance(value, str):
        match = _LENIENT.fullmatch(value)
        if match is None:
            return None
        number = int(match.group(1) + match.group(2))
    else:
        return None
    if number == 0 or not _INT64_MIN < number <= _INT64_MAX:
        return None
    return str(number)


def visitor_id_from_bytes(data: bytes) -> Optional[str]:
    """A minted 64-bit id from 8 random bytes (big-endian two's complement), or ``None``.

    ``None`` when they fall where nothing mints - [-2^31, 2^62), the server's
    range and the old 32-bit band, or -2^63 - and the caller draws again. A port
    of the server's ``userIdFromBytes`` (app-service ``mod_user_id``), checked
    against its ``fromBytes`` vectors.
    """
    if len(data) != 8:
        raise ValueError("8 bytes expected, not {0}".format(len(data)))
    number = int.from_bytes(data, "big", signed=True)
    if _INT64_MIN < number < _INT32_MIN or number >= 1 << 62:
        return str(number)
    return None


def mint_visitor_id(bits: int = 32, random_bytes: Optional[Callable[[int], bytes]] = None) -> str:
    """A new visitor id, as its canonical decimal (SPEC section 3).

    * 32 bits - a random integer in 500,000,000..2^31-1, as every port minted
      before: below that is the server's;
    * 64 bits - 8 random bytes read as a signed 64-bit integer, drawn again until
      it lies in [-2^63+1, -2^31) or [2^62, 2^63-1], the ranges nothing else uses.

    Not derived from anything about the visitor: a fingerprint would be both a
    privacy problem and unstable. ``random_bytes(n)`` defaults to
    :func:`secrets.token_bytes`, the platform's CSPRNG; pass another only to test.
    """
    draw = random_bytes or secrets.token_bytes
    if bits == 64:
        while True:
            minted = visitor_id_from_bytes(draw(8))
            if minted is not None:
                return minted
    if bits != 32:
        raise ValueError("a visitor id is minted at 32 or 64 bits, not {0!r}".format(bits))
    while True:
        # 31 random bits, drawn again below the reserved range: uniform over
        # what is left, and three draws in four land.
        number = int.from_bytes(draw(4), "big") & 0x7FFFFFFF
        if number >= _RESERVED:
            return str(number)


class AnonymousId:
    """A visitor you have no id of your own for - a guest - by Personyze's visitor id.

    Pass it wherever a call takes ``user_id``: it goes on the wire as
    ``pz_visitor_id``, at any width, where your own ids go as ``user_id`` and are
    hashed to 32 bits. ``client.anonymous_id()`` mints a new one at the width the
    account uses; ``AnonymousId(text)`` is one you kept::

        guest = AnonymousId(cookie) if cookie else client.anonymous_id()
        decisions = client.decide(guest, "urn:personyze:doc:home")
        response.set_cookie("guest", guest.id)      # after the calls: it may have changed

    **The server may answer with another id,** and then that one is the visitor:
    a new id is minted again at the width the account uses, and an id the account
    does not take is replaced. The client adopts it in place - ``id`` changes, and
    the session that came with it is saved under the new id in the same step - so
    the next call with this object sends both. Keep ``id`` after the calls of a
    request, not before: kept apart, the next request would send the old id beside
    the new session, the server would throw the session away and refuse the id
    again, and every request would be a new visitor.

    ``new`` is True while this package minted the id and no answer has named it
    yet (``pz_visitor_new``): it says what is known, never a guess - a returning
    visitor whose session was lost is not new. Keep it beside ``id`` while it is
    True (``AnonymousId(kept, new=True)``): an id that went out new and was never
    answered - a timeout, a 5xx - may already have been given another by the
    server, which gives it the same one again only while it is sent new.

    Calls made at the same time for one new visitor are held until the first is
    answered (SPEC section 1): its answer may name another id, and carries the
    session the others should continue. One that waits longer than its client's
    timeout goes on anyway - the server derives the same replacement for the
    same id, so it is still one visitor.

    Compares equal to an ``AnonymousId`` of the same id, to its id's canonical
    text, and - as a guest's ``int`` id did in 1.0 - to that ``int`` while it
    fits in 32 bits (past them an ``int`` is your own id, which the server
    hashes to another visitor); ``int()`` gives the id. Pickled and copied with
    its ``new`` flag. Not hashable (an answer can change it: key by ``id``), and
    not JSON (send ``id``).
    """

    __slots__ = ("_state", "_lock", "_pending")

    def __init__(self, visitor_id: Any, *, new: bool = False) -> None:
        canonical = parse_visitor_id(visitor_id)
        if canonical is None:
            raise ConfigurationError(
                "not a visitor id: {0!r} (a whole number within 64 bits, not 0)".format(visitor_id)
            )
        # One tuple, replaced whole: a thread reading it while an answer is
        # adopted on another sees the old id and flag or the new ones, never
        # the new id still marked new.
        self._state: Tuple[str, bool] = (canonical, bool(new))
        # Held by the sync client's call for a new id until it is answered;
        # the async client keeps a future there instead.
        self._lock = threading.RLock()
        self._pending: Any = None

    @classmethod
    def mint(cls, bits: int = 32, random_bytes: Optional[Callable[[int], bytes]] = None) -> "AnonymousId":
        """A new visitor, minted at ``bits`` (32 or 64) - see :func:`mint_visitor_id`.

        Prefer ``client.anonymous_id()``, which mints at the width the account's
        last answer said.
        """
        return cls(mint_visitor_id(bits, random_bytes), new=True)

    @property
    def id(self) -> str:
        """The visitor id, as its canonical decimal - what to keep for this visitor."""
        return self._state[0]

    @property
    def new(self) -> bool:
        """True while minted here and not yet named by an answer."""
        return self._state[1]

    def _named(self, visitor_id: str) -> None:
        """An answer named the visitor: that id from now on, and no longer new."""
        self._state = (visitor_id, False)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, AnonymousId):
            return self.id == other.id
        if isinstance(other, str):
            return other == self.id
        if isinstance(other, numbers.Integral) and not isinstance(other, bool):
            return _INT32_MIN <= other < -_INT32_MIN and str(int(other)) == self.id
        return NotImplemented

    def __reduce__(self) -> Any:
        # The lock and a pending future are this process's, of this object's
        # calls: a copy - pickled into a cache or a task queue, or deep-copied
        # by Django's setUpTestData - is the id and its flag, with holds of its own.
        visitor_id, new = self._state
        return (_restore, (visitor_id, new))

    __hash__ = None  # type: ignore[assignment]

    def __int__(self) -> int:
        return int(self.id)

    def __str__(self) -> str:
        return self.id

    def __repr__(self) -> str:
        visitor_id, new = self._state
        return "AnonymousId({0!r}{1})".format(visitor_id, ", new=True" if new else "")


def _restore(visitor_id: str, new: bool) -> AnonymousId:
    """An :class:`AnonymousId` back from a pickle or a copy."""
    return AnonymousId(visitor_id, new=new)
