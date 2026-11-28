"""SPEC section 9: the golden path, against the real endpoint.

Skipped unless ``PERSONYZE_API_KEY`` is set, because it makes real calls and
writes real events into a real account::

    PERSONYZE_API_KEY=... python3 -m unittest tests.test_conformance_live -v

Optional: ``PERSONYZE_BASE_URL`` (white label), ``PERSONYZE_DOCUMENT``,
``PERSONYZE_USER_ID``, ``PERSONYZE_CONDITION_ID`` (for the verdict check).

Steps 4-11 are the ones that catch regressions; 1-3 mostly catch a broken build.
Step 7 in particular is the only check that sees an unconditional
``new_session: true`` — every other step passes happily while the visitor is
re-bucketed on every request. Steps 9-11 are protocol 2 (64-bit visitor ids) and
need an account that mints 64-bit ids - account 1, the SDK test account, does
since 2026-11-17.
"""

from __future__ import annotations

import json
import os
import time
import unittest
from io import BytesIO
from urllib.parse import quote

from personyze import AuthError, Client, MemorySessionStore, mint_visitor_id
from personyze.transport import default_transport

API_KEY = os.environ.get("PERSONYZE_API_KEY")
BASE_URL = os.environ.get("PERSONYZE_BASE_URL", "https://app.personyze.com")
DOCUMENT = os.environ.get("PERSONYZE_DOCUMENT", "urn:personyze:sdk:conformance")
USER_ID = int(os.environ.get("PERSONYZE_USER_ID", "0")) or (int(time.time()) % 2_000_000_000)
TIMEOUT = float(os.environ.get("PERSONYZE_TIMEOUT", "5"))
INT32_MAX = 2147483647


class Recording:
    """The default transport, keeping every body it sends: what went on the wire."""

    def __init__(self):
        self.inner = default_transport()
        self.bodies = []

    def __call__(self, request):
        if request.body is not None:
            self.bodies.append(json.loads(request.body))
        return self.inner(request)


