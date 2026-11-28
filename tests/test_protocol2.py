"""Protocol 2 on the wire (SPEC sections 1 and 3): ``"protocol": 2`` on every
request, your own id as ``user_id`` exactly as before, a guest as
``pz_visitor_id`` text with ``pz_visitor_new`` until an answer names it, the
answer's id adopted together with its session, and ``id_bits`` remembered for
the next guest - against :class:`~tests.support.FakeTracker`, which answers as
the server does."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import unittest
from pathlib import Path

from personyze import AnonymousId, AsyncClient, Client, Decisions, MemorySessionStore, TransportError
from personyze.sessions import server_user_id

from .support import API_KEY, FakeTracker, FakeTransport, RecordingErrors, RoutedTransport, ok, status

NOW = 1_800_000_000
VECTORS = json.loads((Path(__file__).resolve().parent / "visitor_id_vectors.json").read_text(encoding="utf-8"))
VISITOR_FIELDS = ("user_id", "pz_visitor_id", "pz_visitor_new")


def session_of(visitor, start=NOW, counter=1):
    return "{0} {1} 7 {2} {0} 0 491 0".format(int(start), visitor, counter)


def make_client(transport, **kwargs):
    kwargs.setdefault("session_store", MemorySessionStore())
    kwargs.setdefault("on_error", lambda exc: None)
    kwargs.setdefault("wall_clock", lambda: float(NOW))
    return Client(API_KEY, transport=transport, **kwargs)


def tracked(**kwargs):
    """A client in front of a FakeTracker, and the RoutedTransport that records the bodies."""
    tracker = FakeTracker(now=NOW, **kwargs)
    transport = RoutedTransport(decision=tracker)
    return make_client(transport), transport, tracker


def every_call(client, visitor):
    client.decide(visitor, "doc")
    client.report_executed(visitor, 240)
    client.report_engaged(visitor, 240)
    client.report_closed(visitor, 240)
    client.report_purchase(visitor, "SKU-1", action_id=240)
    client.set_profile(visitor, {"plan": "pro"})
    client.track(visitor, [["Product Viewed", "SKU-1"]])


class TestEveryRequest(unittest.TestCase):
    def test_says_protocol_2(self):
        for visitor in (42, "alice@example.com", AnonymousId("612345678")):
            client, transport, _ = tracked()
            every_call(client, visitor)
            self.assertEqual([b["protocol"] for b in transport.bodies()], [2] * 7, visitor)

    def test_your_own_id_goes_as_before_and_never_as_personyzes(self):
        for visitor in (42, "42", "alice@example.com", 2 ** 60, -5):
            client, transport, _ = tracked()
            every_call(client, visitor)
            for body in transport.bodies():
                self.assertEqual(body["user_id"], visitor)
                self.assertNotIn("pz_visitor_id", body)
                self.assertNotIn("pz_visitor_new", body)

    def test_extra_cannot_put_a_second_visitor_beside_the_first(self):
        # Both at once is a 400; a protocol other than 2 too.
        client, transport, _ = tracked()
        client.decide(42, "doc", extra={"pz_visitor_id": "612345678", "protocol": 1})
        client.decide(AnonymousId("612345678"), "doc", extra={"user_id": 42})
        first, second = transport.bodies()
        self.assertEqual((first["protocol"], first["user_id"]), (2, 42))
        self.assertNotIn("pz_visitor_id", first)
        self.assertEqual(second["pz_visitor_id"], "612345678")
        self.assertNotIn("user_id", second)


class TestYourOwnId(unittest.TestCase):
    def test_ownership_by_the_frozen_coercion(self):
        # The sdkV1 vectors: a session whose field 1 is what the server makes of
        # the user_id is that visitor's and is continued; anything else is not.
        for raw, expected in VECTORS["sdkV1"]:
            if expected is None:
                continue
            store = MemorySessionStore()
            store.save(str(raw), session_of(expected))
            client, transport, _ = tracked()
            client = client.with_session_store(store)
            client.decide(raw, "doc")
            self.assertEqual(transport.bodies()[0].get("session_id"), session_of(expected), repr(raw))
            store.save(str(raw), session_of(int(expected) + 1))
            client.decide(raw, "doc")
            self.assertNotIn("session_id", transport.bodies()[1], repr(raw))

    def test_the_answers_visitor_is_not_adopted_for_your_own_id(self):
        client, transport, _ = tracked(mints64=True)
        decisions = client.decide("alice@example.com", "doc")
        self.assertEqual(decisions.pz_visitor_id, str(server_user_id("alice@example.com")))
        client.decide("alice@example.com", "doc")
        self.assertEqual(transport.bodies()[1]["user_id"], "alice@example.com")
        self.assertEqual(transport.bodies()[1]["session_id"], decisions.session_id)


class TestAnonymous(unittest.TestCase):
    def test_new_until_an_answer_names_it(self):
        client, transport, _ = tracked()
        guest = client.anonymous_id()
        self.assertTrue(guest.new)
        client.decide(guest, "doc")
        client.report_executed(guest, 240)
        first, second = transport.bodies()
        self.assertEqual((first["pz_visitor_id"], first["pz_visitor_new"]), (guest.id, True))
        self.assertIsInstance(first["pz_visitor_id"], str)
        self.assertNotIn("user_id", first)
        self.assertNotIn("pz_visitor_new", second)
        self.assertEqual(second["session_id"], session_of(guest.id))
        self.assertFalse(guest.new)

    def test_a_failed_call_names_nothing(self):
        transport = FakeTransport(TransportError("connection failed: refused"), ok({"session_id": session_of(612345678), "pz_visitor_id": "612345678", "id_bits": 32}))
        client = make_client(transport, retries=0)
        guest = AnonymousId("612345678", new=True)
        self.assertTrue(client.decide(guest, "doc").failed)
        self.assertTrue(guest.new)
        client.decide(guest, "doc")
        self.assertTrue(transport.body(1)["pz_visitor_new"], "still new: no answer named it")
        self.assertFalse(guest.new)

    def test_one_you_kept_is_not_new(self):
        client, transport, _ = tracked()
        client.decide(AnonymousId("612345678"), "doc")
        self.assertNotIn("pz_visitor_new", transport.bodies()[0])

    def test_the_answers_id_is_adopted_with_its_session(self):
        # The account mints 64-bit ids, and the client has not heard: it mints
        # at 32 bits, and the server mints the visitor again at 64.
        store = MemorySessionStore()
        tracker = FakeTracker(now=NOW, mints64=True)
        transport = RoutedTransport(decision=tracker)
        client = make_client(transport, session_store=store)
        guest = client.anonymous_id()
        minted = guest.id
        self.assertLessEqual(int(minted), 2147483647)
        decisions = client.decide(guest, "doc")
        adopted = tracker.minted[0]
        self.assertEqual((decisions.pz_visitor_id, decisions.id_bits), (adopted, 64))
        self.assertEqual((guest.id, guest.new), (adopted, False))
        # Saved under the id it names, in the same step.
        self.assertEqual(store.load(adopted), decisions.session_id)
        self.assertIsNone(store.load(minted))
        # The next request sends both, and the session goes on.
        client.report_executed(guest, 240)
        again = transport.bodies()[1]
        self.assertEqual((again["pz_visitor_id"], again["session_id"]), (adopted, session_of(adopted)))
        self.assertNotIn("new_session", again)
        self.assertNotIn("pz_visitor_new", again)
        self.assertEqual(len(tracker.minted), 1)

    def test_a_64_bit_id_minted_where_the_account_mints_them_is_kept(self):
        client, transport, tracker = tracked(mints64=True)
        client.decide(client.anonymous_id(), "doc")  # hears id_bits 64
        guest = client.anonymous_id()
        self.assertGreater(abs(int(guest.id)), 2147483647)
        minted = guest.id
        decisions = client.decide(guest, "doc")
        self.assertEqual(transport.bodies()[1]["pz_visitor_new"], True)
        self.assertEqual((decisions.pz_visitor_id, guest.id), (minted, minted))
        self.assertEqual(decisions.session_id.split(" ")[1], minted, "field 1 exactly")
        self.assertEqual(len(tracker.minted), 1, "only the first guest's 32-bit id was minted again")

    def test_a_new_64_bit_id_is_replaced_where_the_account_does_not_mint(self):
        # Taken back from 64 bits: whatever width the client heard last, the
        # server makes a new 32-bit visitor, and the client takes it.
        client, transport, tracker = tracked(mints64=False, accepts64=True)
        guest = AnonymousId.mint(64)
        client.decide(guest, "doc")
        self.assertEqual(guest.id, tracker.minted[0])
        self.assertLessEqual(int(guest.id), 2147483647)
        self.assertEqual(client.id_bits, 32)

    def test_ownership_at_64_bits_is_exact(self):
        mine, neighbour = "4611686018427387905", "4611686018427387904"
        self.assertEqual(float(mine), float(neighbour), "a double cannot tell them apart")
        store = MemorySessionStore()
        store.save(mine, session_of(mine))
        client, transport, _ = tracked()
        client = client.with_session_store(store)
        client.decide(AnonymousId(mine), "doc")
        self.assertEqual(transport.bodies()[0]["session_id"], session_of(mine), "a 19-digit field 1 read exactly")
        store.save(mine, session_of(neighbour))
        client.decide(AnonymousId(mine), "doc")
        self.assertNotIn("session_id", transport.bodies()[1], "the neighbour's session is no session")
        self.assertTrue(transport.bodies()[1]["new_session"])

    def test_a_browser_scoped_store_switching_to_a_logged_in_visitor(self):
        # One session per browser (a cookie, a framework session): the guest's
        # 64-bit session is not sent for the user who logs in.
        class BrowserStore:
            value = None

            def load(self, key):
                return self.value

            def save(self, key, session_id):
                self.value = session_id

        client, transport, _ = tracked(mints64=True)
        client = client.with_session_store(BrowserStore())
        guest = AnonymousId.mint(64)
        client.decide(guest, "doc")
        answer = client.decide(42, "doc")
        self.assertNotIn("session_id", transport.bodies()[1])
        self.assertEqual(answer.session_id.split(" ")[1], "42")


class TestIdBits(unittest.TestCase):
    def test_remembered_and_shared_with_every_copy(self):
        client, _, _ = tracked(mints64=True)
        self.assertEqual(client.id_bits, 32, "nothing heard yet")
        copy = client.with_session_store(MemorySessionStore())
        copy.decide(42, "doc")
        self.assertEqual((client.id_bits, copy.id_bits), (64, 64))
        wide = int(client.anonymous_id().id)
        self.assertTrue(-(1 << 63) < wide < -(1 << 31) or (1 << 62) <= wide < (1 << 63))

    def test_an_account_taken_back_says_32(self):
        transport = FakeTransport(ok({"session_id": session_of(42), "pz_visitor_id": "42", "id_bits": 64}), ok({"session_id": session_of(42), "pz_visitor_id": "42", "id_bits": 32}))
        client = make_client(transport)
        client.decide(42, "doc")
        self.assertEqual(client.id_bits, 64)
        client.decide(42, "doc")
        self.assertEqual(client.id_bits, 32)
        self.assertLessEqual(int(client.anonymous_id().id), 2147483647)

    def test_a_failed_or_odd_answer_changes_nothing(self):
        client = make_client(FakeTransport(ok({"session_id": session_of(42), "id_bits": 48})))
        client.decide(42, "doc")
        self.assertEqual(client.id_bits, 32)


class TestDecisions(unittest.TestCase):
    def test_the_answers_fields(self):
        d = Decisions({"pz_visitor_id": "-9223372036854775807", "id_bits": 64})
        self.assertEqual((d.pz_visitor_id, d.id_bits), ("-9223372036854775807", 64))
        for odd in ({"pz_visitor_id": "0", "id_bits": True}, {"pz_visitor_id": 1.5, "id_bits": "64"}, {}):
            self.assertEqual((Decisions(odd).pz_visitor_id, Decisions(odd).id_bits), (None, None), odd)


class TestAsync(unittest.TestCase):
    def test_adopts_with_its_session(self):
        store = MemorySessionStore()
        tracker = FakeTracker(now=NOW, mints64=True)
        routed = RoutedTransport(decision=tracker)

        async def transport(request):
            return routed(request)

        client = AsyncClient(API_KEY, transport=transport, session_store=store, on_error=lambda e: None, wall_clock=lambda: float(NOW))

        async def go():
            guest = client.anonymous_id()
            await client.decide(guest, "doc")
            await client.report_executed(guest, 240)
            return guest

        guest = asyncio.run(go())
        first, second = routed.bodies()
        self.assertEqual((first["protocol"], first["pz_visitor_new"]), (2, True))
        self.assertEqual((guest.id, client.id_bits), (tracker.minted[0], 64))
        self.assertEqual((second["pz_visitor_id"], second["session_id"]), (guest.id, session_of(guest.id)))
        self.assertNotIn("pz_visitor_new", second)
        self.assertEqual(store.load(guest.id), session_of(guest.id))


class TestTheFakeServer(unittest.TestCase):
    """FakeTracker answers as tracker_v1.ts does - what every test here leans on."""

    NEW = {"protocol": 2, "pz_visitor_id": "612345678", "pz_visitor_new": True, "new_session": True}

    def test_a_replacement_is_derived_not_drawn(self):
        # The same id sent twice - a retry, two calls before the first answer
        # was saved - is replaced by the same visitor.
        tracker = FakeTracker(mints64=True)
        first = tracker(dict(self.NEW, commands=[["Navigate", "a"]]))
        second = tracker(dict(self.NEW, commands=[["Navigate", "b"]]))
        self.assertEqual(first["pz_visitor_id"], second["pz_visitor_id"])
        self.assertGreater(abs(int(first["pz_visitor_id"])), 2147483647)
        self.assertNotEqual(first["pz_visitor_id"], FakeTracker(mints64=True, server_id=2)(dict(self.NEW, commands=[["Navigate", "a"]]))["pz_visitor_id"])

    def test_a_replaced_visitor_with_no_navigate_logs_nothing(self):
        tracker = FakeTracker(mints64=True)
        answer = tracker(dict(self.NEW, commands=[["action status", 240, "executed"]]))
        self.assertIsNone(answer["session_id"])
        self.assertEqual(tracker.logged, [])
        self.assertGreater(abs(int(answer["pz_visitor_id"])), 2147483647, "the answer still names the visitor")

    def test_a_server_before_protocol_2(self):
        tracker = FakeTracker(protocol=1)
        answer = tracker(dict(self.NEW, commands=[["Navigate", "a"]]))
        self.assertNotIn("pz_visitor_id", answer)
        self.assertNotIn("id_bits", answer)
        self.assertNotEqual(answer["session_id"].split(" ")[1], "612345678", "pz_visitor_id ignored: a visitor of its own")


class TestAServerBeforeProtocol2(unittest.TestCase):
    """SPEC 1, "The server first": an answer with no pz_visitor_id names its visitor in field 1 of its session."""

    def test_field_1_of_the_answers_session_is_adopted(self):
        client, transport, tracker = tracked(protocol=1)
        guest = client.anonymous_id()
        answers = [client.decide(guest, "doc") for _ in range(3)]
        visitor = answers[0].session_id.split(" ")[1]
        self.assertEqual((guest.id, guest.new), (visitor, False))
        for body in transport.bodies()[1:]:
            self.assertEqual((body["pz_visitor_id"], body["session_id"]), (visitor, answers[0].session_id))
            self.assertNotIn("new_session", body)
        self.assertEqual([a.session_id for a in answers], [answers[0].session_id] * 3, "one visitor, one session")
        self.assertEqual(len(tracker.minted), 1)

    def test_a_protocol_2_answer_is_not_second_guessed(self):
        # pz_visitor_id there wins over field 1 (which names the same visitor anyway).
        transport = FakeTransport(ok({"session_id": session_of("612345678"), "pz_visitor_id": "4611686018427387905", "id_bits": 64}))
        guest = AnonymousId("612345678", new=True)
        make_client(transport).decide(guest, "doc")
        self.assertEqual(guest.id, "4611686018427387905")


class TestFieldOneTheServerNeverWrites(unittest.TestCase):
    """SPEC 3: a session string whose field 1 is no visitor id the server writes
    is another visitor's - sent, protocol 2 answers 400 Invalid session_id."""

    def test_is_another_visitors_session(self):
        for field1 in ("01234567890", "12345678901234567890", "9999999999999999999", "0", "-0", "+42", "0042"):
            for visitor in (AnonymousId("1234567890"), 42):
                store = MemorySessionStore()
                store.save(str(visitor), session_of(field1))
                client, transport, _ = tracked()
                client.with_session_store(store).decide(visitor, "doc")
                body = transport.bodies()[0]
                self.assertNotIn("session_id", body, (field1, visitor))
                self.assertTrue(body["new_session"])

    def test_a_value_that_is_no_session_string_is_still_kept(self):
        # Field 0 does not read as a number: left to the expiry rule, as before.
        store = MemorySessionStore()
        store.save("42", "opaque-session-from-a-test-double")
        transport = FakeTransport(ok())
        make_client(transport, session_store=store).decide(42, "doc")
        self.assertEqual(transport.body()["session_id"], "opaque-session-from-a-test-double")


