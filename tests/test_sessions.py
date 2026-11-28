"""Session stores, including the framework ones — proven without the frameworks."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import types
import unittest

from personyze import (
    SESSION_EXPIRY_MARGIN_SECONDS,
    SESSION_TTL_SECONDS,
    Client,
    CookieSessionStore,
    DjangoSessionStore,
    FlaskSessionStore,
    MemorySessionStore,
    SessionStore,
    is_session_expired,
    session_start_time,
)

from .support import API_KEY, FakeTransport, ok, session_string

PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def install_stub(name: str, module: types.ModuleType, case: unittest.TestCase) -> None:
    """Put a stand-in module in ``sys.modules`` for the duration of one test.

    Django and Flask are not installed here, and installing them to test twenty
    lines of glue would be a poor trade. Stubbing also tests the thing that
    actually matters: that the import happens lazily, inside the class, where a
    stub can still satisfy it.
    """
    previous = sys.modules.get(name)
    sys.modules[name] = module
    parent, _, child = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], child, module)

    def restore() -> None:
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous

    case.addCleanup(restore)


class TestSessionExpiry(unittest.TestCase):
    """SPEC section 3: ``new_session`` is computed from field 0, never hard-coded.

    The rule has to be right in both directions. Read a live session as expired
    and every request starts a new one, which re-buckets the visitor in any
    per-session A/B rotation. Read a dead or corrupt one as live and the request
    answers ``400 Invalid session_id`` with no way out.
    """

    NOW = 1_800_000_000.0

    def test_fresh_session_is_not_expired(self):
        self.assertFalse(is_session_expired(session_string(self.NOW), self.NOW))
        # An hour in, still inside the 90 minute window.
        self.assertFalse(is_session_expired(session_string(self.NOW - 3600), self.NOW))

    def test_session_older_than_the_ttl_is_expired(self):
        self.assertTrue(is_session_expired(session_string(self.NOW - 91 * 60), self.NOW))

    def test_the_boundary_falls_on_the_margin_not_the_ttl(self):
        # A few seconds of slack, so a session about to die is renewed here
        # rather than rejected by the server mid-flight.
        just_inside = self.NOW - SESSION_TTL_SECONDS + SESSION_EXPIRY_MARGIN_SECONDS + 1
        just_outside = self.NOW - SESSION_TTL_SECONDS + SESSION_EXPIRY_MARGIN_SECONDS
        self.assertFalse(is_session_expired(session_string(just_inside), self.NOW))
        self.assertTrue(is_session_expired(session_string(just_outside), self.NOW))

    def test_unparseable_values_read_as_long_expired_so_they_self_heal(self):
        for value in (None, "", "   ", "garbage", "not-a-real-session", "\t\n", "-5 1 2 1"):
            with self.subTest(value=value):
                self.assertTrue(
                    is_session_expired(value, self.NOW),
                    "{0!r} was read as a live session".format(value),
                )

    def test_start_time_is_the_leading_integer_and_nothing_else(self):
        self.assertEqual(session_start_time("1700000000 1 2 1 1700000000 0 491 0"), 1700000000)
        self.assertEqual(session_start_time("1700000000"), 1700000000)
        self.assertEqual(session_start_time("  1700000000 1"), 1700000000)
        for value in (None, "", "   ", "garbage", "x1700000000", "-1700000000 1"):
            with self.subTest(value=value):
                self.assertEqual(session_start_time(value), 0)

    def test_ttl_matches_the_servers_own_timeout(self):
        self.assertEqual(SESSION_TTL_SECONDS, 90 * 60)

    def test_now_defaults_to_wall_clock(self):
        # No `now` argument: a session stamped with the real current time is live.
        self.assertFalse(is_session_expired(session_string(time.time())))
        self.assertTrue(is_session_expired(session_string(time.time() - 91 * 60)))


class TestNoHardDependency(unittest.TestCase):
    def test_importing_personyze_imports_neither_framework(self):
        # A subprocess, because sibling tests stub these modules in-process.
        code = (
            "import sys, personyze;"
            "assert 'django' not in sys.modules, 'django imported';"
            "assert 'flask' not in sys.modules, 'flask imported';"
            "assert 'requests' not in sys.modules, 'requests imported';"
            "print('clean')"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=PACKAGE_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("clean", result.stdout)


class TestMemoryStore(unittest.TestCase):
    def test_round_trip(self):
        store = MemorySessionStore()
        self.assertIsNone(store.load("1"))
        store.save("1", "sess-1")
        self.assertEqual(store.load("1"), "sess-1")
        store.save("1", "sess-2")
        self.assertEqual(store.load("1"), "sess-2")
        self.assertIsNone(store.load("2"))
        store.clear()
        self.assertIsNone(store.load("1"))

    def test_is_a_session_store(self):
        self.assertIsInstance(MemorySessionStore(), SessionStore)

    def test_abstract_methods_are_enforced(self):
        class Incomplete(SessionStore):
            pass

        with self.assertRaises(TypeError):
            Incomplete()  # type: ignore[abstract]


class TestCookieStore(unittest.TestCase):
    def setUp(self):
        self.cookies = {}
        self.written = []
        self.store = CookieSessionStore(
            self.cookies, lambda name, value: self.written.append((name, value))
        )

    def test_round_trip_through_the_response_cookie(self):
        self.assertIsNone(self.store.load("1"))
        self.store.save("1", "sess-1")
        self.assertEqual(self.written, [("personyze_session_id", "sess-1")])

        # Next request: the browser sends it back.
        self.cookies["personyze_session_id"] = "sess-1"
        self.assertEqual(self.store.load("1"), "sess-1")

    def test_unchanged_value_does_not_rewrite_the_cookie(self):
        self.cookies["personyze_session_id"] = "sess-1"
        self.store.save("1", "sess-1")
        self.assertEqual(self.written, [])
        self.store.save("1", "sess-2")
        self.assertEqual(self.written, [("personyze_session_id", "sess-2")])


class FakeDjangoSession(dict):
    """Django's SessionBase, as far as this SDK is concerned."""

    modified = False


