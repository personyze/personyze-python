"""Test doubles.

The whole point of injecting the transport is that the suite can prove the
fail-open and retry rules without a network, a mock HTTP server, or a sleep. A
fake clock does the same for the time budget.
"""

from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

from personyze.sessions import server_user_id
from personyze.transport import HttpRequest, HttpResponse
from personyze.visitor_ids import mint_visitor_id, parse_visitor_id, visitor_id_from_bytes

API_KEY = "TEST_KEY_0123456789ABCDEF"

Outcome = Union[HttpResponse, BaseException]


class FakeClock:
    """Monotonic clock we control, so budget rules are tested, not timed."""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def session_string(start_time: float, counter: int = 1) -> str:
    """A session id shaped like the server's, with a chosen start time.

    Space-separated; field 0 is the start time (the only field a client may
    read), field 1 the user id, field 2 the visit id, field 3 the **session
    counter** — the one conformance step 7 watches for silent re-bucketing.
    """
    start = int(start_time)
    return "{0} 1 2 {1} {0} 0 491 0".format(start, int(counter))


class FakeTransport:
    """Replays a scripted list of outcomes and records what was sent.

    Outcomes are :class:`HttpResponse` (any status) or an exception instance to
    raise. The last outcome repeats, so ``FakeTransport(ok())`` answers every
    attempt without the test having to count them.
    """

    def __init__(
        self,
        *outcomes: Outcome,
        clock: Optional[FakeClock] = None,
        elapsed: float = 0.0,
    ) -> None:
        self.outcomes: List[Outcome] = list(outcomes) or [HttpResponse(200, "{}")]
        self.requests: List[HttpRequest] = []
        self.clock = clock
        self.elapsed = elapsed

    @property
    def calls(self) -> int:
        return len(self.requests)

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        if self.clock is not None and self.elapsed:
            self.clock.advance(self.elapsed)
        outcome = self.outcomes[min(len(self.requests) - 1, len(self.outcomes) - 1)]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    # -- assertions helpers ------------------------------------------------

    def body(self, index: int = 0) -> Dict[str, Any]:
        raw = self.requests[index].body
        assert raw is not None, "expected a request body"
        return json.loads(raw.decode("utf-8"))

    def commands(self, index: int = 0) -> Sequence[Sequence[Any]]:
        return self.body(index)["commands"]


def ok(payload: Optional[Dict[str, Any]] = None) -> HttpResponse:
    return HttpResponse(200, json.dumps(payload if payload is not None else {}))


def status(code: int, text: str = "") -> HttpResponse:
    """A non-200 answer. Personyze error bodies are plain text, not JSON."""
    return HttpResponse(code, text)


_CANONICAL = re.compile(r"-?[1-9]\d{0,18}", re.ASCII)


def _fits32(visitor: str) -> bool:
    return -(1 << 31) <= int(visitor) < 1 << 31