class TestConcurrentCallsForANewGuest(unittest.TestCase):
    """SPEC 1: a port holds its concurrent calls for one new visitor until the
    first is answered - the answer carries the session the others continue."""

    def test_async_calls_wait_for_the_first(self):
        tracker = FakeTracker(now=NOW, mints64=True)
        routed = RoutedTransport(decision=tracker)

        async def transport(request):
            await asyncio.sleep(0.01)
            return routed(request)

        client = AsyncClient(API_KEY, transport=transport, session_store=MemorySessionStore(), on_error=lambda e: None, wall_clock=lambda: float(NOW))

        async def go():
            guest = client.anonymous_id()
            await asyncio.gather(client.decide(guest, "a"), client.decide(guest, "b"), client.report_executed(guest, 240))
            return guest

        guest = asyncio.run(go())
        first, *rest = routed.bodies()
        self.assertTrue(first["pz_visitor_new"])
        for body in rest:
            self.assertNotIn("pz_visitor_new", body)
            self.assertEqual((body["pz_visitor_id"], body["session_id"]), (guest.id, session_of(guest.id)))
        self.assertEqual(len(set(tracker.minted)), 1)

    def test_threads_wait_for_the_first(self):
        tracker = FakeTracker(now=NOW, mints64=True)
        routed = RoutedTransport(decision=tracker)
        entered, release = threading.Event(), threading.Event()
        calls = []

        def transport(request):
            calls.append(request)
            if not entered.is_set():
                entered.set()
                release.wait(2)
            return routed(request)

        client = make_client(transport)
        guest = client.anonymous_id()
        first = threading.Thread(target=client.decide, args=(guest, "a"))
        first.start()
        entered.wait(2)
        second = threading.Thread(target=client.decide, args=(guest, "b"))
        second.start()
        time.sleep(0.05)
        self.assertEqual(len(calls), 1, "the second call waits for the first")
        release.set()
        first.join(2)
        second.join(2)
        later = routed.bodies()[1]
        self.assertNotIn("pz_visitor_new", later)
        self.assertEqual((later["pz_visitor_id"], later["session_id"]), (guest.id, session_of(guest.id)))


