"""Client behaviour: the wire format, and the failure policy from SPEC section 5."""

from __future__ import annotations

import base64
import unittest

from personyze import (
    AuthError,
    BadRequestError,
    Client,
    ConfigurationError,
    Decisions,
    MemorySessionStore,
    TransportError,
)

from .support import (
    API_KEY,
    ExplodingStore,
    FakeClock,
    FakeTransport,
    RecordingErrors,
    ok,
    session_string,
    status,
)

#: A fixed "now" for the session-expiry tests, so no test depends on the wall clock.
NOW = 1_800_000_000.0


def make_client(transport, **kwargs):
    kwargs.setdefault("session_store", MemorySessionStore())
    # Silence the default logger unless a test is specifically about it, so a
    # passing run has no stray warnings in it.
    kwargs.setdefault("on_error", lambda exc: None)
    return Client(API_KEY, transport=transport, **kwargs)


class TestRequestShape(unittest.TestCase):
    def test_decide_posts_navigate_with_basic_auth(self):
        transport = FakeTransport(ok({"session_id": "s1"}))
        client = make_client(transport)

        client.decide(123456, "urn:personyze:doc:checkout")

        request = transport.requests[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url, "https://app.personyze.com/rest/tracker-v1")
        self.assertEqual(request.headers["Content-Type"], "application/json")
        expected = "Basic " + base64.b64encode(("api:" + API_KEY).encode()).decode()
        self.assertEqual(request.headers["Authorization"], expected)
        body = transport.body()
        self.assertEqual(body["user_id"], 123456)
        self.assertEqual(body["commands"], [["Navigate", "urn:personyze:doc:checkout"]])
        self.assertTrue(body["new_session"])
        self.assertNotIn("session_id", body)  # first request for this user

    def test_extra_commands_precede_the_navigate(self):
        # Order matters on the wire: log what happened, then ask what to do next.
        transport = FakeTransport(ok())
        client = make_client(transport)

        client.decide(1, "doc", commands=[["Product Added to cart", "SKU-1"]])

        self.assertEqual(
            transport.commands(),
            [["Product Added to cart", "SKU-1"], ["Navigate", "doc"]],
        )

    def test_context_fields_are_sent_and_typos_rejected(self):
        transport = FakeTransport(ok())
        client = make_client(transport)

        client.decide(1, "doc", languages="en, es", device_type="phone", time_zone=-4)
        body = transport.body()
        self.assertEqual(body["languages"], "en, es")
        self.assertEqual(body["device_type"], "phone")
        self.assertEqual(body["time_zone"], -4)

        with self.assertRaises(ConfigurationError):
            client.decide(1, "doc", langauges="en")

    def test_extra_dict_passes_unmodelled_fields_through(self):
        transport = FakeTransport(ok())
        client = make_client(transport)
        client.decide(1, "doc", extra={"future_field": 7})
        self.assertEqual(transport.body()["future_field"], 7)

    def test_report_executed_and_engaged_send_no_navigate(self):
        transport = FakeTransport(ok())
        client = make_client(transport)

        client.report_executed(1, 88)
        client.report_engaged(1, 88)

        self.assertEqual(transport.commands(0), [["action status", 88, "executed"]])
        self.assertEqual(transport.commands(1), [["action status", 88, "target"]])
        for i in (0, 1):
            self.assertNotIn("Navigate", [c[0] for c in transport.commands(i)])

    def test_track_sends_commands_verbatim_and_no_navigate(self):
        transport = FakeTransport(ok())
        client = make_client(transport)

        client.track(7, [["User Profile", "plan", "pro"], ["Products Purchased"]])

        self.assertEqual(
            transport.commands(),
            [["User Profile", "plan", "pro"], ["Products Purchased"]],
        )


