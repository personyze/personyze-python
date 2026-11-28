"""Personyze's visitor id at any width (SPEC sections 1 and 3), against the
server's own expected answers: app-service ``mod_user_id/private/user_id_vectors.json``
(``visitor_id_vectors.json`` here is a copy of the parts this SDK uses)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from personyze import AnonymousId, ConfigurationError, mint_visitor_id, parse_visitor_id, visitor_id_from_bytes, visitor_of
from personyze.sessions import server_user_id

HERE = Path(__file__).resolve().parent
VECTORS = json.loads((HERE / "visitor_id_vectors.json").read_text(encoding="utf-8"))
SOURCE = HERE.parents[2] / "app-service" / "private" / "mod_user_id" / "private" / "user_id_vectors.json"

INT64_MIN = -(1 << 63)


def minted_range(value: int) -> bool:
    """Where a 64-bit id is minted: [-2^63+1, -2^31) or [2^62, 2^63-1]."""
    return INT64_MIN < value < -(1 << 31) or (1 << 62) <= value < (1 << 63)


class Bytes:
    """A deterministic random_bytes(n): hands out the given byte strings in turn."""

    def __init__(self, *chunks: bytes) -> None:
        self.chunks = list(chunks)
        self.asked = []

    def __call__(self, n: int) -> bytes:
        self.asked.append(n)
        return self.chunks.pop(0)


class TestTheVectorsAreTheServers(unittest.TestCase):
    @unittest.skipUnless(SOURCE.is_file(), "not in the repository: the copy is all there is")
    def test_the_copy_is_current(self):
        source = json.loads(SOURCE.read_text(encoding="utf-8"))
        for section in ("parse", "from", "fromBytes", "sdkV1"):
            self.assertEqual(VECTORS[section], source[section], section)


class TestFromBytes(unittest.TestCase):
    def test_the_servers_vectors(self):
        for hex_bytes, expected in VECTORS["fromBytes"]:
            self.assertEqual(visitor_id_from_bytes(bytes.fromhex(hex_bytes)), expected, hex_bytes)

    def test_eight_bytes_only(self):
        for wrong in (b"", b"\x40" * 7, b"\x40" * 9):
            with self.assertRaises(ValueError):
                visitor_id_from_bytes(wrong)


class TestMint(unittest.TestCase):
    def test_64_bits_draws_again_until_the_bytes_name_an_id(self):
        # The vectors' own bytes, in turn: the first three name no id.
        rng = Bytes(*(bytes.fromhex(h) for h in ("0000000000000000", "FFFFFFFF80000000", "8000000000000000", "EAE6730296F73CB1")))
        self.assertEqual(mint_visitor_id(64, rng), "-1520401369231049551")
        self.assertEqual(rng.asked, [8, 8, 8, 8])

    def test_32_bits_above_the_reserved_range(self):
        # 31 random bits; below 500,000,000 (the server's range) drawn again.
        rng = Bytes(bytes.fromhex("1DCD64FF"), bytes.fromhex("9DCD6500"))
        self.assertEqual(mint_visitor_id(32, rng), "500000000")
        self.assertEqual(rng.asked, [4, 4])
        self.assertEqual(mint_visitor_id(32, Bytes(bytes.fromhex("FFFFFFFF"))), "2147483647")

    def test_the_csprng(self):
        narrow = [int(mint_visitor_id()) for _ in range(2000)]
        self.assertTrue(all(500_000_000 <= v <= 2147483647 for v in narrow))
        wide = [int(mint_visitor_id(64)) for _ in range(2000)]
        self.assertTrue(all(minted_range(v) for v in wide))
        self.assertTrue(any(v < 0 for v in wide) and any(v > 0 for v in wide))
        self.assertEqual(len(set(wide)), len(wide))

    def test_only_32_or_64(self):
        with self.assertRaises(ValueError):
            mint_visitor_id(48)


class TestParse(unittest.TestCase):
    def test_the_servers_vectors_for_text(self):
        # parse_visitor_id() reads an input as the server's userIdFrom() does.
        for text, expected in VECTORS["from"]:
            if isinstance(text, str):
                self.assertEqual(parse_visitor_id(text), expected, repr(text))
        # And the canonical form - the server's parseUserId() - comes back as it is.
        for text, expected in VECTORS["parse"]:
            if expected is not None:
                self.assertEqual(parse_visitor_id(text), text)

    def test_numbers(self):
        # A Python int is exact at any size, so it is taken where a JavaScript
        # number past 2^53 is not; a float never is.
        for number, expected in VECTORS["from"]:
            if isinstance(number, int) and abs(number) < 1 << 53:
                self.assertEqual(parse_visitor_id(number), expected, number)
        self.assertEqual(parse_visitor_id(9223372036854775807), "9223372036854775807")
        for no_id in (1.5, 4.611686018427388e18, True, None, 0, 1 << 63, INT64_MIN, b"42"):
            self.assertIsNone(parse_visitor_id(no_id), repr(no_id))


class TestSdkV1(unittest.TestCase):
    def test_server_user_id_is_the_frozen_version_1_coercion(self):
        # What the server makes of a `user_id` - the same in both protocols.
        for raw, expected in VECTORS["sdkV1"]:
            got = server_user_id(raw)
            self.assertEqual(None if got is None else str(got), expected, repr(raw))


class TestAnonymousId(unittest.TestCase):
    def test_kept_as_its_canonical_text(self):
        self.assertEqual(AnonymousId(" +0042 ").id, "42")
        self.assertEqual(AnonymousId(-9223372036854775807).id, "-9223372036854775807")
        self.assertEqual(str(AnonymousId("6917529027641081857")), "6917529027641081857")
        self.assertFalse(AnonymousId("42").new, "one you kept is not new")
        self.assertTrue(AnonymousId("42", new=True).new)
        self.assertEqual(repr(AnonymousId("42", new=True)), "AnonymousId('42', new=True)")

    def test_no_id_is_refused(self):
        for no_id in ("", "0", "abc", "1e3", "12.5", "9223372036854775808", 1.5, None, True):
            with self.assertRaises(ConfigurationError):
                AnonymousId(no_id)

    def test_what_1_0_code_did_with_an_int_id(self):
        # A guest's visitor.user_id was an int in 1.0: compared, converted.
        guest = AnonymousId("612345678")
        self.assertEqual(guest, AnonymousId("0612345678"))
        self.assertEqual(guest, 612345678)
        self.assertEqual(guest, "612345678")
        self.assertNotEqual(guest, 612345679)
        self.assertNotEqual(guest, "someone")
        self.assertEqual(int(guest), 612345678)
        # Its id's canonical text only - loose text names nothing here - and an
        # int only within 32 bits: past them an int is your own id, which the
        # server hashes to another visitor.
        self.assertNotEqual(guest, " +0612345678 ")
        wide = AnonymousId("4611686018427387905")
        self.assertEqual(wide, "4611686018427387905")
        self.assertNotEqual(wide, 4611686018427387905)
        self.assertEqual(AnonymousId("-2147483648"), -2147483648)
        # Mutable - an answer may change its id - so not hashable: key by .id.
        with self.assertRaises(TypeError):
            hash(guest)

    def test_pickled_and_copied_with_its_flag(self):
        # As 1.0's int was: Django's setUpTestData, caches, task queues.
        import copy
        import pickle

        for guest in (AnonymousId("4611686018427387905", new=True), AnonymousId("612345678")):
            for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
                back = pickle.loads(pickle.dumps(guest, protocol))
                self.assertEqual((back.id, back.new), (guest.id, guest.new), protocol)
            for copied in (copy.deepcopy(guest), copy.copy(guest)):
                self.assertEqual((copied.id, copied.new), (guest.id, guest.new))
                self.assertIsNot(copied._lock, guest._lock, "a hold is the object's own")

    def test_mint(self):
        guest = AnonymousId.mint(64, Bytes(bytes.fromhex("4000000000000001")))
        self.assertEqual((guest.id, guest.new), ("4611686018427387905", True))

    def test_visitor_of(self):
        # An AnonymousId is its own id, exactly; anything else is your own id, coerced.
        self.assertEqual(visitor_of(AnonymousId("4611686018427387905")), 4611686018427387905)
        self.assertEqual(visitor_of("4611686018427387905"), server_user_id("4611686018427387905"))
        self.assertNotEqual(visitor_of("4611686018427387905"), 4611686018427387905)
        self.assertEqual(visitor_of(42), 42)
        self.assertIsNone(visitor_of(None))


if __name__ == "__main__":
    unittest.main()
