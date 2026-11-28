"""The per-request work every integration shares, through the WSGI and ASGI
middlewares - no framework needed, so these run everywhere.

The rules mirror the Node SDK's Express middleware; the test app
(for-developer/pythonsdk-test) checks the same against the live endpoint.
"""

from __future__ import annotations

import asyncio
import threading
import time
import unittest
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

from personyze import AnonymousId, AsyncClient, Client, TransportError
from personyze.contrib.asgi import PersonyzeASGI
from personyze.contrib.wsgi import PersonyzeWSGI
from personyze.web import COOKIE_NEW, COOKIE_SESSION, COOKIE_USER, anonymous_id, context_from_headers

from .support import API_KEY, AsyncRouted, FakeTracker, RecordingErrors, RoutedTransport, status

NOW = 1_800_000_000.0
PAGE = '<!doctype html><html><head><title>Shop</title></head><body><div id="hero">default</div><p>rest</p></body></html>'
ACTION = {
    "id": 240,
    "content_type": "text/html",
    "content_param": "html",
    "content_begin": "<b>",
    "content_end": "</b>",
    "placeholders": [635],
    "placeholder_order": None,
}
PLACEHOLDER = {"id": 635, "name": "Hero", "html_id": "hero", "units_count_max": 1, "html_change": "", "style_override_empty": "", "style_override_occupied": ""}
SNIPPET = "<script>/*tag*/</script>"
# `uid` is text in protocol 2; the fake tracker puts the visitor's id there.
HANDOFF = {"js": "_S_T.log_visit(1)", "sr": 1, "uid": "600000001", "st": 1, "ls": 1, "si": 1800000000, "now": 1800000001, "bh": "491", "hs": 0}


def session_for(user: Any) -> str:
    return "1800000000 {0} 7 1 1800000000 0 491 0".format(user)


def deciding(actions: Optional[List[Dict[str, Any]]] = None, handoff: bool = False, **kwargs: Any) -> FakeTracker:
    """A decision for whichever visitor asked, with that visitor's session (``session_for``),
    answered as the protocol 2 server answers: ``pz_visitor_id``, ``id_bits``."""
    return FakeTracker(actions=actions, handoff=HANDOFF if handoff else None, now=int(NOW), **kwargs)


def routed(**kwargs: Any) -> RoutedTransport:
    kwargs.setdefault("decision", deciding())
    kwargs.setdefault("actions", [ACTION])
    kwargs.setdefault("placeholders", [PLACEHOLDER])
    kwargs.setdefault("snippet", SNIPPET)
    return RoutedTransport(**kwargs)


def client(transport: Any, errors: Optional[RecordingErrors] = None, **kwargs: Any) -> Client:
    return Client(API_KEY, transport=transport, on_error=errors or (lambda e: None), wall_clock=lambda: NOW, **kwargs)


def html_app(body: str = PAGE, status: str = "200 OK", content_type: str = "text/html; charset=utf-8", visit: Any = None):
    def app(environ: Dict[str, Any], start_response: Any):
        if visit is not None:
            visit(environ["personyze"])
        start_response(status, [("Content-Type", content_type), ("Content-Length", str(len(body.encode())))])
        return [body.encode()]

    return app


def get(app: Any, path: str = "/", cookies: str = "", accept: str = "text/html", **headers: str) -> Tuple[str, Dict[str, List[str]], str]:
    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": path.split("?")[0],
        "QUERY_STRING": path.partition("?")[2],
        "SERVER_NAME": "shop.example",
        "SERVER_PORT": "443",
        "HTTP_HOST": "shop.example",
        "wsgi.url_scheme": "https",
        "wsgi.input": BytesIO(b""),
        "REMOTE_ADDR": "::ffff:203.0.113.5",
        "HTTP_ACCEPT": accept,
        "HTTP_USER_AGENT": "Mozilla/5.0 (iPhone; Mobile)",
        "HTTP_ACCEPT_LANGUAGE": "de-DE,de;q=0.9",
    }
    if cookies:
        environ["HTTP_COOKIE"] = cookies
    for name, value in headers.items():
        environ["HTTP_" + name.upper()] = value
    started: Dict[str, Any] = {}

    def start_response(status: str, headers: List[Tuple[str, str]], exc_info: Any = None):
        started["status"] = status
        started["headers"] = headers
        return lambda data: None

    body = b"".join(app(environ, start_response))
    out: Dict[str, List[str]] = {}
    for name, value in started["headers"]:
        out.setdefault(name.lower(), []).append(value)
    return started["status"], out, body.decode()


