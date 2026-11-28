"""The cookie store within one request, the session's visitor, and the new Decisions members."""

from __future__ import annotations

import unittest

from personyze import Client, CookieSessionStore, Decisions, TransportError
from personyze.sessions import server_user_id, session_user

from .support import API_KEY, FakeTransport, ok


class TestCookieStoreWithinARequest(unittest.TestCase):
    def test_a_later_call_reads_what_an_earlier_one_saved(self):
        # decide() then report_executed() on a first visit: the request carries
        # no cookie, and the report used to go out with no session at all.
        written = []
        store = CookieSessionStore({}, lambda name, value: written.append((name, value)))
        session = "1800000000 42 7 1 1800000000 0 491 0"
        transport = FakeTransport(ok({"session_id": session, "actions": [{"id": 88}]}), ok({"session_id": session}))
        client = Client(API_KEY, transport=transport, session_store=store, on_error=lambda e: None, wall_clock=lambda: 1_800_000_000.0)

        client.decide(42, "doc")
        client.report_executed(42, 88)

        self.assertEqual(transport.body(1)["session_id"], session)
        self.assertNotIn("new_session", transport.body(1))
        self.assertEqual(written, [("personyze_session_id", session)])

    def test_a_new_session_replaces_the_cookie_once(self):
        written = []
        store = CookieSessionStore({"personyze_session_id": "old"}, lambda name, value: written.append(value))
        store.save("1", "new")
        store.save("1", "new")
        self.assertEqual(store.load("1"), "new")
        self.assertEqual(written, ["new"])


class TestSessionVisitor(unittest.TestCase):
    def test_session_user_reads_field_one(self):
        self.assertEqual(session_user("1800000000 42 7 1 1800000000 0 491 0"), 42)
        self.assertEqual(session_user("1800000000 -963761860 7 1"), -963761860)
        for unreadable in (None, "", "junk", "1800000000 abc 7", 42):
            self.assertIsNone(session_user(unreadable))  # type: ignore[arg-type]

    def test_session_user_reads_a_64_bit_visitor_exactly(self):
        # Ten digits at most made a 64-bit visitor's session nobody's; read
        # through a double, two neighbours would own each other's.
        for visitor in (9223372036854775807, -9223372036854775807, 4611686018427387905, 12345678901):
            self.assertEqual(session_user("1800000000 {0} 7 1 1800000000 0 491 0".format(visitor)), visitor)
        self.assertNotEqual(session_user("1800000000 4611686018427387905 7 1"), 4611686018427387904)
        for unreadable in ("1800000000 9223372036854775808 7 1", "1800000000 -9223372036854775808 7 1", "1800000000 12345678901234567890 7 1"):
            self.assertIsNone(session_user(unreadable), unreadable)
        # Only as the server writes it: no leading zeros, no sign but '-', never 0.
        for unwritten in ("1800000000 0042 7 1", "1800000000 +42 7 1", "1800000000 0 7 1", "1800000000 -0 7 1"):
            self.assertIsNone(session_user(unwritten), unwritten)

    def test_server_user_id_mirrors_the_tracker(self):
        # Measured on the live endpoint: this string came back as -963761860.
        self.assertEqual(server_user_id("pythonsdk-test-6ada7418@example.com"), -963761860)
        self.assertEqual(server_user_id(123), 123)
        self.assertEqual(server_user_id("123"), 123)
        self.assertEqual(server_user_id(" 42 "), 42)
        self.assertEqual(server_user_id("0x1A"), 26)  # JavaScript's Number()
        self.assertEqual(server_user_id("1e3"), 1000)
        self.assertEqual(server_user_id(-5), -5)
        # Zero, out of 32-bit range, or not a number: the CRC32 of the text.
        self.assertEqual(server_user_id(0), server_user_id("0"))
        self.assertEqual(server_user_id(2 ** 40), server_user_id(str(2 ** 40)))
        self.assertNotEqual(server_user_id("12px"), 12)
        # A fraction too, as the frozen version 1 coercion does (the sdkV1 vectors).
        self.assertEqual(server_user_id("12.5"), 327728169)
        # A text whose CRC32 is 0 names nobody; a float the client refuses.
        self.assertIsNone(server_user_id(""))
        self.assertIsNone(server_user_id(12.5))
        self.assertIsNone(server_user_id(None))

    def test_an_int_past_2_53_is_hashed_as_the_server_reads_it(self):
        # Sent as a JSON number, it reaches the server as a rounded double, and
        # the text hashed is JavaScript's String() of that double. Hashing the
        # exact digits never matched the session's visitor: a new session on
        # every request for a customer id that long.
        self.assertEqual(server_user_id(2 ** 60), server_user_id("1152921504606847000"))
        self.assertEqual(server_user_id(2 ** 60 + 1), server_user_id(2 ** 60))
        self.assertEqual(server_user_id(10 ** 21), server_user_id("1e+21"))
        self.assertEqual(server_user_id(2 ** 53), server_user_id(str(2 ** 53)))
        # As text, a long id is hashed as written: pass such ids as text.
        self.assertNotEqual(server_user_id(str(2 ** 60 + 1)), server_user_id(str(2 ** 60)))


class TestDecisionsAdditions(unittest.TestCase):
    RAW = {"actions": [{"id": 88, "data": {"html": "B"}}, {"id": 90}]}

    def test_first_of(self):
        d = Decisions(self.RAW)
        self.assertEqual(d.first_of([89, 90, 88]), 90)
        self.assertIsNone(d.first_of([1, 2]))
        self.assertIsNone(Decisions.failure(TransportError("x")).first_of([88]))

    def test_data_for(self):
        d = Decisions(self.RAW)
        self.assertEqual(d.data_for(88), {"html": "B"})
        self.assertIsNone(d.data_for(90))
        self.assertIsNone(d.data_for(1))

    def test_failure_is_empty_and_says_why(self):
        error = TransportError("request timed out")
        d = Decisions.failure(error)
        self.assertFalse(d)
        self.assertTrue(d.failed)
        self.assertIs(d.error, error)
        self.assertIn("timed out", repr(d))
        self.assertFalse(Decisions.empty().failed)


if __name__ == "__main__":
    unittest.main()
