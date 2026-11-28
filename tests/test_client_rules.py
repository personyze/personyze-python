"""The rules added after the Python test app (for-developer/pythonsdk-test) measured
the gaps: who a request is about, 429, what is retried, the typed helpers, the
content endpoints, the handoff, and the version on the wire."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import personyze
from personyze import (
    BadRequestError,
    Client,
    ConfigurationError,
    MemorySessionStore,
    ThrottledError,
    TransportError,
)
from personyze.sessions import server_user_id

from .support import API_KEY, FakeTransport, RecordingErrors, ok, status

NOW = 1_800_000_000.0


def make_client(transport, **kwargs):
    kwargs.setdefault("session_store", MemorySessionStore())
    kwargs.setdefault("on_error", lambda exc: None)
    kwargs.setdefault("wall_clock", lambda: NOW)
    return Client(API_KEY, transport=transport, **kwargs)


def session_of(user, start=NOW, counter=1):
    return "{0} {1} 7 {2} {0} 0 491 0".format(int(start), user, counter)


class TestWhoTheRequestIsAbout(unittest.TestCase):
    def test_a_missing_user_id_is_refused_before_sending(self):
        # The server mints a random visitor for a missing id, and a store keyed
        # by user id then made every guest that one visitor.
        transport = FakeTransport(ok())
        client = make_client(transport)
        for bad in (None, "", "   ", True, 1.5):
            with self.assertRaises(ConfigurationError):
                client.decide(bad, "doc")
            with self.assertRaises(ConfigurationError):
                client.report_executed(bad, 1)
        self.assertEqual(transport.calls, 0)

    def test_another_visitors_session_is_not_sent(self):
        # The login bug: the browser's store held the anonymous visitor's
        # session, and the server answered the logged-in user as that visitor.
        store = MemorySessionStore()
        store.save("42", session_of(500_000_123))
        transport = FakeTransport(ok())
        make_client(transport, session_store=store).decide(42, "doc")
        body = transport.body()
        self.assertNotIn("session_id", body)
        self.assertTrue(body["new_session"])

    def test_the_visitors_own_session_is_continued(self):
        for user_id, field in ((42, "42"), ("42", "42"), ("alice@example.com", str(server_user_id("alice@example.com")))):
            store = MemorySessionStore()
            store.save(str(user_id), session_of(field))
            transport = FakeTransport(ok())
            make_client(transport, session_store=store).decide(user_id, "doc")
            self.assertEqual(transport.body()["session_id"], session_of(field), user_id)
            self.assertNotIn("new_session", transport.body())

    def test_an_unreadable_owner_keeps_the_old_behaviour(self):
        store = MemorySessionStore()
        store.save("42", "opaque-session-from-a-test-double")
        transport = FakeTransport(ok())
        make_client(transport, session_store=store).decide(42, "doc")
        self.assertEqual(transport.body()["session_id"], "opaque-session-from-a-test-double")

    def test_the_failure_says_whose_call_it_was(self):
        errors = RecordingErrors()
        client = make_client(FakeTransport(TransportError("connection failed: refused")), on_error=errors)
        client.decide(77, "doc")
        self.assertEqual(errors.errors[0].user_id, 77)
        self.assertEqual(errors.errors[0].operation, "decide")


class TestThrottled(unittest.TestCase):
    PAUSED = "Tracking is paused on this account: the plan's page-view allowance is used up, or the account awaits an upgrade"

    def test_429_fails_open_and_is_not_retried(self):
        errors = RecordingErrors()
        transport = FakeTransport(status(429, self.PAUSED))
        client = make_client(transport, on_error=errors)

        decisions = client.decide(1, "doc")

        self.assertFalse(decisions)
        self.assertTrue(decisions.failed)
        self.assertIsInstance(decisions.error, ThrottledError)
        self.assertEqual(decisions.error.status, 429)
        self.assertIn("Tracking is paused", str(decisions.error))
        self.assertEqual(transport.calls, 1)
        self.assertEqual(errors.operations, ["decide"])

    def test_429_is_a_transport_error_for_reports_too(self):
        transport = FakeTransport(status(429, self.PAUSED))
        self.assertTrue(make_client(transport).report_executed(1, 88).failed)


class TestStatusRules(unittest.TestCase):
    def test_other_4xx_raise_like_a_400(self):
        for code in (403, 404, 405):
            transport = FakeTransport(status(code, "nope"))
            with self.assertRaises(BadRequestError) as caught:
                make_client(transport).decide(1, "doc")
            self.assertEqual(caught.exception.status, code)
            self.assertEqual(transport.calls, 1)

    def test_a_redirect_says_base_url_is_no_api_host(self):
        transport = FakeTransport(status(301, ""))
        with self.assertRaises(BadRequestError) as caught:
            make_client(transport).decide(1, "doc")
        self.assertIn("base_url", str(caught.exception))

    def test_a_decide_carrying_a_purchase_is_a_write(self):
        # Retried without an answer, a purchase in the batch could count twice.
        transport = FakeTransport(TransportError("request timed out"))
        make_client(transport).decide(1, "doc", commands=[["Product Purchased", "SKU-1"]])
        self.assertEqual(transport.calls, 1)

    def test_a_bare_decide_is_retried_without_an_answer(self):
        transport = FakeTransport(TransportError("connection failed: refused"), ok())
        self.assertFalse(make_client(transport).decide(1, "doc").failed)
        self.assertEqual(transport.calls, 2)

    def test_the_failed_result_carries_its_error(self):
        decisions = make_client(FakeTransport(status(503, "down"))).decide(1, "doc")
        self.assertTrue(decisions.failed)
        self.assertEqual(decisions.error.status, 503)
        self.assertFalse(make_client(FakeTransport(ok())).decide(1, "doc").failed)


class TestTypedHelpers(unittest.TestCase):
    def test_report_closed(self):
        transport = FakeTransport(ok())
        make_client(transport).report_closed(1, 88)
        self.assertEqual(transport.commands(), [["action status", 88, "close"]])

    def test_report_purchase_with_and_without_attribution(self):
        transport = FakeTransport(ok())
        client = make_client(transport)
        client.report_purchase(1, "SKU-1", action_id=88, quantity=2)
        client.report_purchase(1, "SKU-2")
        self.assertEqual(transport.commands(0), [["Product Purchased", "SKU-1", "action_id", 88, "quantity", 2]])
        self.assertEqual(transport.commands(1), [["Product Purchased", "SKU-2"]])

    def test_set_profile(self):
        transport = FakeTransport(ok())
        client = make_client(transport)
        client.set_profile(1, {"plan": "pro", "seats": 5})
        self.assertEqual(transport.commands(), [["User Profile", "plan", "pro", "seats", 5]])
        client.set_profile(1, {})
        self.assertEqual(transport.calls, 1)

    def test_an_empty_track_sends_nothing(self):
        transport = FakeTransport(ok())
        result = make_client(transport).track(1, [])
        self.assertEqual(transport.calls, 0)
        self.assertFalse(result.failed)


class TestContentEndpoints(unittest.TestCase):
    def test_actions(self):
        rows = [{"id": 240, "content_type": "text/html", "placeholders": [635]}]
        transport = FakeTransport(ok(rows))  # type: ignore[arg-type]
        self.assertEqual(make_client(transport).actions([240, "241"]), rows)
        self.assertEqual(
            transport.requests[0].url,
            "https://app.personyze.com/rest/actions/columns/id,content_type,content_param,content_begin,content_end,placeholders,placeholder_order/where/id:240,241",
        )
        self.assertEqual(transport.requests[0].method, "GET")

    def test_no_ids_no_request(self):
        transport = FakeTransport(ok())
        client = make_client(transport)
        self.assertEqual(client.actions([]), [])
        self.assertEqual(client.placeholders([]), [])
        self.assertEqual(transport.calls, 0)

    def test_placeholders_with_columns(self):
        transport = FakeTransport(ok([]))  # type: ignore[arg-type]
        client = make_client(transport)
        client.placeholders([635])
        client.placeholders([635], ["id", "html_change"])
        self.assertTrue(transport.requests[0].url.endswith("/rest/placeholders/columns/id,name,html_id,units_count_max/where/id:635"))
        self.assertTrue(transport.requests[1].url.endswith("/rest/placeholders/columns/id,html_change/where/id:635"))
        with self.assertRaises(ConfigurationError):
            client.placeholders([635], ["id; DROP"])
        with self.assertRaises(ConfigurationError):
            client.actions(["x"])

    def test_tracker_code_is_text(self):
        snippet = "<script>window._S_T||(function(){})()</script>"
        transport = FakeTransport(status(200, snippet))
        self.assertEqual(make_client(transport).tracker_code(), snippet)

    def test_content_endpoints_raise(self):
        errors = RecordingErrors()
        client = make_client(FakeTransport(status(400, "Column x doesn't exist")), on_error=errors)
        with self.assertRaises(BadRequestError):
            client.placeholders([1], ["x"])
        # Raised, and left to the caller: the content catalog expects this 400
        # from an older server and falls back; it is no failure to announce.
        self.assertEqual(errors.operations, [])
        with self.assertRaises(TransportError):
            make_client(FakeTransport(status(200, '{"not": "a list"}'))).actions([1])


class TestHandoff(unittest.TestCase):
    def test_sent_with_the_decision(self):
        transport = FakeTransport(ok({"handoff": {"js": "x"}}))
        handoff = {"url": "https://shop.example/", "referrer": "", "user_agent": "UA", "accept_language": "en", "ip": "1.2.3.4"}
        decisions = make_client(transport).decide(1, "https://shop.example/", handoff=handoff)
        self.assertEqual(transport.body()["handoff"], handoff)
        self.assertEqual(decisions.raw["handoff"], {"js": "x"})

    def test_checked(self):
        client = make_client(FakeTransport(ok()))
        with self.assertRaises(ConfigurationError):
            client.decide(1, "doc", handoff={"url": "https://x/", "cookie": "y"})
        with self.assertRaises(ConfigurationError):
            client.decide(1, "doc", handoff={"referrer": "https://x/"})


class TestVersion(unittest.TestCase):
    def test_the_user_agent_carries_the_package_version(self):
        transport = FakeTransport(ok())
        make_client(transport).decide(1, "doc")
        self.assertEqual(transport.requests[0].headers["User-Agent"], "personyze-python/" + personyze.__version__)

    def test_pyproject_reads_the_version_from_the_package(self):
        # Two copies drifted once (0.1.0 in the package, 1.0.0 in pyproject).
        pyproject = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()
        self.assertIn('dynamic = ["version"]', pyproject)
        self.assertNotRegex(pyproject, re.compile(r'^version\s*=', re.M))
        self.assertIn('path = "personyze/__init__.py"', pyproject)


if __name__ == "__main__":
    unittest.main()