def cookies_of(headers: Dict[str, List[str]]) -> Dict[str, str]:
    out = {}
    for line in headers.get("set-cookie", []):
        name, _, rest = line.partition("=")
        out[name] = unquote(rest.split(";")[0])
    return out


class TestVisitor(unittest.TestCase):
    def test_a_first_visit_gets_an_anonymous_id_and_a_session_cookie(self):
        transport = routed()

        def visit(v):
            # Personyze's own visitor id, minted at 32 bits - the client has
            # heard no id_bits yet - and new until an answer names it.
            self.assertIsInstance(v.user_id, AnonymousId)
            self.assertTrue(v.user_id.new)
            self.assertTrue(500_000_000 <= int(v.user_id.id) <= 2147483647)
            v.decide("urn:doc")
            self.assertFalse(v.user_id.new)

        _, headers, _ = get(PersonyzeWSGI(html_app(visit=visit), client=client(transport)))
        cookies = cookies_of(headers)
        uid = cookies[COOKIE_USER]
        decision = transport.bodies()[0]
        self.assertEqual((decision["pz_visitor_id"], decision["pz_visitor_new"]), (uid, True))
        self.assertNotIn("user_id", decision)
        self.assertEqual(cookies[COOKIE_SESSION], session_for(uid))
        line = [c for c in headers["set-cookie"] if c.startswith(COOKIE_SESSION)][0]
        self.assertNotIn(" ", line.split(";")[0], "the session id is percent-encoded, as the Node SDK writes it")
        self.assertIn("HttpOnly", line)
        self.assertIn("Secure", line)

    def test_neither_visitor_cookie_is_httponly(self):
        # SPEC 1: a script on the page may have to rewrite _pz_uid and _pz_new,
        # and a site moving between ports on one domain must never be left with
        # one it cannot write. Path, domain, max-age, SameSite and Secure stay.
        _, headers, _ = get(PersonyzeWSGI(html_app(visit=lambda v: v.user_id), client=client(routed()), cookie={"domain": "shop.example"}), accept="application/json")
        lines = {line.split("=", 1)[0]: line for line in headers["set-cookie"]}
        self.assertEqual(set(lines), {COOKIE_USER, COOKIE_NEW})
        for name, line in lines.items():
            self.assertNotIn("HttpOnly", line, name)
            for attribute in ("Path=/", "Domain=shop.example", "Max-Age=31536000", "SameSite=Lax", "Secure"):
                self.assertIn(attribute, line, name)

    def test_the_request_says_language_and_device(self):
        transport = routed()
        get(PersonyzeWSGI(html_app(visit=lambda v: v.decide("urn:doc")), client=client(transport)))
        body = transport.bodies()[0]
        self.assertEqual((body["languages"], body["device_type"]), ("de-DE", "phone"))

    def test_decide_and_report_in_one_request_share_the_session(self):
        # The cookie-store bug: on a first visit the report went out with no
        # session, and the tracker counted it as a new visitor's new session.
        transport = routed()

        def visit(v):
            d = v.decide("urn:doc")
            v.report_executed(d.action_ids[0])

        get(PersonyzeWSGI(html_app(visit=visit), client=client(transport)))
        decision, report = transport.bodies()
        self.assertTrue(decision["new_session"])
        self.assertEqual(report["session_id"], session_for(decision["pz_visitor_id"]))
        self.assertEqual(report["pz_visitor_id"], decision["pz_visitor_id"])
        self.assertNotIn("new_session", report)
        self.assertNotIn("pz_visitor_new", report, "an answer named the id")

    def test_identify_wins_and_another_visitors_session_is_not_sent(self):
        transport = routed()
        app = PersonyzeWSGI(html_app(visit=lambda v: v.decide("urn:doc")), client=client(transport), identify=lambda environ: 42)
        _, headers, _ = get(app, cookies="{0}=600000123; {1}={2}".format(COOKIE_USER, COOKIE_SESSION, session_for(600000123).replace(" ", "%20")))
        body = transport.bodies()[0]
        self.assertEqual(body["user_id"], 42)
        self.assertNotIn("pz_visitor_id", body, "a logged-in visitor is never sent as Personyze's id")
        self.assertNotIn("pz_visitor_new", body)
        self.assertNotIn("session_id", body)
        self.assertEqual(cookies_of(headers)[COOKIE_SESSION], session_for(42))
        self.assertNotIn(COOKIE_USER, cookies_of(headers), "the guest's cookie is left alone")

    def test_helpers_on_the_visitor(self):
        transport = routed()

        def visit(v):
            v.report_closed(240)
            v.report_purchase("SKU-1", action_id=240, quantity=2)
            v.set_profile({"plan": "pro"})
            v.track([["Product Viewed", "SKU-1"]])

        get(PersonyzeWSGI(html_app(visit=visit), client=client(transport)), accept="application/json")
        self.assertEqual(
            [b["commands"] for b in transport.bodies()],
            [
                [["action status", 240, "close"]],
                [["Product Purchased", "SKU-1", "action_id", 240, "quantity", 2]],
                [["User Profile", "plan", "pro"]],
                [["Product Viewed", "SKU-1"]],
            ],
        )


