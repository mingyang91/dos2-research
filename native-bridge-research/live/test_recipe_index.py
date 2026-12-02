"""Checks for the recipe lookup: both directions, category names kept verbatim."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import nearby_items
import player_view
import recipe_index


def recipe(name, objects, results, station=None, category="Potions"):
    return {
        "name": name, "recipe_category": category, "crafting_station": station,
        "crafting_station_name_zh": station,
        "objects": [{"slot": index + 1, "type": kind, "object": identifier, "name_zh": label}
                    for index, (kind, identifier, label) in enumerate(objects)],
        "results": [{"slot": index + 1, "stats": identifier, "amount": 1, "name_zh": label}
                    for index, (identifier, label) in enumerate(results)],
    }


def catalog():
    return {"recipes": [
        recipe("air_arrow", [("Object", "LOOT_Essence_Air_A", "气之本源"),
                             ("Object", "GRN_Arrow", "箭簇")],
               [("OBJ_SteamArrow", "蒸汽箭")]),
        recipe("poison_dart", [("Object", "BOOK_Paper_Sheet_A", "纸张"),
                               ("Category", "AnyWaterSource", "Any Water Source"),
                               ("Object", "CON_Herb_Mushroom_C", "毒蝇伞")],
               [("SCROLL_PoisonDart", "毒镖卷轴")]),
        recipe("grind_bone", [("Object", "LOOT_Bone", "骨粉"),
                              ("Object", "TOOL_Mortar", "研钵")],
               [("LOOT_Bone", "骨粉（研钵）")], station="研钵"),
    ]}


class IndexTests(unittest.TestCase):
    def setUp(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "recipes.json"
            path.write_text(json.dumps(catalog()), encoding="utf-8")
            self.index = recipe_index.load(path)

    def test_an_item_that_is_a_material_lists_what_it_makes(self):
        answer = recipe_index.for_item(self.index, "LOOT_Essence_Air_A")
        self.assertEqual(answer["as_material"], ["气之本源 + 箭簇 → 蒸汽箭"])
        self.assertEqual(answer["material_total"], 1)
        self.assertEqual(answer["result_total"], 0)

    def test_an_item_that_is_a_result_lists_how_it_is_made(self):
        answer = recipe_index.for_item(self.index, "OBJ_SteamArrow")
        self.assertEqual(answer["as_result"], ["气之本源 + 箭簇 → 蒸汽箭"])
        self.assertEqual(answer["as_material"], [])

    def test_a_category_ingredient_is_shown_by_its_own_name(self):
        answer = recipe_index.for_item(self.index, "CON_Herb_Mushroom_C")
        self.assertIn("Any Water Source", answer["as_material"][0])

    def test_a_station_is_named_when_the_recipe_needs_one(self):
        answer = recipe_index.for_item(self.index, "LOOT_Bone")
        self.assertIn("（研钵）", answer["as_result"][0])

    def test_an_item_in_no_recipe_answers_nothing(self):
        self.assertIsNone(recipe_index.for_item(self.index, "NOT_IN_ANY_RECIPE"))

    def test_the_shipped_catalog_loads_and_knows_a_real_recipe(self):
        shipped = recipe_index.load()
        self.assertGreater(len(shipped["recipes"]), 500)
        answer = recipe_index.for_item(shipped, "CON_Herb_Augmentor_A")
        self.assertIsNotNone(answer)
        self.assertTrue(answer["as_material"])


class PayloadTests(unittest.TestCase):
    def test_rows_carry_their_formulas(self):
        rows = [{"stats_id": "LOOT_Essence_Air_A"}, {"stats_id": "NOT_IN_ANY_RECIPE"}]
        index = {"recipes": [], "by_object": {"LOOT_Essence_Air_A": [
            {"ingredients": [{"name": "气之本源"}, {"name": "箭簇"}],
             "results": [{"name": "蒸汽箭", "id": "OBJ_SteamArrow"}], "station": None}]},
            "by_result": {}}
        hits = nearby_items.attach_recipes(rows, index)
        self.assertEqual(hits, 1)
        self.assertTrue(rows[0]["craftable"])
        self.assertEqual(rows[0]["recipes"]["as_material"], ["气之本源 + 箭簇 → 蒸汽箭"])
        self.assertNotIn("recipes", rows[1])


class ViewTests(unittest.TestCase):
    def test_the_view_passes_formulas_through(self):
        row = {"guid": "ABC", "name": "气之本源", "distance": 5.2, "within_radius": True,
               "craftable": True,
               "recipes": {"as_material": ["气之本源 + 箭簇 → 蒸汽箭"], "material_total": 3,
                           "result_total": 0}}
        view = player_view.PlayerPresenter.__dict__["_nearby_item_row"](None, row)
        self.assertTrue(view["craftable"])
        self.assertEqual(view["recipes"]["as_material"], ["气之本源 + 箭簇 → 蒸汽箭"])
        self.assertEqual(view["recipes"]["material_total"], 3)

    def test_an_item_without_formulas_reads_as_not_craftable(self):
        row = {"guid": "ABC", "name": "苹果", "distance": 5.2, "within_radius": True}
        view = player_view.PlayerPresenter.__dict__["_nearby_item_row"](None, row)
        self.assertFalse(view["craftable"])
        self.assertEqual(view["recipes"], {})


if __name__ == "__main__":
    unittest.main()