@unittest.skipUnless(API_KEY, "set PERSONYZE_API_KEY to run the live conformance suite")
class TestGoldenPath(unittest.TestCase):
    def setUp(self):
        self.errors = []
        self.store = MemorySessionStore()
        self.client = Client(
            API_KEY,
            base_url=BASE_URL,
            timeout=float(os.environ.get("PERSONYZE_TIMEOUT", "5")),
            session_store=self.store,
            on_error=self.errors.append,
        )

    def test_1_fresh_user_gets_a_session(self):
        decisions = self.client.decide(USER_ID, DOCUMENT)
        self.assertTrue(decisions.session_id, "no session_id came back")
        self.assertEqual(self.errors, [])

    def test_2_stored_session_persists(self):
        first = self.client.decide(USER_ID, DOCUMENT)
        second = self.client.decide(USER_ID, DOCUMENT)
        self.assertTrue(second.session_id)
        self.assertEqual(self.store.load(str(USER_ID)), second.session_id)
        self.assertNotEqual(first.session_id, "")

    def test_3_report_executed_for_a_returned_action(self):
        decisions = self.client.decide(USER_ID, DOCUMENT)
        if not decisions:
            self.skipTest("account returned no actions for this document")
        self.client.report_executed(USER_ID, decisions.action_ids[0])
        self.assertEqual(self.errors, [])

    def test_4_corrupt_session_recovers_instead_of_raising(self):
        self.store.save(str(USER_ID), "not-a-real-session")
        decisions = self.client.decide(USER_ID, DOCUMENT)
        self.assertTrue(decisions.session_id)
        self.assertNotEqual(decisions.session_id, "not-a-real-session")

    def test_5_bad_key_raises_the_auth_error_type(self):
        bad = Client("0" * 40, base_url=BASE_URL, session_store=MemorySessionStore())
        with self.assertRaises(AuthError):
            bad.decide(USER_ID, DOCUMENT)

    def test_6_unreachable_host_fails_open(self):
        errors = []
        unreachable = Client(
            API_KEY,
            base_url="https://unreachable.invalid",
            timeout=1.0,
            session_store=MemorySessionStore(),
            on_error=errors.append,
        )
        decisions = unreachable.decide(USER_ID, DOCUMENT)
        self.assertFalse(decisions)
        self.assertEqual(len(errors), 1)

    def test_7_three_decides_keep_one_session(self):
        """SPEC step 7 — the check that catches an unconditional ``new_session``.

        Nothing else notices it: every call still succeeds and returns plausible
        decisions while the visitor is silently re-bucketed. Field 3 of the
        session string is the session counter; across three calls it must stay
        put, not climb 1, 2, 3.
        """
        counters = []
        for _ in range(3):
            decisions = self.client.decide(USER_ID, DOCUMENT)
            self.assertTrue(decisions.session_id, "no session_id came back")
            parts = decisions.session_id.split(" ")
            self.assertGreaterEqual(len(parts), 7, "unexpected session string shape")
            counters.append(parts[3])

        self.assertEqual(
            len(set(counters)),
            1,
            "session counter moved {0}: the SDK is opening a new session per "
            "request, which re-buckets the visitor on every call".format(counters),
        )
        self.assertEqual(self.errors, [])

    def test_8_a_visitor_switch_answers_the_new_visitor(self):
        """SPEC step 8 — a browser-scoped store (Flask's, Django's, a cookie) holds
        one session whoever the user is. Sent with a valid session the server
        ignores ``user_id`` and reads the visitor out of the session, so before
        the client dropped another visitor's session, a login was answered as
        the anonymous visitor who browsed before it."""

        class BrowserStore:
            value = None

            def load(self, key):
                return self.value

            def save(self, key, session_id):
                self.value = session_id

        client = Client(API_KEY, base_url=BASE_URL, timeout=float(os.environ.get("PERSONYZE_TIMEOUT", "5")), session_store=BrowserStore(), on_error=self.errors.append)
        first, second = USER_ID, USER_ID + 1
        client.decide(first, DOCUMENT)
        answer = client.decide(second, DOCUMENT)
        self.assertEqual(answer.session_id.split(" ")[1], str(second))
        self.assertEqual(self.errors, [])

    def recorded(self):
        """A fresh client - it has heard no ``id_bits`` - and the bodies it sends."""
        wire = Recording()
        client = Client(API_KEY, base_url=BASE_URL, timeout=TIMEOUT, session_store=MemorySessionStore(), on_error=self.errors.append, transport=wire)
        return client, wire

    def test_9_a_64_bit_visitor_is_kept_exactly(self):
        """SPEC step 9 - a 64-bit id read through a double, or by a 10-digit
        pattern, anywhere on the way, is somebody else by the time it returns."""
        client, wire = self.recorded()
        client.decide(USER_ID, DOCUMENT)  # hears the width the account mints at
        self.assertEqual(client.id_bits, 64, "this account does not mint 64-bit visitor ids")
        guest = client.anonymous_id()
        minted = guest.id
        self.assertGreater(abs(int(minted)), INT32_MAX)
        first = client.decide(guest, DOCUMENT)
        self.assertTrue(wire.bodies[1]["pz_visitor_new"])
        self.assertEqual((first.id_bits, first.pz_visitor_id), (64, minted))
        self.assertEqual(first.session_id.split(" ")[1], minted, "field 1 is the id, exactly")
        second = client.decide(guest, DOCUMENT)
        self.assertEqual(wire.bodies[2]["pz_visitor_id"], minted)
        self.assertNotIn("pz_visitor_new", wire.bodies[2])
        parts = second.session_id.split(" ")
        self.assertEqual((parts[1], parts[3]), (minted, "1"), "the same visitor, the same session")
        self.assertEqual((second.pz_visitor_id, guest.id), (minted, minted))
        self.assertEqual(self.errors, [])

    def test_10_a_new_32_bit_id_is_upgraded_and_adopted(self):
        """SPEC step 10 - the port must adopt the answer's id together with its
        session, or its next request sends the old id beside the new session and
        is a new visitor."""
        client, wire = self.recorded()
        guest = client.anonymous_id()
        minted = guest.id
        self.assertLessEqual(int(minted), INT32_MAX, "a fresh client mints 32 bits")
        first = client.decide(guest, DOCUMENT)
        self.assertEqual((wire.bodies[0]["pz_visitor_id"], wire.bodies[0]["pz_visitor_new"]), (minted, True))
        adopted = first.pz_visitor_id
        self.assertIsNotNone(adopted)
        self.assertGreater(abs(int(adopted)), INT32_MAX, "minted again at 64 bits")
        self.assertEqual(guest.id, adopted)
        self.assertEqual(first.session_id.split(" ")[1], adopted)
        second = client.decide(guest, DOCUMENT)
        sent = wire.bodies[1]
        self.assertEqual((sent["pz_visitor_id"], sent["session_id"]), (adopted, first.session_id))
        self.assertNotIn("pz_visitor_new", sent)
        self.assertNotIn("new_session", sent)
        parts = second.session_id.split(" ")
        self.assertEqual((parts[1], parts[3]), (adopted, "1"), "the session goes on")
        self.assertEqual(self.errors, [])

    def test_11_the_tags_64_bit_visitor_is_continued(self):
        """SPEC step 11 - the tag's 19-digit uid goes as pz_visitor_id, the visit
        is logged under it, and handoff.uid is the same text: not a visitor
        minted beside it."""
        from personyze.contrib.wsgi import PersonyzeWSGI

        uid = mint_visitor_id(64)
        while len(uid.lstrip("-")) != 19:
            uid = mint_visitor_id(64)
        client, wire = self.recorded()
        seen = {}

        def app(environ, start_response):
            seen["page"] = environ["personyze"].page
            start_response("200 OK", [("Content-Type", "text/html; charset=utf-8")])
            return [b"<!doctype html><html><head><title>SDK conformance</title></head><body><p>step 11</p></body></html>"]

        environ = {
            "REQUEST_METHOD": "GET",
            "PATH_INFO": "/python-sdk-conformance-11",
            "QUERY_STRING": "",
            "SERVER_NAME": "sdk-conformance.example",
            "SERVER_PORT": "443",
            "HTTP_HOST": "sdk-conformance.example",
            "wsgi.url_scheme": "https",
            "wsgi.input": BytesIO(b""),
            "REMOTE_ADDR": "203.0.113.5",
            "HTTP_ACCEPT": "text/html",
            "HTTP_USER_AGENT": "personyze-python conformance",
            "HTTP_COOKIE": "stat_track_u_id=" + quote("uid={0}&st=1".format(uid), safe=""),
        }
        b"".join(PersonyzeWSGI(app, client=client, tracker=True)(environ, lambda status, headers, exc_info=None: None))
        sent = [b for b in wire.bodies if "handoff" in b][0]
        self.assertEqual(sent["pz_visitor_id"], uid)
        self.assertNotIn("user_id", sent)
        page = seen["page"]
        self.assertFalse(page.failed, page.error)
        self.assertEqual(page.pz_visitor_id, uid)
        self.assertEqual(page.session_id.split(" ")[1], uid, "the visit is logged under the tag's visitor")
        self.assertEqual(page.raw["handoff"]["uid"], uid, "handoff.uid is the same text")
        self.assertEqual(self.errors, [])

    def test_verdict(self):
        condition_id = os.environ.get("PERSONYZE_CONDITION_ID")
        if not condition_id:
            self.skipTest("set PERSONYZE_CONDITION_ID to check the verdict endpoint")
        verdict = self.client.verdict(condition_id)
        self.assertIn("has_winner", verdict)


if __name__ == "__main__":
    unittest.main()
