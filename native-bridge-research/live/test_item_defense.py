"""Checks for the defense block the value catalog writes (armour, damage, resistances)."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import build_value_catalog as catalog


class DefenseOfTests(unittest.TestCase):
    """The mapping from a Stats row's fields to the catalog's `defense` block."""

    def test_an_armour_row_keeps_both_armour_values(self):
        block = catalog.defense_of(
            {"Armor Defense Value": "90", "Magic Armor Value": "15"}
        )
        self.assertEqual(block, {"armor": 90, "magic_armor": 15})

    def test_a_row_without_defense_fields_gets_an_empty_block(self):
        self.assertEqual(catalog.defense_of({"Value": "5"}), {})

    def test_resistances_keep_only_the_non_zero_entries(self):
        block = catalog.defense_of({"Fire": "20", "Air": "0", "Poison": "-10"})
        self.assertEqual(block, {"resistances": {"fire": 20, "poison": -10}})

    def test_consumables_reach_the_same_keys_with_their_own_spelling(self):
        block = catalog.defense_of({"Armor": "40", "MagicArmor": "40"})
        self.assertEqual(block, {"armor": 40, "magic_armor": 40})

    def test_the_equipment_spelling_wins_when_both_are_present(self):
        block = catalog.defense_of({"Armor Defense Value": "90", "Armor": "40"})
        self.assertEqual(block["armor"], 90)

    def test_resistance_effects_on_consumables_land_in_the_same_map(self):
        block = catalog.defense_of({"FireResistance": "30", "WaterResistance": "0"})
        self.assertEqual(block, {"resistances": {"fire": 30}})

    def test_reflection_is_parsed_into_percent_type_and_source(self):
        block = catalog.defense_of({"Reflection": "10::Air:melee"})
        self.assertEqual(
            block["reflection"],
            {"percent": 10, "damage_type": "Air", "source": "melee"},
        )

    def test_a_plain_number_in_the_reflection_field_still_reads(self):
        block = catalog.defense_of({"Reflection": "10"})
        self.assertEqual(block["reflection"], {"percent": 10})

    def test_damage_type_is_kept_as_text(self):
        block = catalog.defense_of({"Damage Type": "Fire", "Damage": "0"})
        self.assertEqual(block, {"damage": 0, "damage_type": "Fire"})


class ShippedCatalogTests(unittest.TestCase):
    """The catalog next to this test is the one the panel reads."""

    @classmethod
    def setUpClass(cls):
        cls.document = json.loads((HERE / "item-values.json").read_text(encoding="utf-8"))
        cls.items = {row["stats_id"]: row for row in cls.document["items"]}

    def test_every_item_carries_a_defense_block(self):
        self.assertTrue(
            all(isinstance(row.get("defense"), dict) for row in self.items.values())
        )

    def test_a_plate_chest_carries_its_two_base_values(self):
        block = self.items["ARM_Heavy_UpperBody"]["defense"]
        self.assertEqual(block.get("armor"), 90)
        self.assertEqual(block.get("magic_armor"), 15)

    def test_both_shield_block_values_and_unique_overrides_are_visible(self):
        self.assertEqual(self.items["WPN_Shield"]["defense"].get("blocking"), 0)
        self.assertEqual(
            self.items["WPN_UNIQUE_ARX_TheOneShield"]["defense"].get("blocking"), 20
        )

    def test_a_weapon_reports_the_percentage_it_is_built_from(self):
        block = self.items["WPN_Sword_1H"]["defense"]
        self.assertEqual(block.get("damage"), 0)
        self.assertEqual(block.get("damage_from_base"), 67)
        self.assertEqual(block.get("damage_type"), "Physical")

    def test_a_consumable_reports_the_armour_it_grants(self):
        block = self.items["CON_Potion_PhysicalArmor_Boost_Medium_A"]["defense"]
        self.assertEqual(block.get("armor"), 50)

    def test_items_with_defense_carry_a_null_level_scaled_value(self):
        with_block = [row for row in self.items.values() if row["defense"]]
        self.assertTrue(with_block)
        self.assertTrue(all(row.get("defense_scaled") is None for row in with_block))
        self.assertTrue(
            all("defense_scaled" not in row for row in self.items.values() if not row["defense"])
        )

    def test_the_catalog_states_the_level_scaled_value_is_not_computable(self):
        scaling = self.document["defense"]["level_scaling"]
        self.assertIs(scaling["computable"], False)
        self.assertTrue(scaling["reason"])
        self.assertTrue(scaling["evidence"])

    def test_no_allowed_query_is_claimed_to_return_a_defense_value(self):
        runtime = self.document["defense"]["runtime"]
        self.assertEqual(runtime["allowed_queries_returning_defense"], [])
        self.assertIn("ItemGetLevel", runtime["declared_queries_not_allowed"])

    def test_the_reported_armour_shape_is_sorted_and_bounded(self):
        values = self.document["defense"]["base_value_shape"]["distinct_armor_values"]
        self.assertEqual(values, sorted(set(values)))
        self.assertEqual(values[0], 0)
        self.assertLessEqual(values[-1], 100)

    def test_coverage_counts_only_keys_the_items_actually_carry(self):
        coverage = self.document["defense"]["coverage"]
        self.assertIn("Weapon", coverage)
        self.assertNotIn("armor", coverage["Weapon"])
        self.assertIn("blocking", coverage["Shield"])


if __name__ == "__main__":
    unittest.main()