class TestInject(unittest.TestCase):
    def test_the_content_goes_into_the_placeholder_and_is_reported_executed(self):
        transport = routed()
        reports = []
        app = PersonyzeWSGI(html_app(), client=client(transport), inject=True, on_inject=lambda report, environ: reports.append(report))
        status, headers, body = get(app, "/shop?x=1")
        self.assertIn('<div id="hero"><b>Hi</b></div>', body)
        self.assertEqual(headers["content-length"], [str(len(body.encode()))])
        self.assertEqual(reports, [{"injected": [{"action_id": 240, "placeholder_id": 635}], "skipped": []}])
        decision = transport.bodies()[0]
        self.assertEqual(decision["commands"], [["Navigate", "https://shop.example/shop?x=1"]], "named by its full URL")
        executed = transport.wait_for(2)[1]
        self.assertEqual(executed["commands"], [["action status", 240, "executed"]])
        self.assertEqual(executed["session_id"], session_for(decision["pz_visitor_id"]))

    def test_the_view_reads_the_same_decision(self):
        seen = []
        app = PersonyzeWSGI(html_app(visit=lambda v: seen.append(v.page.action_ids)), client=client(routed()), inject=True)
        get(app)
        self.assertEqual(seen, [(240,)])

    def test_what_is_not_html_passes_through(self):
        transport = routed()
        app = PersonyzeWSGI(html_app(body='{"a": 1}', content_type="application/json"), client=client(transport), inject=True)
        _, _, body = get(app, accept="application/json")
        self.assertEqual(body, '{"a": 1}')
        self.assertEqual(transport.bodies(), [], "no document, no decision")

    def test_a_404_waits_for_the_decisions_session_cookie(self):
        transport = routed()
        app = PersonyzeWSGI(html_app(body="<p>gone</p>", status="404 Not Found"), client=client(transport), inject=True)
        _, headers, body = get(app)
        self.assertEqual(body, "<p>gone</p>")
        self.assertIn(COOKIE_SESSION, cookies_of(headers))

    def test_a_failed_decision_sends_the_page_as_it_was(self):
        errors = RecordingErrors()
        transport = routed(fail=TransportError("connection failed: refused"))
        _, _, body = get(PersonyzeWSGI(html_app(), client=client(transport, errors)), "/")
        self.assertEqual(body, PAGE)
        app = PersonyzeWSGI(html_app(), client=client(transport, errors), inject=True)
        _, _, body = get(app)
        self.assertEqual(body, PAGE)
        self.assertEqual(errors.operations, ["decide"])

    def test_a_skipped_action_is_reported_with_its_reason(self):
        reports = []
        transport = routed(placeholders=[dict(PLACEHOLDER, html_id="#nowhere")])
        app = PersonyzeWSGI(html_app(), client=client(transport), inject=True, on_inject=lambda r, e: reports.append(r))
        _, _, body = get(app)
        self.assertEqual(body, PAGE)
        self.assertEqual(reports[0]["injected"], [])
        self.assertIn("nothing on the page matches", reports[0]["skipped"][0]["reason"])


