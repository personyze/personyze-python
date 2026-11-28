"""Exception hierarchy.

The split is not cosmetic: it encodes *who* has to fix the problem, which is what
decides whether a call fails open or fails loud (SPEC section 5).

* ``TransportError`` — the network or the far end had a bad moment. Nobody's code
  is wrong; the page still has to render, so the decision call swallows this one.
* ``ThrottledError`` — a ``TransportError`` for 429: the account's tracking is
  paused (its plan's page-view allowance is used up) or requests are being rate
  limited. An account state, not a bug in the integration, so it fails open like
  any outage - but it is never retried, because a second ask a moment later gets
  the same answer.
* ``AuthError`` / ``BadRequestError`` — the integration is misconfigured or is
  sending nonsense. Retrying cannot fix it and hiding it means a broken
  integration silently serves default content forever, so these are raised.
* ``ConfigurationError`` — caught at construction, before anything reaches the
  network. It subclasses ``ValueError`` as well so ``except ValueError`` around
  config parsing still works.
* ``EventsNotLoggedError`` — answered 200, but the events were not logged: the
  server gave a new guest another id, and its events need a page view first.
  Reported, never raised.
"""

from __future__ import annotations

from typing import Any, Optional

__all__ = [
    "PersonyzeError",
    "ConfigurationError",
    "TransportError",
    "ThrottledError",
    "AuthError",
    "BadRequestError",
    "EventsNotLoggedError",
]


class PersonyzeError(Exception):
    """Base for everything this package raises.

    ``operation`` names the SDK call that failed ("decide", "report_executed",
    ...). It exists so a single ``on_error`` callback can tell a swallowed
    decision failure apart from a dropped conversion report without the caller
    having to wrap every call site. ``user_id`` is the visitor the call was for,
    when there was one - what the Node SDK hands its ``onError`` as context.

    Exception text never contains the API key: messages are built from the
    status code and the server's plain-text body, and :func:`redact` scrubs the
    key from that body in case the server ever echoes it back.
    """

    #: The visitor the failed call was for; ``None`` for a call about no visitor.
    user_id: Any = None

    def __init__(self, message: str, *, operation: Optional[str] = None) -> None:
        super().__init__(message)
        self.operation = operation


class ConfigurationError(PersonyzeError, ValueError):
    """Raised at construction time for a client that must not be used at all."""


class EventsNotLoggedError(PersonyzeError):
    """A request with no ``Navigate`` whose visitor the server replaced logged nothing (SPEC section 1).

    A new guest's id is replaced when the account mints another width - the
    answer names the new one (``pz_visitor_id``), which the client adopts, and
    no session. The events were the old id's, and the new visitor has no page
    view for them, so the server drops them - and still answers 200. Sent
    first, a report or a purchase is lost this way: send events for a new
    guest after its first :meth:`~personyze.Client.decide`. Never raised; the
    call returns a failed ``Decisions`` carrying it, and ``on_error`` hears it.
    """

    def __init__(self, message: str, *, commands: Any = None, pz_visitor_id: Optional[str] = None, operation: Optional[str] = None) -> None:
        super().__init__(message, operation=operation)
        #: The commands that were not logged.
        self.commands = commands
        #: The visitor the answer named - the guest from now on.
        self.pz_visitor_id = pz_visitor_id


class TransportError(PersonyzeError):
    """Timeout, connection failure, 5xx, or an unparseable 200 body.

    ``status`` is the HTTP status when there was one, ``None`` for a failure that
    never got a response. A 200 whose body is not JSON lands here too: from the
    caller's point of view "the far end answered nonsense" and "the far end did
    not answer" want the same fallback rendering.
    """

    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        operation: Optional[str] = None,
    ) -> None:
        super().__init__(message, operation=operation)
        self.status = status


class ThrottledError(TransportError):
    """429 — tracking is paused on the account, or it is being rate limited.

    The tracker answers this when the account's page-view allowance is used up
    or the account awaits an upgrade. It used to answer 400 for that, which every
    SDK raised as a bad request from the decision call - so a free plan reaching
    its allowance took down every page that asked for a decision. It is a state
    of the account, not of the integration: fail open, tell ``on_error``, and do
    not retry, since the answer a moment later is the same.
    """

    def __init__(self, message: str, *, operation: Optional[str] = None) -> None:
        super().__init__(message, status=429, operation=operation)


class AuthError(PersonyzeError):
    """401 — the API key is missing, wrong, or revoked. Never retried."""

    status = 401


class BadRequestError(PersonyzeError):
    """400 (and any other 4xx but 401 and 429) — the request itself is wrong. Never retried."""

    def __init__(
        self,
        message: str,
        *,
        status: int = 400,
        operation: Optional[str] = None,
    ) -> None:
        super().__init__(message, operation=operation)
        self.status = status


def redact(text: str, secret: Optional[str]) -> str:
    """Replace ``secret`` with a marker anywhere it appears in ``text``.

    Defence in depth for SPEC section 2: we never put the key into a message
    ourselves, but a server's plain-text 400 body is outside our control and
    error text has a habit of ending up in logs and bug trackers.
    """
    if not secret or not text:
        return text
    return text.replace(secret, "***")