class TestFailOpen(unittest.TestCase):
    def test_decide_returns_empty_on_transport_failure(self):
        errors = RecordingErrors()
        transport = FakeTransport(TransportError("connection failed: refused"))
        client = make_client(transport, on_error=errors)

        decisions = client.decide(1, "doc")

        self.assertIsInstance(decisions, Decisions)
        self.assertFalse(decisions)
        self.assertEqual(decisions.actions, [])
        self.assertFalse(decisions.has(88))
        self.assertEqual(len(errors.errors), 1)
        self.assertEqual(errors.operations, ["decide"])

    def test_decide_returns_empty_on_persistent_5xx(self):
        errors = RecordingErrors()
        transport = FakeTransport(status(500, "oops"))
        client = make_client(transport, on_error=errors)

        self.assertFalse(client.decide(1, "doc"))
        self.assertEqual(transport.calls, 2)  # one attempt, one retry
        self.assertIsInstance(errors.errors[0], TransportError)

    def test_malformed_200_body_is_treated_as_a_failure(self):
        errors = RecordingErrors()
        transport = FakeTransport(status(200, "<html>a proxy said hello</html>"))
        client = make_client(transport, on_error=errors)

        self.assertFalse(client.decide(1, "doc"))
        self.assertIsInstance(errors.errors[0], TransportError)

    def test_event_reporting_never_raises_but_always_reports(self):
        errors = RecordingErrors()
        transport = FakeTransport(TransportError("request timed out"))
        client = make_client(transport, on_error=errors)

        client.report_executed(1, 88)  # must not raise

        self.assertEqual(errors.operations, ["report_executed"])

    def test_default_on_error_logs(self):
        transport = FakeTransport(TransportError("request timed out"))
        client = Client(API_KEY, transport=transport)  # no on_error supplied
        with self.assertLogs("personyze", level="WARNING") as captured:
            client.decide(1, "doc")
        self.assertIn("decide", captured.output[0])

    def test_broken_on_error_callback_cannot_break_the_page(self):
        def boom(exc):
            raise RuntimeError("handler is broken")

        transport = FakeTransport(TransportError("request timed out"))
        client = make_client(transport, on_error=boom)
        with self.assertLogs("personyze", level="ERROR"):
            self.assertFalse(client.decide(1, "doc"))


class TestFailLoud(unittest.TestCase):
    def test_400_raises_and_is_not_retried(self):
        errors = RecordingErrors()
        transport = FakeTransport(status(400, "Invalid session_id"))
        client = make_client(transport, on_error=errors)

        with self.assertRaises(BadRequestError) as caught:
            client.decide(1, "doc")

        self.assertEqual(transport.calls, 1)
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("Invalid session_id", str(caught.exception))
        self.assertEqual(errors.operations, ["decide"])

    def test_401_raises_auth_error_and_is_not_retried(self):
        transport = FakeTransport(status(401, "Unauthorized"))
        client = make_client(transport)

        with self.assertRaises(AuthError):
            client.decide(1, "doc")
        self.assertEqual(transport.calls, 1)

    def test_401_from_a_write_also_raises(self):
        transport = FakeTransport(status(401, "Unauthorized"))
        client = make_client(transport)
        with self.assertRaises(AuthError):
            client.report_executed(1, 88)
        self.assertEqual(transport.calls, 1)

    def test_explicit_opt_out_makes_config_errors_fail_open(self):
        errors = RecordingErrors()
        transport = FakeTransport(status(400, "bad"))
        client = make_client(transport, on_error=errors, raise_config_errors=False)

        self.assertFalse(client.decide(1, "doc"))
        self.assertEqual(len(errors.errors), 1)