class TestTracker(unittest.TestCase):
    def test_the_tag_goes_in_and_takes_the_visit_over(self):
        transport = routed(decision=deciding(handoff=True))
        app = PersonyzeWSGI(html_app(), client=client(transport), tracker=True)
        _, _, body = get(app, "/p", REFERER="https://search.example/")
        head = body.split("<head>", 1)[1]
        self.assertTrue(head.startswith("<script>window._S_T_SSR="), head[:80])
        self.assertIn(SNIPPET, head)
        self.assertIn('data-pz-action="240"', body)
        decision = transport.bodies()[0]
        self.assertEqual(
            decision["handoff"],
            {"url": "https://shop.example/p", "referrer": "https://search.example/", "user_agent": "Mozilla/5.0 (iPhone; Mobile)", "accept_language": "de-DE,de;q=0.9", "ip": "203.0.113.5"},
        )
        # The tag reports executed as it adopts the units; the SDK does not.
        self.assertEqual(len(transport.wait_for(2, seconds=0.3)), 1)

    def test_the_visitor_is_the_tags(self):
        transport = routed(decision=deciding(handoff=True))
        app = PersonyzeWSGI(html_app(), client=client(transport), tracker=True)
        get(app, cookies="stat_track_u_id=uid%3D612345678%26st%3D3")
        body = transport.bodies()[0]
        # Personyze's id, as text, and not new: the tag minted it, not this process.
        self.assertEqual(body["pz_visitor_id"], "612345678")
        self.assertNotIn("user_id", body)
        self.assertNotIn("pz_visitor_new", body)


def cookie_header(cookies: Dict[str, str]) -> str:
    return "; ".join("{0}={1}".format(name, value.replace(" ", "%20")) for name, value in cookies.items())