class TestEventsOfAReplacedVisitor(unittest.TestCase):
    """SPEC 1: a request with no Navigate whose visitor the server replaced -
    another pz_visitor_id, and no session - logged nothing, though answered 200.
    Not counted as sent: reported to on_error."""

    def setUp(self):
        from personyze import EventsNotLoggedError

        self.error_type = EventsNotLoggedError
        self.errors = RecordingErrors()
        self.tracker = FakeTracker(now=NOW, mints64=True)
        self.transport = RoutedTransport(decision=self.tracker)

    def test_reported_and_the_visitor_still_adopted(self):
        client = make_client(self.transport, on_error=self.errors)
        guest = client.anonymous_id()
        result = client.track(guest, [["Product Viewed", "SKU-1"]])
        self.assertTrue(result.failed)
        self.assertIsInstance(result.error, self.error_type)
        self.assertEqual(self.errors.operations, ["track"])
        self.assertIs(self.errors.errors[0].user_id, guest)
        self.assertIn("Navigate", str(result.error))
        self.assertEqual(result.error.commands, [["Product Viewed", "SKU-1"]])
        self.assertEqual(guest.id, self.tracker.minted[0], "named all the same")
        # The next Navigate begins the new visitor's session.
        self.assertFalse(client.decide(guest, "doc").failed)
        body = self.transport.bodies()[1]
        self.assertEqual(body["pz_visitor_id"], guest.id)
        self.assertNotIn("pz_visitor_new", body)
        self.assertTrue(body["new_session"])
        self.assertEqual(len(self.errors.errors), 1)

    def test_every_event_helper(self):
        for call in (
            lambda c, g: c.report_executed(g, 240),
            lambda c, g: c.report_purchase(g, "SKU-1", action_id=240),
            lambda c, g: c.set_profile(g, {"plan": "pro"}),
        ):
            errors = RecordingErrors()
            client = make_client(RoutedTransport(decision=FakeTracker(now=NOW, mints64=True)), on_error=errors)
            self.assertIsInstance(call(client, client.anonymous_id()).error, self.error_type)
            self.assertEqual(len(errors.errors), 1)

    def test_not_for_a_navigate_or_a_visitor_kept(self):
        client = make_client(self.transport, on_error=self.errors)
        client.decide(client.anonymous_id(), "doc")  # replaced, but a Navigate: logged, with a session
        client.track(AnonymousId("612345678"), [["Product Viewed", "SKU-1"]])  # kept
        client.track(42, [["Product Viewed", "SKU-1"]])
        self.assertEqual(self.errors.errors, [])

    def test_async(self):
        async def transport(request):
            return self.transport(request)

        client = AsyncClient(API_KEY, transport=transport, session_store=MemorySessionStore(), on_error=self.errors, wall_clock=lambda: float(NOW))

        async def go():
            return await client.report_executed(client.anonymous_id(), 240)

        self.assertIsInstance(asyncio.run(go()).error, self.error_type)
        self.assertEqual(self.errors.operations, ["report_executed"])


