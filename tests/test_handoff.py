"""Handing the visit to the tag (SPEC 10.1) - no network. Ported from the Node
SDK's test/tracker.test.js: the tag's cookies, which session goes on, the
``_S_T_SSR`` script and the snippet cache.
"""

from __future__ import annotations

import asyncio
import threading
import time
import unittest
from urllib.parse import quote

from personyze.errors import TransportError
from personyze.handoff import (
    SnippetCache,
    TagIdentity,
    choose_session,
    into_head,
    plain_ip,
    ssr_data,
    ssr_js,
    ssr_script,
    tag_identity,
)
from personyze import AnonymousId
from personyze.sessions import server_user_id

NOW = int(time.time())


def cookies(**values):
    """The tag's cookies as a framework hands them out: decoded once."""
    return lambda name: values.get(name)


class TestTagIdentity(unittest.TestCase):
    def test_the_tags_visitor_and_live_session(self):
        identity = tag_identity(
            cookies(
                stat_track_u_id="uid=987654321&st=4&ls={0}&hs=1".format(NOW - 86400),
                _stat_track_s_id="_si={0}&_sid=123&_la=456&_bh=7".format(NOW - 600),
            )
        )
        self.assertEqual(identity, TagIdentity("987654321", "{0} 987654321 1 4 {1} 0 7 1".format(NOW - 600, NOW - 86400)))

    def test_each_part_is_encoded_again(self):
        identity = tag_identity(
            cookies(stat_track_u_id="uid=12&st=2", _stat_track_s_id="_si={0}&_bh={1}".format(NOW, quote("3,4")))
        )
        self.assertEqual(identity.session, "{0} 12 1 2 {0} 0 3,4 0".format(NOW))

    def test_no_visitor(self):
        # 20 digits, or past signed 64 bits, is no visitor id; nor is 0 or -2^63.
        for value in (None, "", "uid=", "uid=0", "uid=-0", "uid=abc", "uid=1.5", "uid=1e9", "uid=12345678901234567890", "uid=9223372036854775808", "uid=-9223372036854775808", "uid=%D9%A1%D9%A2", "st=4"):
            self.assertEqual(tag_identity(cookies(stat_track_u_id=value)), TagIdentity(), value)

    def test_a_64_bit_visitor_is_read_exactly(self):
        # The tag mints 64-bit visitors where the account does. Read as ten
        # digits at most, this visitor was dropped, and the integration minted
        # one of its own beside it - one person split in two (SPEC 10.1).
        for uid in ("12345678901", "6917529027641081857", "9223372036854775807", "-9223372036854775807", "-4611686018427387905"):
            identity = tag_identity(
                cookies(stat_track_u_id="uid={0}&st=2&ls={1}".format(uid, NOW - 60), _stat_track_s_id="_si={0}&_bh=3".format(NOW - 30))
            )
            self.assertEqual(identity, TagIdentity(uid, "{0} {1} 1 2 {2} 0 3 0".format(NOW - 30, uid, NOW - 60)), uid)
        # Written as the server writes it: no leading zeros, no '+'.
        self.assertEqual(tag_identity(cookies(stat_track_u_id="uid=000612345678")).uid, "612345678")

    def test_a_visitor_without_a_session(self):
        self.assertEqual(tag_identity(cookies(stat_track_u_id="uid=-5")), TagIdentity("-5", None))
        self.assertEqual(tag_identity(cookies(stat_track_u_id="uid=5", _stat_track_s_id="_si=junk")), TagIdentity("5", None))


