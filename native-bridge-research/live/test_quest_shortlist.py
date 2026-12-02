"""Checks for the quest shortlist: S2 comes from quest-items.json, with a name fallback."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import build_value_catalog as catalog


def item(stats_id, *, template_name=None, inventory_tab="Misc", unique=False,
         object_category=None, value=0):
    """The fields the tier rules read, and nothing else."""
    return {
        "stats_id": stats_id,
        "template_name": template_name,
        "inventory_tab": inventory_tab,
        "unique": unique,
        "object_category": object_category,
        "value": value,
        "tiers": [],
    }


def s2_test(shortlist):
    rules = {rule["id"]: rule["test"] for rule in catalog.tier_rules({}, shortlist)}
    return rules["S2-quest-and-puzzle"]


class ShippedShortlistTests(unittest.TestCase):
    def setUp(self):
        self.shortlist = catalog.load_quest_shortlist()

    def test_the_shipped_shortlist_is_loaded(self):
        self.assertTrue(self.shortlist["available"])
        self.assertEqual(len(self.shortlist["ids"]), 182)
        counts = self.shortlist["source_counts"]
        self.assertEqual(counts["records"], 341)
        self.assertEqual(counts["old_weak_signal_union"], 193)
        self.assertEqual(counts["recommended_quest_set"], 182)
        self.assertEqual(counts["dropped_from_old_set"], 29)
        self.assertEqual(counts["added_to_old_set"], 18)

    def test_a_journal_named_item_is_in_the_set_with_its_verdict(self):
        self.assertIn("ARM_Belt", self.shortlist["ids"])
        self.assertEqual(self.shortlist["verdicts"]["ARM_Belt"], "journal-equipment")

    def test_a_scripted_gift_stays_out_of_the_set(self):
        self.assertNotIn("CON_Drink_Bottle_Beer_A", self.shortlist["ids"])

    def test_a_missing_file_leaves_an_empty_set(self):
        shortlist = catalog.load_quest_shortlist(HERE / "no-such-quest-items.json")
        self.assertFalse(shortlist["available"])
        self.assertEqual(shortlist["ids"], set())


class QuestTierRuleTests(unittest.TestCase):
    def setUp(self):
        self.shortlist = catalog.load_quest_shortlist()
        self.s2 = s2_test(self.shortlist)

    def test_a_listed_item_needs_no_name_prefix(self):
        self.assertFalse("ARM_Belt".startswith(catalog.QUEST_PREFIXES))
        self.assertTrue(self.s2(item("ARM_Belt", inventory_tab="Equipment")))

    def test_an_unlisted_quest_prefixed_item_falls_back(self):
        self.assertNotIn("QUEST_SomeNewItem", self.shortlist["ids"])
        self.assertTrue(self.s2(item("QUEST_SomeNewItem")))

    def test_an_unlisted_puzzle_prefixed_item_falls_back(self):
        self.assertNotIn("PUZ_AnotherRiddle", self.shortlist["ids"])
        self.assertTrue(self.s2(item("PUZ_AnotherRiddle")))

    def test_an_unlisted_template_name_prefix_falls_back(self):
        self.assertTrue(self.s2(item("WEIRD_InternalName", template_name="QUEST_OldStyle")))

    def test_an_unlisted_keys_tab_item_falls_back(self):
        self.assertTrue(self.s2(item("UnlistedLatch", inventory_tab="Keys")))

    def test_an_unlisted_ordinary_item_is_not_marked(self):
        for stats_id in ("LOOT_Feather_A", "CON_Drink_Bottle_Beer_A"):
            self.assertNotIn(stats_id, self.shortlist["ids"])
            with self.subTest(stats_id=stats_id):
                self.assertFalse(self.s2(item(stats_id)))

    def test_a_dropped_item_loses_its_mark(self):
        raw = json.loads(catalog.QUEST_SHORTLIST_FILE.read_text(encoding="utf-8"))
        dropped = [row["stats_id"] for row in raw.get("dropped") or []]
        self.assertEqual(len(dropped), 29)
        self.assertFalse(set(dropped) & self.shortlist["ids"])
        for stats_id in dropped:
            with self.subTest(stats_id=stats_id):
                self.assertFalse(self.s2(item(stats_id)))


class TierMarkingTests(unittest.TestCase):
    def test_a_listed_item_that_also_has_the_prefix_gets_one_tier(self):
        shortlist = catalog.load_quest_shortlist()
        items = [item("QUEST_RC_DW_VC_HelplessEgg")]
        self.assertIn("QUEST_RC_DW_VC_HelplessEgg", shortlist["ids"])
        catalog.mark_tiers(items, catalog.tier_rules({}, shortlist))
        self.assertEqual(items[0]["tiers"].count("S2-quest-and-puzzle"), 1)

    def test_marking_is_stable_across_tiers(self):
        shortlist = catalog.load_quest_shortlist()
        items = [item("LOOT_Feather_A", inventory_tab="Ingredient", value=1)]
        catalog.mark_tiers(items, catalog.tier_rules({}, shortlist))
        self.assertIn("S1-named-collectibles", items[0]["tiers"])
        self.assertIn("S10-ingredient", items[0]["tiers"])
        self.assertNotIn("S2-quest-and-puzzle", items[0]["tiers"])


if __name__ == "__main__":
    unittest.main()