class TestProtocol2(unittest.TestCase):
    """64-bit visitor ids through the integrations (SPEC sections 1, 3 and 10.1)."""

    def test_the_answers_id_is_adopted_and_written_with_its_session(self):
        # The account mints 64-bit ids; the process has heard nothing, so its
        # first guest is minted at 32 bits with pz_visitor_new, and the server
        # mints it again at 64. Both cookies go out in the one response.
        tracker = deciding(mints64=True)
        transport = routed(decision=tracker)
        app = PersonyzeWSGI(html_app(visit=lambda v: v.decide("urn:doc")), client=client(transport))
        _, headers, _ = get(app)
        first = transport.bodies()[0]
        self.assertTrue(first["pz_visitor_new"])
        self.assertTrue(500_000_000 <= int(first["pz_visitor_id"]) <= 2147483647)
        cookies = cookies_of(headers)
        adopted = tracker.minted[0]
        self.assertGreater(abs(int(adopted)), 2147483647)
        self.assertEqual(cookies, {COOKIE_USER: adopted, COOKIE_SESSION: session_for(adopted)})
        # The next page sends the adopted id beside the session it came with.
        get(app, cookies=cookie_header(cookies))
        second = transport.bodies()[1]
        self.assertEqual((second["pz_visitor_id"], second["session_id"]), (adopted, session_for(adopted)))
        self.assertNotIn("pz_visitor_new", second)
        self.assertNotIn("new_session", second)
        # And the next new guest is minted at the width the account said - 64
        # bits, still new - which the server keeps as it is.
        _, headers, _ = get(app)
        third = transport.bodies()[2]
        self.assertTrue(third["pz_visitor_new"])
        self.assertGreater(abs(int(third["pz_visitor_id"])), 2147483647)
        self.assertEqual(cookies_of(headers)[COOKIE_USER], third["pz_visitor_id"])
        self.assertEqual(len(tracker.minted), 1, "nothing minted again")

    def test_a_64_bit_guest_cookie_is_read_exactly(self):
        for visitor in ("-9223372036854775807", "9223372036854775807", "4611686018427387905"):
            transport = routed()
            app = PersonyzeWSGI(html_app(visit=lambda v: v.decide("urn:doc")), client=client(transport))
            _, headers, _ = get(app, cookies=cookie_header({COOKIE_USER: visitor, COOKIE_SESSION: session_for(visitor)}))
            body = transport.bodies()[0]
            self.assertEqual((body["pz_visitor_id"], body["session_id"]), (visitor, session_for(visitor)), visitor)
            self.assertNotIn("pz_visitor_new", body)
            self.assertNotIn(COOKIE_USER, cookies_of(headers), "unchanged, not written again")

    def test_a_19_digit_tag_uid_is_continued_not_split(self):
        uid = "6917529027641081857"
        transport = routed(decision=deciding(handoff=True))
        app = PersonyzeWSGI(html_app(), client=client(transport), tracker=True)
        _, headers, body = get(app, cookies="stat_track_u_id=uid%3D{0}%26st%3D2".format(uid))
        sent = transport.bodies()[0]
        self.assertEqual(sent["pz_visitor_id"], uid)
        self.assertNotIn("user_id", sent)
        # handoff.uid is the same text, and goes to the tag as text.
        self.assertIn('"uid":"{0}"'.format(uid), body)
        self.assertEqual(cookies_of(headers)[COOKIE_USER], uid)
        self.assertNotIn(COOKIE_NEW, cookies_of(headers), "the tag minted it: not new")

    def test_a_guest_whose_id_went_nowhere_gets_no_cookie(self):
        # Never sent, it would come back on the next page not new: a guest whose
        # first call is on a later page would never be minted again at 64 bits.
        transport = routed()
        _, headers, _ = get(PersonyzeWSGI(html_app(), client=client(transport)), accept="application/json")
        self.assertEqual(transport.bodies(), [])
        self.assertNotIn(COOKIE_USER, cookies_of(headers))
        # Shown to the application, it is kept: the application may have stored
        # it - and still new, since nothing has named it.
        seen = []
        _, headers, _ = get(PersonyzeWSGI(html_app(visit=lambda v: seen.append(v.user_id.id)), client=client(transport)), accept="application/json")
        self.assertEqual(cookies_of(headers), {COOKIE_USER: seen[0], COOKIE_NEW: "1"})

    def test_a_minted_id_stays_new_across_requests_until_an_answer_names_it(self):
        # Page 1 reached the server - which logged it under the 64-bit id it
        # derived for the 32-bit one minted here - but its answer was lost. Read
        # back not new, page 2 was logged under the 32-bit id itself: one
        # visitor split in two, and kept at 32 bits (SPEC 3, the review of P7).
        tracker = deciding(mints64=True)
        lose = [True]

        def decision(body: Dict[str, Any]) -> Any:
            answer = tracker(body)
            return status(503, "the answer was lost") if lose[0] else answer

        transport = routed(decision=decision)
        app = PersonyzeWSGI(html_app(visit=lambda v: v.decide("urn:doc")), client=client(transport, retries=0))
        _, headers, _ = get(app)
        first = transport.bodies()[0]
        cookies = cookies_of(headers)
        self.assertEqual(cookies, {COOKIE_USER: first["pz_visitor_id"], COOKIE_NEW: "1"})
        line = [c for c in headers["set-cookie"] if c.startswith(COOKIE_NEW + "=")][0]
        self.assertNotIn("HttpOnly", line)
        self.assertIn("Secure", line)
        lose[0] = False
        _, headers, _ = get(app, cookies=cookie_header(cookies))
        second = transport.bodies()[1]
        self.assertEqual((second["pz_visitor_id"], second["pz_visitor_new"]), (first["pz_visitor_id"], True))
        self.assertEqual(len(set(tracker.logged)), 1, "page 2 logged under page 1's visitor")
        cookies = cookies_of(headers)
        self.assertEqual(cookies[COOKIE_USER], tracker.logged[0])
        self.assertEqual(cookies[COOKIE_NEW], "", "named now: cleared")
        cleared = [c for c in headers["set-cookie"] if c.startswith(COOKIE_NEW + "=")][0]
        self.assertIn("Max-Age=0", cleared)
        _, headers, _ = get(app, cookies=cookie_header({COOKIE_USER: cookies[COOKIE_USER], COOKIE_SESSION: cookies[COOKIE_SESSION]}))
        third = transport.bodies()[2]
        self.assertNotIn("pz_visitor_new", third)
        self.assertEqual(third["session_id"], cookies[COOKIE_SESSION])
        self.assertEqual(cookies_of(headers), {}, "nothing changed")

    def test_the_tags_visitor_is_not_the_cookies_new_one(self):
        # The tag's id wins over ours, and the tag minted it: the cookie that
        # said ours was new is cleared as the tag's id replaces it.
        transport = routed(decision=deciding(handoff=True))
        app = PersonyzeWSGI(html_app(), client=client(transport), tracker=True)
        _, headers, _ = get(app, cookies="{0}=612345678; {1}=1; stat_track_u_id=uid%3D712345678".format(COOKIE_USER, COOKIE_NEW))
        sent = transport.bodies()[0]
        self.assertEqual(sent["pz_visitor_id"], "712345678")
        self.assertNotIn("pz_visitor_new", sent)
        self.assertEqual(cookies_of(headers)[COOKIE_NEW], "")

    def test_a_server_before_protocol_2(self):
        # SPEC 1, "The server first": field 1 of the answer's session is the
        # visitor when the answer names none - kept in the cookie, with it.
        tracker = deciding(protocol=1)
        transport = routed(decision=tracker)
        app = PersonyzeWSGI(html_app(visit=lambda v: v.decide("urn:doc")), client=client(transport))
        _, headers, _ = get(app)
        cookies = cookies_of(headers)
        self.assertEqual(cookies[COOKIE_USER], tracker.minted[0])
        self.assertNotIn(COOKIE_NEW, cookies)
        get(app, cookies=cookie_header(cookies))
        self.assertEqual(transport.bodies()[1]["session_id"], cookies[COOKIE_SESSION])

    def test_user_id_is_read_once_the_pages_decision_is_in(self):
        # Read mid-flight, it was the 32-bit id the server was replacing.
        tracker = deciding(mints64=True)
        gate = threading.Event()

        def decision(body: Dict[str, Any]) -> Any:
            gate.wait(1)
            return tracker(body)

        seen = []

        def visit(v):
            threading.Timer(0.05, gate.set).start()
            seen.append(v.user_id.id)

        get(PersonyzeWSGI(html_app(visit=visit), client=client(routed(decision=decision)), inject=True))
        self.assertEqual(seen, [tracker.minted[0]])

    def test_user_id_does_not_wait_when_the_id_cannot_change(self):
        # Only a new guest's id can be renamed by the page's answer: your own id,
        # or a guest an answer has named, is read at once - a view reading it
        # early was held up to the decision.
        gate = threading.Event()

        def decision(body: Dict[str, Any]) -> Any:
            gate.wait(1)
            return deciding()(body)

        for identify, cookies in ((lambda environ: 42, ""), (None, "{0}=612345678".format(COOKIE_USER))):
            gate.clear()
            waited = []

            def visit(v):
                started = time.monotonic()
                v.user_id
                waited.append(time.monotonic() - started)
                gate.set()

            get(PersonyzeWSGI(html_app(visit=visit), client=client(routed(decision=decision)), inject=True, identify=identify), cookies=cookies)
            self.assertLess(waited[0], 0.3, identify)

    def test_user_id_can_be_set_as_in_1_0(self):
        transport = routed()

        def visit(v):
            v.user_id = 42
            v.decide("urn:doc")

        get(PersonyzeWSGI(html_app(visit=visit), client=client(transport)), accept="application/json")
        body = transport.bodies()[0]
        self.assertEqual(body["user_id"], 42)
        self.assertNotIn("pz_visitor_id", body)

    def test_asgi_adopts_too(self):
        tracker = deciding(mints64=True)
        transport = routed(decision=tracker)

        async def visit(v):
            await v.decide("urn:doc")
            await v.report_executed(240)

        _, headers, _ = asyncio.run(asgi_get(PersonyzeASGI(asgi_html(visit=visit), client=aclient(transport)), accept="application/json"))
        decision, report = transport.bodies()
        adopted = tracker.minted[0]
        self.assertEqual((report["pz_visitor_id"], report["session_id"]), (adopted, session_for(adopted)))
        self.assertEqual(cookies_of(headers)[COOKIE_USER], adopted)