class TestChooseSession(unittest.TestCase):
    MINE = "{0} 42 7 2 {0} 0 3 1".format(NOW - 60)
    TAG = TagIdentity("42", "{0} 42 1 3 {0} 0 3 1".format(NOW - 120))
    OLD = NOW - 3 * 3600

    def test_ours_if_it_is_this_visitors_and_alive(self):
        self.assertEqual(choose_session(self.MINE, 42, self.TAG), self.MINE)
        self.assertEqual(choose_session(self.MINE, "42", None), self.MINE)

    def test_the_tags_when_ours_is_over(self):
        expired = "{0} 42 7 2 {0} 0 3 1".format(self.OLD)
        self.assertEqual(choose_session(expired, 42, self.TAG), self.TAG.session)
        self.assertEqual(choose_session(None, 42, self.TAG), self.TAG.session)

    def test_ours_expired_when_the_tag_has_none_either(self):
        expired = "{0} 42 7 2 {0} 0 3 1".format(self.OLD)
        self.assertEqual(choose_session(expired, 42, TagIdentity("42", None)), expired)

    def test_another_visitors_session_is_no_session(self):
        theirs = "{0} 99 7 2 {0} 0 3 1".format(NOW - 60)
        self.assertIsNone(choose_session(theirs, 42, None))
        self.assertEqual(choose_session(theirs, 42, self.TAG), self.TAG.session)
        self.assertIsNone(choose_session(theirs, 42, TagIdentity("43", "{0} 43 1 1 {0} 0 3 1".format(NOW))))

    def test_a_string_id_is_compared_as_the_server_hashes_it(self):
        # The Node port compares text, so a non-numeric id never kept its session.
        user = "alice@example.com"
        session = "{0} {1} 7 1 {0} 0 3 1".format(NOW - 60, server_user_id(user))
        self.assertEqual(choose_session(session, user, None), session)

    def test_no_user_no_session(self):
        self.assertIsNone(choose_session(self.MINE, None, self.TAG))

    def test_a_64_bit_visitor_by_its_exact_id(self):
        # Two ids a double cannot tell apart are two visitors.
        uid, neighbour = "4611686018427387905", "4611686018427387904"
        self.assertEqual(float(uid), float(neighbour))
        mine = "{0} {1} 7 2 {0} 0 3 1".format(NOW - 60, uid)
        tag = TagIdentity(uid, "{0} {1} 1 3 {0} 0 3 1".format(NOW - 120, uid))
        self.assertEqual(choose_session(mine, AnonymousId(uid), tag), mine)
        self.assertIsNone(choose_session(mine, AnonymousId(neighbour), None))
        self.assertEqual(choose_session(None, AnonymousId(uid), tag), tag.session)
        self.assertIsNone(choose_session(None, AnonymousId(neighbour), tag))
        # The tag's id is Personyze's: as your own id (a user_id) it is hashed
        # to 32 bits and names somebody else.
        self.assertIsNone(choose_session(None, uid, tag))

    def test_a_field_1_the_server_never_writes_is_another_visitors(self):
        # Protocol 2 answers 400 Invalid session_id for it (SPEC 3).
        for field1 in ("042", "+42", "0"):
            stored = "{0} {1} 7 2 {0} 0 3 1".format(NOW - 60, field1)
            self.assertIsNone(choose_session(stored, 42, None), field1)
            self.assertEqual(choose_session(stored, 42, self.TAG), self.TAG.session, field1)


HANDOFF = {"js": "_S_T.log_visit(9, 4242, {}, 0, null, [[4242,88,90]]);", "sr": 1, "uid": 4242, "st": 1, "ls": NOW, "si": NOW, "now": NOW, "bh": "3", "hs": 0}


class TestSsr(unittest.TestCase):
    def test_the_script(self):
        script = ssr_script(HANDOFF)
        self.assertTrue(script.startswith('<script>window._S_T_SSR={"v":1,"sr":1,'), script[:60])
        self.assertIn("window._S_T_SSR.run=function(){\n_S_T.log_visit(9, 4242", script)
        self.assertTrue(script.endswith("\n};</script>"))

    def test_data_fields_url_and_nav(self):
        self.assertEqual(list(ssr_data(HANDOFF)), ["v", "sr", "uid", "st", "ls", "si", "now", "bh", "hs"])
        self.assertEqual(ssr_data(HANDOFF, url="/a", nav=7000)["url"], "/a")
        self.assertEqual(ssr_data(HANDOFF, nav=7000)["nav"], 7000)
        self.assertNotIn("nav", ssr_data(HANDOFF, nav=0))

    def test_nothing_in_the_handoff_can_close_its_script_early(self):
        handoff = dict(HANDOFF, js='_S_T.log_visit(9, 1, {"html":"<b>x</b></script><script>alert(1)</script><!--"});', bh="</script>")
        script = ssr_script(handoff)
        self.assertEqual(script.lower().count("</script"), 1, "only its own closing tag")
        self.assertIn("<\\/script><script>alert(1)<\\/script><\\!--", script)
        self.assertIn('"bh":"\\u003C/script>"', ssr_js(handoff))
        self.assertIn("<\\/SCRIPT", ssr_js(dict(HANDOFF, js="'</SCRIPT>'")))