class TestOneBudget(unittest.TestCase):
    """The README: ``timeout`` covers the whole call. A call held for a new
    guest's first answer spends that wait out of its own budget (the confirm
    review of P7: up to twice the timeout)."""

    TIMEOUT = 0.4

    def test_threads(self):
        entered = threading.Event()
        budgets = []

        def transport(request):
            budgets.append(request.timeout)
            if len(budgets) == 1:
                entered.set()
                time.sleep(0.3)
            return status(503, "down")  # no answer names the id: the second still holds

        client = make_client(transport, timeout=self.TIMEOUT, retries=0)
        guest = client.anonymous_id()
        first = threading.Thread(target=client.decide, args=(guest, "a"))
        first.start()
        entered.wait(2)
        client.decide(guest, "b")
        first.join(2)
        self.assertEqual(len(budgets), 2)
        self.assertLess(budgets[1], self.TIMEOUT - 0.2, budgets)

    def test_coroutines(self):
        budgets = []

        async def transport(request):
            budgets.append(request.timeout)
            if len(budgets) == 1:
                await asyncio.sleep(0.3)
            return status(503, "down")

        client = AsyncClient(API_KEY, transport=transport, session_store=MemorySessionStore(), on_error=lambda e: None, wall_clock=lambda: float(NOW), timeout=self.TIMEOUT, retries=0)

        async def go():
            guest = client.anonymous_id()
            await asyncio.gather(client.decide(guest, "a"), client.decide(guest, "b"))

        asyncio.run(go())
        self.assertEqual(len(budgets), 2)
        self.assertLess(budgets[1], self.TIMEOUT - 0.2, budgets)