class TestHelpers(unittest.TestCase):
    def test_anonymous_ids_stay_out_of_the_reserved_range(self):
        ids = [anonymous_id() for _ in range(1000)]
        self.assertTrue(all(500_000_000 <= int(a.id) <= 2147483647 and a.new for a in ids))
        wide = [int(anonymous_id(64).id) for _ in range(1000)]
        self.assertTrue(all(-(1 << 63) < v < -(1 << 31) or (1 << 62) <= v < (1 << 63) for v in wide))

    def test_context_from_headers(self):
        self.assertEqual(context_from_headers("Mozilla/5.0 (iPad)", "fr"), {"languages": "fr", "device_type": "tablet"})
        self.assertEqual(context_from_headers("", ""), {})


async def asgi_get(app: Any, path: str = "/", cookies: str = "", accept: str = "text/html") -> Tuple[int, Dict[str, List[str]], str]:
    headers = [(b"host", b"shop.example"), (b"accept", accept.encode()), (b"user-agent", b"Mozilla/5.0 (X11; Linux)"), (b"accept-language", b"en-GB")]
    if cookies:
        headers.append((b"cookie", cookies.encode()))
    scope = {"type": "http", "method": "GET", "scheme": "https", "path": path, "query_string": b"", "root_path": "", "headers": headers, "client": ("203.0.113.9", 5000), "server": ("shop.example", 443)}
    sent: List[Dict[str, Any]] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    start = sent[0]
    out: Dict[str, List[str]] = {}
    for name, value in start["headers"]:
        out.setdefault(name.decode().lower(), []).append(value.decode())
    return start["status"], out, b"".join(m.get("body", b"") for m in sent[1:]).decode()


