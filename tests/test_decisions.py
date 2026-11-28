"""The result object — the thing an A/B branch is written against."""

from __future__ import annotations

import unittest

from personyze import Decisions

RESPONSE = {
    "session_id": "sess-1",
    "cache_version": 17,
    "conditions": [{"id": 42}],
    "actions": [{"id": 88, "data": {"data": "<b>hi</b>"}}, {"id": 91}],
    "dismiss_conditions": [],
    "dismiss_actions": [51],
}


class TestDecisions(unittest.TestCase):
    def test_exposes_wire_fields_without_renaming_them(self):
        d = Decisions(RESPONSE)
        self.assertEqual(d.actions, RESPONSE["actions"])
        self.assertEqual(d.conditions, [{"id": 42}])
        self.assertEqual(d.dismiss_actions, [51])
        self.assertEqual(d.dismiss_conditions, [])
        self.assertEqual(d.session_id, "sess-1")
        self.assertEqual(d.cache_version, 17)
        self.assertIs(d.raw, RESPONSE)

    def test_truthy_only_when_there_is_something_to_render(self):
        self.assertTrue(Decisions(RESPONSE))
        self.assertFalse(Decisions.empty())
        self.assertFalse(Decisions({"session_id": "s", "actions": []}))
        # A response that only dismisses is still "nothing to render".
        self.assertFalse(Decisions({"dismiss_actions": [51]}))

    def test_has_is_the_ab_branch(self):
        d = Decisions(RESPONSE)
        self.assertTrue(d.has(88))
        self.assertTrue(d.has(91))
        self.assertFalse(d.has(51))  # dismissed is not shown
        self.assertFalse(Decisions.empty().has(88))

    def test_has_accepts_the_id_as_a_string(self):
        # Ids travel through env vars and config files as strings; a silent False
        # there would read as "this user is in the control arm".
        d = Decisions(RESPONSE)
        self.assertTrue(d.has("88"))
        self.assertTrue(Decisions({"actions": [{"id": "88"}]}).has(88))

    def test_iterates_over_actions(self):
        d = Decisions(RESPONSE)
        self.assertEqual([a["id"] for a in d], [88, 91])
        self.assertEqual(len(d), 2)
        self.assertIn(88, d)
        self.assertNotIn(7, d)

    def test_action_returns_the_entry_with_its_data(self):
        d = Decisions(RESPONSE)
        self.assertEqual(d.action(88)["data"], {"data": "<b>hi</b>"})
        self.assertIsNone(d.action(404))
        self.assertEqual(d.action_ids, (88, 91))
        self.assertEqual(d.condition_ids, (42,))

    def test_tolerates_missing_and_wrong_typed_fields(self):
        # Fail open means we are handed junk sometimes; a result object that
        # raises would defeat the point.
        for raw in ({}, {"actions": None}, {"actions": "nope"}, None):
            d = Decisions(raw)  # type: ignore[arg-type]
            self.assertFalse(d)
            self.assertEqual(d.actions, [])
            self.assertFalse(d.has(1))
            self.assertIsNone(d.session_id)

    def test_repr_is_useful_and_short(self):
        self.assertEqual(
            repr(Decisions(RESPONSE)),
            "Decisions(actions=[88, 91], dismiss_actions=[51])",
        )


if __name__ == "__main__":
    unittest.main()