class TestRetries(unittest.TestCase):
    def test_single_retry_on_503_then_success(self):
        transport = FakeTransport(status(503, "Service Unavailable"), ok({"actions": [{"id": 5}]}))
        client = make_client(transport)

        decisions = client.decide(1, "doc")

        self.assertEqual(transport.calls, 2)
        self.assertTrue(decisions.has(5))

    def test_at_most_one_retry_even_when_more_are_configured(self):
        transport = FakeTransport(status(503, ""))
        client = make_client(transport, retries=5)
        client.decide(1, "doc")
        self.assertEqual(transport.calls, 2)

    def test_retries_zero_disables_the_retry(self):
        transport = FakeTransport(status(503, ""))
        client = make_client(transport, retries=0)
        client.decide(1, "doc")
        self.assertEqual(transport.calls, 1)

    def test_no_retry_once_the_time_budget_is_spent(self):
        # The timeout covers the whole call, so a slow first attempt spends the
        # budget and a retry would only make the page wait longer to fail.
        clock = FakeClock()
        transport = FakeTransport(status(503, ""), clock=clock, elapsed=0.95)
        client = make_client(transport, timeout=1.0, clock=clock)

        client.decide(1, "doc")

        self.assertEqual(transport.calls, 1)

    def test_remaining_budget_is_passed_to_the_transport(self):
        clock = FakeClock()
        transport = FakeTransport(status(503, ""), ok(), clock=clock, elapsed=0.2)
        client = make_client(transport, timeout=1.0, clock=clock)

        client.decide(1, "doc")

        self.assertAlmostEqual(transport.requests[0].timeout, 1.0, places=6)
        self.assertAlmostEqual(transport.requests[1].timeout, 0.8, places=6)

    def test_write_is_not_retried_when_no_response_came_back(self):
        # A timeout on a conversion report is ambiguous: the server may well have
        # recorded it. Double-counting a purchase is worse than missing one.
        errors = RecordingErrors()
        transport = FakeTransport(TransportError("request timed out"))
        client = make_client(transport, on_error=errors)

        client.report_executed(1, 88)

        self.assertEqual(transport.calls, 1)

    def test_write_is_retried_once_on_5xx(self):
        transport = FakeTransport(status(503, ""), ok())
        client = make_client(transport)
        client.report_executed(1, 88)
        self.assertEqual(transport.calls, 2)


class TestConstruction(unittest.TestCase):
    def test_http_base_url_is_refused(self):
        with self.assertRaises(ConfigurationError) as caught:
            Client(API_KEY, base_url="http://app.personyze.com")
        self.assertIn("https", str(caught.exception))
        # ValueError as well, so config parsing that catches ValueError still works.
        self.assertIsInstance(caught.exception, ValueError)

    def test_non_https_schemes_are_refused(self):
        for url in ("ftp://app.personyze.com", "app.personyze.com", ""):
            with self.assertRaises(ConfigurationError):
                Client(API_KEY, base_url=url)

    def test_missing_api_key_is_refused(self):
        for key in ("", "   ", None):
            with self.assertRaises(ConfigurationError):
                Client(key)  # type: ignore[arg-type]

    def test_non_positive_timeout_is_refused(self):
        with self.assertRaises(ConfigurationError):
            Client(API_KEY, timeout=0)

    def test_base_url_accepts_the_form_copied_from_the_wiki(self):
        client = Client(API_KEY, base_url="https://api.personyze.com/rest/")
        self.assertEqual(client.base_url, "https://api.personyze.com")

    def test_white_label_base_url_is_honoured(self):
        transport = FakeTransport(ok())
        client = Client(API_KEY, base_url="https://counter1.personyze.com", transport=transport)
        client.decide(1, "doc")
        self.assertEqual(
            transport.requests[0].url, "https://counter1.personyze.com/rest/tracker-v1"
        )


class TestSecrecy(unittest.TestCase):
    def test_repr_does_not_leak_the_key(self):
        client = Client(API_KEY)
        self.assertNotIn(API_KEY, repr(client))
        self.assertNotIn(API_KEY, str(client))
        self.assertNotIn(API_KEY, repr(client.__dict__.get("_auth_header", "")))

    def test_exception_text_does_not_leak_the_key(self):
        # Even if the far end echoes it back at us, it must not reach a log line.
        transport = FakeTransport(status(400, "bad key " + API_KEY + " rejected"))
        client = make_client(transport)

        with self.assertRaises(BadRequestError) as caught:
            client.decide(1, "doc")

        self.assertNotIn(API_KEY, str(caught.exception))
        self.assertIn("***", str(caught.exception))

    def test_key_never_appears_in_a_url(self):
        transport = FakeTransport(ok())
        client = make_client(transport)
        client.decide(1, "doc")
        client.verdict(1878)
        for request in transport.requests:
            self.assertNotIn(API_KEY, request.url)