def asgi_html(body: str = PAGE, visit: Any = None, chunks: int = 2):
    async def app(scope, receive, send):
        if visit is not None:
            await visit(scope["state"]["personyze"])
        data = body.encode()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/html; charset=utf-8"), (b"content-length", str(len(data)).encode())]})
        step = len(data) // chunks + 1
        for i in range(0, len(data), step):
            await send({"type": "http.response.body", "body": data[i:i + step], "more_body": i + step < len(data)})

    return app


def aclient(transport: RoutedTransport) -> AsyncClient:
    return AsyncClient(API_KEY, transport=AsyncRouted(transport), on_error=lambda e: None, wall_clock=lambda: NOW)


class TestASGI(unittest.TestCase):
    def test_inject_over_a_chunked_body(self):
        transport = routed()
        app = PersonyzeASGI(asgi_html(chunks=3), client=aclient(transport), inject=True)
        status, headers, body = asyncio.run(asgi_get(app, "/shop"))
        self.assertEqual(status, 200)
        self.assertIn('<div id="hero"><b>Hi</b></div>', body)
        self.assertEqual(headers["content-length"], [str(len(body.encode()))])
        self.assertIn(COOKIE_SESSION, cookies_of(headers))

    def test_decide_and_report_in_one_request_share_the_session(self):
        transport = routed()

        async def visit(v):
            d = await v.decide("urn:doc")
            await v.report_executed(d.action_ids[0])

        asyncio.run(asgi_get(PersonyzeASGI(asgi_html(visit=visit), client=aclient(transport)), accept="application/json"))
        decision, report = transport.bodies()
        self.assertEqual(report["session_id"], session_for(decision["pz_visitor_id"]))

    def test_the_page_decision_is_awaitable_in_the_handler(self):
        seen = []

        async def visit(v):
            seen.append((await v.page()).action_ids)

        asyncio.run(asgi_get(PersonyzeASGI(asgi_html(visit=visit), client=aclient(routed()), inject=True)))
        self.assertEqual(seen, [(240,)])

    def test_tracker(self):
        transport = routed(decision=deciding(handoff=True))
        app = PersonyzeASGI(asgi_html(), client=aclient(transport), tracker=True)
        _, _, body = asyncio.run(asgi_get(app))
        self.assertIn("window._S_T_SSR=", body)
        self.assertIn(SNIPPET, body)
        self.assertEqual(transport.bodies()[0]["handoff"]["ip"], "203.0.113.9")

    def test_lifespan_and_websocket_pass_through(self):
        called = []

        async def app(scope, receive, send):
            called.append(scope["type"])

        asyncio.run(PersonyzeASGI(app, client=aclient(routed()))({"type": "lifespan"}, None, None))
        self.assertEqual(called, ["lifespan"])


if __name__ == "__main__":
    unittest.main()