class TestIntoHead(unittest.TestCase):
    def test_at_the_very_start_of_head(self):
        self.assertEqual(into_head('<html><head lang="x"><title>T</title></head></html>', "<i>"), '<html><head lang="x"><i><title>T</title></head></html>')
        self.assertEqual(into_head("<html><body><header>h</header></body></html>", "<i>"), "<html><i><body><header>h</header></body></html>")
        self.assertEqual(into_head("<p>bare</p>", "<i>"), "<i><p>bare</p>")
        self.assertEqual(into_head("<HTML LANG=en><HEAD>", "<i>"), "<HTML LANG=en><HEAD><i>")


class TestPlainIp(unittest.TestCase):
    def test_ipv4_mapped_becomes_plain(self):
        self.assertEqual(plain_ip("::ffff:127.0.0.1"), "127.0.0.1")
        self.assertEqual(plain_ip("::FFFF:10.1.2.3"), "10.1.2.3")
        self.assertEqual(plain_ip("::ffff:abcd"), "::ffff:abcd")
        self.assertEqual(plain_ip("2001:db8::1"), "2001:db8::1")
        self.assertEqual(plain_ip("1.2.3.4"), "1.2.3.4")


class FakeTrackerCode:
    def __init__(self, fail=False, delay=0.0):
        self.calls = 0
        self.fail = fail
        self.delay = delay
        self.lock = threading.Lock()

    def tracker_code(self):
        with self.lock:
            self.calls += 1
        time.sleep(self.delay)
        if self.fail:
            raise TransportError("down")
        return "<script>tag {0}</script>".format(self.calls)


class FakeAsyncTrackerCode:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    async def tracker_code(self):
        self.calls += 1
        await asyncio.sleep(0.01)
        if self.fail:
            raise TransportError("down")
        return "<script>tag {0}</script>".format(self.calls)


class TestSnippetCache(unittest.TestCase):
    def test_fetched_once_an_hour(self):
        now = [1000.0]
        cache = SnippetCache(clock=lambda: now[0])
        client = FakeTrackerCode()
        self.assertEqual(cache.get(client), "<script>tag 1</script>")
        now[0] += 3599
        self.assertEqual(cache.get(client), "<script>tag 1</script>")
        now[0] += 2
        self.assertEqual(cache.get(client), "<script>tag 2</script>")

    def test_a_failed_fetch_is_not_cached(self):
        cache = SnippetCache()
        client = FakeTrackerCode(fail=True)
        with self.assertRaises(TransportError):
            cache.get(client)
        client.fail = False
        self.assertEqual(cache.get(client), "<script>tag 2</script>")

    def test_threads_share_one_fetch(self):
        cache = SnippetCache()
        client = FakeTrackerCode(delay=0.05)
        results = []
        threads = [threading.Thread(target=lambda: results.append(cache.get(client))) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(client.calls, 1)
        self.assertEqual(results, ["<script>tag 1</script>"] * 8)

    def test_async_shares_one_fetch_and_does_not_cache_a_failure(self):
        cache = SnippetCache()

        async def run():
            failing = FakeAsyncTrackerCode(fail=True)
            outcomes = await asyncio.gather(*(cache.aget(failing) for _ in range(3)), return_exceptions=True)
            working = FakeAsyncTrackerCode()
            codes = await asyncio.gather(*(cache.aget(working) for _ in range(5)))
            return failing.calls, outcomes, working.calls, codes

        failing_calls, outcomes, working_calls, codes = asyncio.run(run())
        self.assertEqual(failing_calls, 1)
        self.assertTrue(all(isinstance(o, TransportError) for o in outcomes))
        self.assertEqual(working_calls, 1)
        self.assertEqual(codes, ["<script>tag 1</script>"] * 5)

    def test_async_on_a_second_loop(self):
        cache = SnippetCache(ttl=0)
        client = FakeAsyncTrackerCode()
        self.assertEqual(asyncio.run(cache.aget(client)), "<script>tag 1</script>")
        self.assertEqual(asyncio.run(cache.aget(client)), "<script>tag 2</script>")


if __name__ == "__main__":
    unittest.main()