class TestSessionHandling(unittest.TestCase):
    def test_session_round_trip(self):
        transport = FakeTransport(ok({"session_id": "sess-1"}), ok({"session_id": "sess-2"}))
        store = MemorySessionStore()
        client = make_client(transport, session_store=store)

        first = client.decide(42, "doc")
        second = client.decide(42, "doc")

        self.assertEqual(first.session_id, "sess-1")
        self.assertNotIn("session_id", transport.body(0))
        self.assertEqual(transport.body(1)["session_id"], "sess-1")
        self.assertEqual(store.load("42"), "sess-2")
        self.assertEqual(second.session_id, "sess-2")

    def test_sessions_do_not_bleed_between_users(self):
        transport = FakeTransport(ok({"session_id": "sess-a"}), ok({"session_id": "sess-b"}))
        store = MemorySessionStore()
        client = make_client(transport, session_store=store)

        client.decide("user-a", "doc")
        client.decide("user-b", "doc")

        self.assertNotIn("session_id", transport.body(1))
        self.assertEqual(store.load("user-a"), "sess-a")
        self.assertEqual(store.load("user-b"), "sess-b")

    def test_reports_reuse_the_stored_session(self):
        transport = FakeTransport(ok({"session_id": "s1"}), ok({"session_id": "s1"}))
        client = make_client(transport)

        client.decide(1, "doc")
        client.report_executed(1, 88)

        self.assertEqual(transport.body(1)["session_id"], "s1")

    def test_a_broken_store_does_not_break_the_render(self):
        errors = RecordingErrors()
        transport = FakeTransport(ok({"session_id": "s1", "actions": [{"id": 3}]}))
        client = make_client(transport, session_store=ExplodingStore(), on_error=errors)

        decisions = client.decide(1, "doc")

        self.assertTrue(decisions.has(3))
        self.assertEqual(errors.operations, ["session", "session"])  # load + save

    def test_with_session_store_shares_configuration(self):
        transport = FakeTransport(ok({"session_id": "s1"}))
        base = make_client(transport, timeout=2.5)
        other = MemorySessionStore()

        bound = base.with_session_store(other)
        bound.decide(1, "doc")

        self.assertIsNot(bound, base)
        self.assertEqual(bound.base_url, base.base_url)
        self.assertEqual(other.load("1"), "s1")
        self.assertIsNone(base.session_store.load("1"))