class TestDjangoStore(unittest.TestCase):
    def setUp(self):
        install_stub("django", types.ModuleType("django"), self)

    def test_stores_inside_the_request_session(self):
        request = types.SimpleNamespace(session=FakeDjangoSession())
        store = DjangoSessionStore(request)

        self.assertIsNone(store.load("1"))
        store.save("1", "sess-1")

        self.assertEqual(request.session["personyze_session_id"], "sess-1")
        self.assertTrue(request.session.modified)
        self.assertEqual(store.load("1"), "sess-1")

    def test_accepts_a_session_object_directly(self):
        session = FakeDjangoSession()
        DjangoSessionStore(session).save("1", "s")
        self.assertEqual(session["personyze_session_id"], "s")

    def test_ignores_the_user_id_key_because_the_session_is_the_user(self):
        session = FakeDjangoSession({"personyze_session_id": "sess-1"})
        store = DjangoSessionStore(session)
        self.assertEqual(store.load("anything"), "sess-1")

    def test_unusable_object_is_rejected_loudly(self):
        with self.assertRaises(TypeError):
            DjangoSessionStore(object())

    def test_round_trip_through_a_client(self):
        session = FakeDjangoSession()
        transport = FakeTransport(ok({"session_id": "s1"}), ok({"session_id": "s2"}))
        client = Client(API_KEY, transport=transport, session_store=DjangoSessionStore(session))

        client.decide(5, "doc")
        client.decide(5, "doc")

        self.assertEqual(transport.body(1)["session_id"], "s1")
        self.assertEqual(session["personyze_session_id"], "s2")


class TestFlaskStore(unittest.TestCase):
    def test_explicit_session_needs_no_flask(self):
        session = {}
        store = FlaskSessionStore(session)
        self.assertIsNone(store.load("1"))
        store.save("1", "sess-1")
        self.assertEqual(session, {"personyze_session_id": "sess-1"})
        self.assertEqual(store.load("1"), "sess-1")

    def test_defaults_to_the_request_bound_proxy(self):
        # One store instance serves every request because `flask.session`
        # resolves per request; that is what lets the extension hold one client.
        flask = types.ModuleType("flask")
        flask.session = {}  # type: ignore[attr-defined]
        install_stub("flask", flask, self)

        store = FlaskSessionStore()
        store.save("1", "sess-1")
        self.assertEqual(flask.session["personyze_session_id"], "sess-1")

        flask.session = {"personyze_session_id": "sess-2"}  # "next request"
        self.assertEqual(store.load("1"), "sess-2")

    def test_custom_key_name(self):
        session = {}
        FlaskSessionStore(session, name="pz").save("1", "sess-1")
        self.assertEqual(session, {"pz": "sess-1"})


if __name__ == "__main__":
    unittest.main()