class TestTheBodyIsOneSnapshot(unittest.TestCase):
    def test_an_answer_landing_mid_build_cannot_split_the_id_from_its_flag(self):
        # Read apart, an answer adopted on another thread between the two reads
        # sent the old id without pz_visitor_new.
        class Racing(AnonymousId):
            @property
            def id(self):
                seen = AnonymousId.id.fget(self)
                self._named("4611686018427387905")
                return seen

        guest = Racing("612345678", new=True)
        body = make_client(FakeTransport(ok()))._body(guest, None, [], {}, None, None)
        self.assertEqual((body["pz_visitor_id"], body.get("pz_visitor_new")), ("612345678", True))


class TestAReplacedVisitorsNavigate(unittest.TestCase):
    def test_is_not_reported_as_events_not_logged(self):
        # The rule is for a request with no Navigate (SPEC 1); one with a
        # Navigate answered without a session is something else.
        errors = RecordingErrors()
        transport = FakeTransport(ok({"session_id": None, "pz_visitor_id": "4611686018427387905", "id_bits": 64}))
        result = make_client(transport, on_error=errors).decide(AnonymousId("612345678", new=True), "doc")
        self.assertFalse(result.failed)
        self.assertEqual(errors.errors, [])


if __name__ == "__main__":
    unittest.main()