class TestNewSessionIsComputed(unittest.TestCase):
    """SPEC section 3, and the bug this class exists to keep dead.

    ``new_session: true`` next to a **valid** session does not mean "recover if
    stale" — it tells the server to start a new session, and the server does:
    it zeroes the start time and increments the session counter. Sending it on
    every request therefore re-buckets the visitor in any per-session A/B
    rotation and pins bounce rate at 100%. Sending it on none is the mirror
    failure: a stale or corrupt id then answers ``400 Invalid session_id``.
    """

    def client_with(self, stored, transport, **kwargs):
        store = MemorySessionStore()
        if stored is not None:
            store.save("1", stored)
        return make_client(transport, session_store=store, wall_clock=lambda: NOW, **kwargs)

    def test_first_request_for_a_user_asks_for_a_new_session(self):
        transport = FakeTransport(ok())
        self.client_with(None, transport).decide(1, "doc")
        self.assertTrue(transport.body()["new_session"])
        self.assertNotIn("session_id", transport.body())

    def test_a_live_session_is_continued_not_restarted(self):
        # The regression: this used to be True, so every call opened a session.
        transport = FakeTransport(ok())
        self.client_with(session_string(NOW - 60), transport).decide(1, "doc")
        self.assertNotIn("new_session", transport.body())
        self.assertEqual(transport.body()["session_id"], session_string(NOW - 60))

    def test_a_session_past_the_ninety_minute_ttl_starts_a_new_one(self):
        transport = FakeTransport(ok())
        self.client_with(session_string(NOW - 91 * 60), transport).decide(1, "doc")
        self.assertTrue(transport.body()["new_session"])

    def test_a_corrupt_stored_session_heals_instead_of_400ing(self):
        transport = FakeTransport(ok())
        self.client_with("not-a-real-session", transport).decide(1, "doc")
        self.assertTrue(transport.body()["new_session"])

    def test_three_calls_in_a_row_keep_one_session(self):
        # The unit-level twin of conformance step 7: only the first call may ask
        # for a new session, and only because nothing was stored yet.
        live = session_string(NOW)
        transport = FakeTransport(ok({"session_id": live}))
        client = self.client_with(None, transport)

        for _ in range(3):
            client.decide(1, "doc")

        asked = [transport.body(i).get("new_session", False) for i in range(3)]
        self.assertEqual(asked, [True, False, False])

    def test_reports_land_in_the_session_the_action_was_shown_in(self):
        live = session_string(NOW)
        transport = FakeTransport(ok({"session_id": live}))
        client = self.client_with(live, transport)

        client.report_executed(1, 88)
        client.report_engaged(1, 88)
        client.track(1, [["User Profile", "plan", "pro"]])

        for i in range(3):
            self.assertNotIn("new_session", transport.body(i))
            self.assertEqual(transport.body(i)["session_id"], live)

    def test_true_still_forces_a_new_session_over_a_live_one(self):
        transport = FakeTransport(ok())
        client = self.client_with(session_string(NOW), transport)
        client.decide(1, "doc", new_session=True)
        self.assertTrue(transport.body()["new_session"])

    def test_false_asks_for_the_strict_error_instead(self):
        transport = FakeTransport(ok())
        client = self.client_with("not-a-real-session", transport)
        client.decide(1, "doc", new_session=False)
        self.assertNotIn("new_session", transport.body())

    def test_the_default_uses_wall_clock_time_not_the_budget_clock(self):
        # `clock` is monotonic and measures the request deadline; session start
        # times are Unix timestamps. Comparing one against the other would read
        # every session as expired (or none of them), depending on uptime.
        transport = FakeTransport(ok())
        store = MemorySessionStore()
        store.save("1", session_string(NOW))
        client = make_client(
            transport,
            session_store=store,
            clock=FakeClock(),  # monotonic, starts at 1000.0
            wall_clock=lambda: NOW,
        )
        client.decide(1, "doc")
        self.assertNotIn("new_session", transport.body())


class TestVerdict(unittest.TestCase):
    def test_verdict_gets_the_ab_test_endpoint(self):
        payload = {"condition_id": 1878, "has_winner": False, "message": "not enough sessions"}
        transport = FakeTransport(ok(payload))
        client = make_client(transport)

        result = client.verdict(1878)

        request = transport.requests[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(
            request.url, "https://app.personyze.com/rest/ab_test/where/condition_id=1878"
        )
        self.assertIsNone(request.body)
        self.assertEqual(result, payload)

    def test_verdict_raises_rather_than_reading_as_no_winner(self):
        errors = RecordingErrors()
        transport = FakeTransport(TransportError("connection failed: refused"))
        client = make_client(transport, on_error=errors)

        with self.assertRaises(TransportError):
            client.verdict(1878)
        self.assertEqual(errors.operations, ["verdict"])

    def test_verdict_rejects_a_non_numeric_campaign_id(self):
        client = make_client(FakeTransport(ok()))
        with self.assertRaises(ConfigurationError):
            client.verdict("not-an-id")


if __name__ == "__main__":
    unittest.main()