class FakeTracker:
    """``/rest/tracker-v1`` as the server answers it, without a network.

    Protocol 2 (the default) decides the visitor as ``sdk_visitor.ts``
    (``sdkVisitorOf``) does: field 1 of a valid session first, then
    ``pz_visitor_id``, then the coercion of ``user_id``; no id at all is a
    visitor drawn here. A 64-bit visitor is kept where the account accepts them,
    a new one (``pz_visitor_new``) only where it mints them, else a 32-bit one;
    and where it mints, a new 32-bit one is given a 64-bit id. A replacement is
    DERIVED from the account and the id (``derivedUserId``, an HMAC), never
    drawn: the same id sent twice is replaced by the same visitor. A replaced
    visitor starts a session of its own - and a replaced visitor's request with
    no Navigate logs nothing and answers no session (``dropEvents`` in
    ``tracker_v1.ts``). The answer carries ``pz_visitor_id`` (text) and
    ``id_bits``, and ``handoff.uid`` as text. A session whose field 1 is not
    written as the server writes it is refused (400) unless ``new_session``.

    ``protocol=1`` is a server from before protocol 2: it ignores ``protocol``,
    ``pz_visitor_id`` and ``pz_visitor_new``, logs a request with neither a
    session nor a ``user_id`` under a visitor of its own, and answers neither
    ``pz_visitor_id`` nor ``id_bits``.

    Stricter than the server where a port must be: a protocol 2 request with
    ``pz_visitor_id`` that is not text, or any request without
    ``"protocol": 2``, is answered 400 - so every test that goes through it
    checks those too.

    ``minted`` lists every visitor it made (drawn or derived), ``logged`` the
    visitor each request that logged something was logged under. Callable with
    a request body (as :class:`RoutedTransport`'s ``decision``), or as a
    transport itself through :meth:`transport`.
    """

    def __init__(
        self,
        *,
        mints64: bool = False,
        accepts64: bool = True,
        protocol: int = 2,
        now: int = 1_800_000_000,
        actions: Optional[List[Dict[str, Any]]] = None,
        handoff: Optional[Dict[str, Any]] = None,
        mint: Optional[Callable[[int], str]] = None,
        server_id: int = 1,
    ) -> None:
        self.mints64 = mints64
        self.accepts64 = accepts64 or mints64
        self.protocol = protocol
        self.now = now
        self.actions = actions
        self.handoff = handoff
        self.mint = mint or (lambda bits: mint_visitor_id(bits))
        self.server_id = server_id
        self.minted: List[str] = []
        self.logged: List[str] = []
        self.requests: List[HttpRequest] = []

    def transport(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        answer = self(json.loads(request.body or b"{}"))
        return answer if isinstance(answer, HttpResponse) else HttpResponse(200, json.dumps(answer))

    def body(self, index: int = 0) -> Dict[str, Any]:
        return json.loads(self.requests[index].body or b"{}")

    def _mint(self, bits: int) -> str:
        visitor = self.mint(bits)
        self.minted.append(visitor)
        return visitor

    def derive(self, named: str, bits: int) -> str:
        """The server's derivedUserId, with a key of its own: the same id in, the same replacement out."""
        for i in itertools.count():
            message = "{0}:{1}:{2}:{3}".format(self.server_id, named, bits, i).encode()
            mac = hmac.new(b"fake-tracker*sdk-visitor*", message, hashlib.sha256).digest()
            if bits == 64:
                derived = visitor_id_from_bytes(mac[:8])
                if derived is not None:
                    break
            else:
                number = int.from_bytes(mac[:4], "big", signed=True)
                if number != 0 and not 0 <= number < 500_000_000:
                    derived = str(number)
                    break
        self.minted.append(derived)
        return derived

    def __call__(self, body: Dict[str, Any]) -> Union[Dict[str, Any], HttpResponse]:
        v2 = self.protocol == 2
        if v2 and body.get("protocol") != 2:
            return status(400, "fake tracker: every request must say protocol 2")
        raw_visitor = body.get("pz_visitor_id") if v2 else None
        raw_user = body.get("user_id")
        has_visitor = raw_visitor not in (None, "")
        has_user = raw_user is not None and str(raw_user).strip() != ""
        if has_visitor and has_user:
            return status(400, "Send user_id (your own id for the visitor) or pz_visitor_id (Personyze's), not both")
        visitor_id = None
        if has_visitor:
            visitor_id = parse_visitor_id(raw_visitor) if isinstance(raw_visitor, str) else None
            if visitor_id is None:
                return status(400, "Invalid pz_visitor_id: a visitor id is a whole number in 64 bits, as text")
        new_session = bool(body.get("new_session"))
        commands = body.get("commands") or []
        parts = body["session_id"].split(" ") if body.get("session_id") else None
        field1_ok = (lambda f: parse_visitor_id(f) == f and bool(_CANONICAL.fullmatch(f))) if v2 else (lambda f: bool(re.fullmatch(r"-?\d+", f)))
        valid = bool(parts) and len(parts) >= 7 and parts[0].isdigit() and int(parts[0]) > 0 and field1_ok(parts[1]) and parts[3].isdigit()  # type: ignore[index]
        if parts and not valid and not new_session:
            return status(400, "Invalid session_id")
        session_visitor = parts[1] if valid else None  # type: ignore[index]
        visitor_new = v2 and body.get("pz_visitor_new") in (True, 1, "1", "true") and session_visitor is None
        coerced = server_user_id(raw_user) if has_user else None
        named = session_visitor or visitor_id or (str(coerced) if coerced is not None else None)
        replaced = True
        if named is None:
            visitor = self._mint(64 if self.mints64 and v2 else 32)
        elif not v2:
            visitor, replaced = named, False
        elif not _fits32(named):
            if self.accepts64 and (self.mints64 or not visitor_new):
                visitor, replaced = named, False
            else:
                visitor = self.derive(named, 32)
        elif visitor_new and self.mints64 and visitor_id:
            visitor = self.derive(named, 64)
        else:
            visitor, replaced = named, False
        navigates = any(isinstance(c, list) and c and str(c[0]).lower() == "navigate" for c in commands)
        if replaced and not navigates and v2:
            session_id = None  # its events were the other visitor's: nothing logged, no session
        else:
            if valid and not replaced:
                start = self.now if new_session else int(parts[0])  # type: ignore[index]
                counter = int(parts[3]) + (1 if new_session else 0)  # type: ignore[index]
            else:
                start, counter = self.now, 1
            session_id = "{0} {1} 7 {2} {0} 0 491 0".format(start, visitor, counter)
            self.logged.append(visitor)
        answer: Dict[str, Any] = {
            "session_id": session_id,
            "cache_version": 3,
            "conditions": [{"id": 271}],
            "actions": self.actions if self.actions is not None else [{"id": 240, "data": {"html": "Hi"}}],
            "dismiss_conditions": [],
            "dismiss_actions": [],
        }
        if v2:
            answer["pz_visitor_id"] = visitor
            answer["id_bits"] = 64 if self.mints64 else 32
        if body.get("handoff") and self.handoff is not None:
            answer["handoff"] = dict(self.handoff, uid=visitor if v2 or not _fits32(visitor) else int(visitor))
        return answer


class RoutedTransport:
    """Answers by URL, the way the endpoints do: a decision, action content,
    placeholders, the tag snippet. Thread-safe - an integration decides the page
    on a pool thread. ``decision`` may be a callable of the request body, for
    answers that depend on the session sent."""

    def __init__(
        self,
        *,
        decision: Any = None,
        actions: Optional[List[Dict[str, Any]]] = None,
        placeholders: Optional[List[Dict[str, Any]]] = None,
        snippet: str = "",
        fail: Optional[BaseException] = None,
    ) -> None:
        import threading

        self.decision = decision if decision is not None else {"session_id": None, "actions": []}
        self.actions = actions or []
        self.placeholders = placeholders or []
        self.snippet = snippet
        self.fail = fail
        self.requests: List[HttpRequest] = []
        self.lock = threading.Lock()

    def __call__(self, request: HttpRequest) -> HttpResponse:
        with self.lock:
            self.requests.append(request)
        if self.fail is not None and "/tracker-v1" in request.url:
            raise self.fail
        if "/rest/tracker-v1" in request.url:
            body = json.loads(request.body or b"{}")
            answer = self.decision(body) if callable(self.decision) else self.decision
            if isinstance(answer, HttpResponse):
                return answer
            return HttpResponse(200, json.dumps(answer))
        if "/rest/actions/" in request.url:
            return HttpResponse(200, json.dumps(self.actions))
        if "/rest/placeholders/" in request.url:
            return HttpResponse(200, json.dumps(self.placeholders))
        if "/rest/tracker_code" in request.url:
            return HttpResponse(200, self.snippet)
        return HttpResponse(404, "no such endpoint")

    def bodies(self, path: str = "/rest/tracker-v1") -> List[Dict[str, Any]]:
        with self.lock:
            return [json.loads(r.body or b"{}") for r in self.requests if path in r.url]

    def wait_for(self, count: int, path: str = "/rest/tracker-v1", seconds: float = 2.0) -> List[Dict[str, Any]]:
        """The bodies sent to ``path``, once there are ``count`` of them (reports go out after the page)."""
        import time

        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            bodies = self.bodies(path)
            if len(bodies) >= count:
                return bodies
            time.sleep(0.01)
        return self.bodies(path)


class AsyncRouted:
    """RoutedTransport, awaited."""

    def __init__(self, routed: RoutedTransport) -> None:
        self.routed = routed

    async def __call__(self, request: HttpRequest) -> HttpResponse:
        return self.routed(request)


class RecordingErrors:
    """Collects what ``on_error`` was told."""

    def __init__(self) -> None:
        self.errors: List[BaseException] = []

    def __call__(self, exc: BaseException) -> None:
        self.errors.append(exc)

    @property
    def operations(self) -> List[Optional[str]]:
        return [getattr(e, "operation", None) for e in self.errors]


class ExplodingStore:
    """A session store having a bad day (Redis down, disk full)."""

    def __init__(self) -> None:
        self.saves = 0

    def load(self, key: str) -> Optional[str]:
        raise RuntimeError("store unavailable")

    def save(self, key: str, session_id: str) -> None:
        self.saves += 1
        raise RuntimeError("store unavailable")
