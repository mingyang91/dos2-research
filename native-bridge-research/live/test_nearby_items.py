"""Offline checks for the nearby-item publisher: value marking, containers, corpses."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import nearby_items


def value_catalog():
    """A hand-built stand-in for item-values.json with the tiers these tests need."""
    return {
        "items": {
            "LOOT_Essence_Air_A": {
                "stats_id": "LOOT_Essence_Air_A", "name_zh": "气之本源", "name_kind": "localized",
                "type": "Object", "value": 30, "min_level": 2, "inventory_tab": "Ingredient",
                "object_category": "IngredientEarly", "unique": False,
                "tiers": ["S1-named-collectibles", "S10-ingredient"],
            },
            "QUEST_PhoenixEggStone": {
                "stats_id": "QUEST_PhoenixEggStone", "name_zh": None, "name_kind": "type",
                "type": "Object", "value": 2500, "min_level": 5, "inventory_tab": "Misc",
                "object_category": None, "unique": False, "tiers": ["S2-quest-and-puzzle"],
            },
            "ARM_UNIQUE_AntiqueSpecialBelt": {
                "stats_id": "ARM_UNIQUE_AntiqueSpecialBelt", "name_zh": "远古腰带",
                "name_kind": "localized", "type": "Armor", "value": 3700, "min_level": 16,
                "inventory_tab": "Equipment", "object_category": "Belt", "unique": True,
                "tiers": ["S4-unique-gear", "S6-value-1000"],
            },
            "LOOT_Gems_Diamond": {
                "stats_id": "LOOT_Gems_Diamond", "name_zh": "钻石", "name_kind": "localized",
                "type": "Object", "value": 800, "min_level": 12, "inventory_tab": "Misc",
                "object_category": "Precious", "unique": False,
                "tiers": ["S5-precious", "S7-value-500"],
            },
            "GEN_Grenade": {
                "stats_id": "GEN_Grenade", "name_zh": "手雷", "name_kind": "localized",
                "type": "Object", "value": 900, "min_level": 10, "inventory_tab": "Misc",
                "object_category": None, "unique": False, "tiers": ["S7-value-500"],
            },
            "Gen_WaypointShrine": {
                "stats_id": "Gen_WaypointShrine", "name_zh": "传送神龛", "name_kind": "localized",
                "type": "Object", "value": 0, "min_level": None, "inventory_tab": None,
                "object_category": None, "unique": False, "tiers": [],
            },
            "Gen_Book": {
                "stats_id": "Gen_Book", "name_zh": "书", "name_kind": "localized",
                "type": "Object", "value": 1, "min_level": None, "inventory_tab": "Auto",
                "object_category": None, "unique": False, "tiers": [],
            },
            "FUR_Chest_Strong": {
                "stats_id": "FUR_Chest_Strong", "name_zh": "箱子", "name_kind": "localized",
                "type": "Object", "value": 0, "min_level": 1, "inventory_tab": None,
                "object_category": None, "unique": False, "tiers": [],
            },
            "CONT_Backpack_A": {
                "stats_id": "CONT_Backpack_A", "name_zh": "背包", "name_kind": "localized",
                "type": "Object", "value": 20, "min_level": 1, "inventory_tab": None,
                "object_category": "Junk", "unique": False, "tiers": [],
            },
            "FOOD_Apple": {
                "stats_id": "FOOD_Apple", "name_zh": "苹果", "name_kind": "localized",
                "type": "Potion", "value": 2, "min_level": 1, "inventory_tab": "Consumable",
                "object_category": "Food", "unique": False, "tiers": [],
            },
            "WPN_RC_UNIQUE_DjinnsScimitar": {
                "stats_id": "WPN_RC_UNIQUE_DjinnsScimitar", "name_zh": None, "name_kind": "type",
                "type": "Weapon", "value": 150, "min_level": 16, "inventory_tab": "Equipment",
                "object_category": None, "unique": True,
                "tiers": ["S4-unique-gear", "S9-value-100"],
            },
            "CON_Herb_Augmentor_A": {
                "stats_id": "CON_Herb_Augmentor_A", "name_zh": "接骨木花",
                "name_kind": "localized", "type": "Potion", "value": 30, "min_level": 8,
                "inventory_tab": "Ingredient", "object_category": "IngredientMid",
                "unique": False, "gatherable": True, "gather_kind": "herb", "tiers": [],
            },
            "CON_Herb_Mushroom_A": {
                "stats_id": "CON_Herb_Mushroom_A", "name_zh": "小面包菇",
                "name_kind": "localized", "type": "Potion", "value": 30, "min_level": 1,
                "inventory_tab": "Ingredient", "object_category": "IngredientEarly",
                "unique": False, "gatherable": True, "gather_kind": "mushroom", "tiers": [],
            },
            "FOOD_FishA": {
                "stats_id": "FOOD_FishA", "name_zh": "鲱鱼", "name_kind": "localized",
                "type": "Potion", "value": 1, "min_level": None,
                "inventory_tab": "Consumable", "object_category": "Fish",
                "unique": False, "gatherable": True, "gather_kind": "fish", "tiers": [],
            },
            "CON_Potion_Empty_A": {
                "stats_id": "CON_Potion_Empty_A", "name_zh": "空药瓶",
                "name_kind": "localized", "type": "Potion", "value": 10, "min_level": 1,
                "inventory_tab": "Ingredient", "object_category": "IngredientEarly",
                "unique": False, "gatherable": False, "gather_kind": None, "tiers": [],
            },
        },
        "template_index": {
            "f3456c37-e06c-447a-8be8-3c90cc63b4f9": "LOOT_Essence_Air_A",
        },
        "game_version": "test",
    }


NAMES = {"items": {}, "item_stats": {}, "item_templates": {}}
HOST = (0.0, 0.0, 0.0)


def item_row(guid, stats_id, *, level="RC_Main", translate=(0.0, 0.0, 0.0),
             parent=None, inventory=None, template=None, amount=1):
    attributes = {"Stats": stats_id, "Parent": parent, "Amount": amount}
    if inventory is not None:
        attributes["Inventory"] = inventory
    return {"guid": guid, "handle": f"h-{guid}", "stats_id": stats_id, "template_id": template,
            "translate": list(translate), "level": level, "attributes": attributes,
            "inventory_of_this_item": inventory}


def character_row(guid, handle, *, level="RC_Main", translate=(0.0, 0.0, 0.0)):
    return {"guid": guid, "handle": handle, "template_id": guid, "translate": list(translate),
            "level": level, "stats_flags": {}}


def catalog(*, items=(), characters=(), inventories=None):
    return {"candidates": {
        "world_item_metadata_candidates": list(items),
        "non_party_character_candidates_for_death_queries": list(characters),
        "party_characters": [],
        "inventory_parent_by_handle": dict(inventories or {}),
    }}


def units_for(doc, *, host=HOST, host_level="RC_Main", value_catalog_doc=None):
    units, counts = nearby_items.save_units(doc, host_level)
    prepared, skipped = nearby_items.rank_units(
        [unit for unit in units if unit["kind"] != "corpse"],
        host, catalog=value_catalog_doc or value_catalog(), names=NAMES)
    corpses, _ = nearby_items.rank_units(
        [unit for unit in units if unit["kind"] == "corpse"],
        host, catalog=value_catalog_doc or value_catalog(), names=NAMES)
    return prepared, corpses, counts, skipped


class ValueLookupTests(unittest.TestCase):
    def setUp(self):
        self.catalog = value_catalog()

    def test_stats_id_is_the_primary_key(self):
        row = nearby_items.value_row(self.catalog, "LOOT_Essence_Air_A", None)
        self.assertEqual((row["name_zh"], row["value"]), ("气之本源", 30))

    def test_template_guid_falls_back_to_its_stats_id(self):
        row = nearby_items.value_row(self.catalog, None, "F3456C37-E06C-447A-8BE8-3C90CC63B4F9")
        self.assertEqual(row["stats_id"], "LOOT_Essence_Air_A")

    def test_unknown_item_has_no_row(self):
        self.assertIsNone(nearby_items.value_row(self.catalog, "NOT_A_STAT", "no-such-template"))

    def test_default_high_value_set_is_s1_s2_s4_s5(self):
        for stats_id in ("LOOT_Essence_Air_A", "QUEST_PhoenixEggStone",
                         "ARM_UNIQUE_AntiqueSpecialBelt", "LOOT_Gems_Diamond"):
            with self.subTest(stats_id=stats_id):
                _, marked = nearby_items.tiers_of(self.catalog["items"][stats_id])
                self.assertTrue(marked, f"{stats_id} should be marked high value")
        # Price alone never makes an item high value, and neither does being an
        # ingredient: the report showed both cases would bury the named items.
        for stats_id in ("GEN_Grenade", "FOOD_Apple"):
            with self.subTest(stats_id=stats_id):
                _, marked = nearby_items.tiers_of(self.catalog["items"][stats_id])
                self.assertFalse(marked)

    def test_tier_label_prefers_the_named_collectible_tier(self):
        _, marked = nearby_items.tiers_of(self.catalog["items"]["LOOT_Essence_Air_A"])
        self.assertEqual(nearby_items.tier_label(marked), "点名类别")
        _, marked = nearby_items.tiers_of(self.catalog["items"]["ARM_UNIQUE_AntiqueSpecialBelt"])
        self.assertEqual(nearby_items.tier_label(marked), "唯一装备")
        self.assertEqual(nearby_items.tier_label([]), "")

    def test_missing_catalog_row_is_not_a_crash(self):
        self.assertEqual(nearby_items.tiers_of(None), ([], []))


class NameTests(unittest.TestCase):
    def setUp(self):
        self.catalog = value_catalog()

    def name(self, stats_id, template=None, guid="guid-1"):
        row = nearby_items.value_row(self.catalog, stats_id, template)
        return nearby_items.item_name(row, NAMES, stats_id=stats_id, template_id=template, guid=guid)

    def test_localized_name_is_used_as_is(self):
        self.assertEqual(self.name("LOOT_Essence_Air_A"), ("气之本源", "localized"))

    def test_type_name_carries_the_minimum_level(self):
        self.assertEqual(self.name("QUEST_PhoenixEggStone"), ("物品 · 5 级", "type"))
        self.assertEqual(self.name("WPN_RC_UNIQUE_DjinnsScimitar"), ("武器 · 16 级", "type"))

    def test_unknown_item_says_so_instead_of_inventing_a_name(self):
        self.assertEqual(self.name("NOT_A_STAT"), (nearby_items.UNIDENTIFIED_NAME, "unknown"))

    def test_reader_name_map_is_a_fallback(self):
        names = {"items": {}, "item_stats": {"NOT_A_STAT": "皮普"}, "item_templates": {}}
        row = nearby_items.value_row(self.catalog, "NOT_A_STAT", None)
        self.assertEqual(nearby_items.item_name(row, names, stats_id="NOT_A_STAT",
                                                template_id=None, guid="guid-1"),
                         ("皮普", "localized"))


class GroundUnitTests(unittest.TestCase):
    def test_only_the_host_level_is_kept(self):
        doc = catalog(items=[item_row("g1", "FOOD_Apple"),
                             item_row("g2", "FOOD_Apple", level="ARX_Main"),
                             item_row("g3", "FOOD_Apple", level=None)])
        prepared, _, counts, _ = units_for(doc)
        self.assertEqual([entry["guid"] for entry in prepared], ["g1"])
        self.assertEqual(counts["loose"], 1)

    def test_carried_items_are_not_ground_items(self):
        # Parent points at somebody's inventory, so this is in a bag or a pocket.
        doc = catalog(items=[item_row("g1", "FOOD_Apple", parent="inv-character")],
                      inventories={"inv-character": "h-somebody"})
        prepared, corpses, counts, _ = units_for(doc)
        self.assertEqual((prepared, corpses, counts["loose"]), ([], [], 0))

    def test_scenery_is_dropped_and_counted(self):
        doc = catalog(items=[item_row("apple", "FOOD_Apple", translate=(5.0, 0.0, 0.0)),
                             item_row("shrine", "Gen_WaypointShrine", translate=(1.0, 0.0, 0.0))])
        prepared, _, _, skipped = units_for(doc)
        self.assertEqual([entry["guid"] for entry in prepared], ["apple"])
        self.assertEqual(skipped["scenery"], 1)

    def test_unidentifiable_props_are_dropped_but_a_container_is_not(self):
        doc = catalog(items=[
            item_row("prop", None, translate=(2.0, 0.0, 0.0)),
            item_row("bare-chest", None, translate=(3.0, 0.0, 0.0), inventory="inv-chest"),
        ])
        prepared, _, _, skipped = units_for(doc)
        self.assertEqual([entry["guid"] for entry in prepared], ["bare-chest"])
        self.assertEqual(skipped["unidentified"], 1)


class ContainerUnitTests(unittest.TestCase):
    def test_container_contents_hang_off_the_container(self):
        doc = catalog(
            items=[item_row("chest", "FUR_Chest_Strong", translate=(3.0, 0.0, 0.0), inventory="inv-1"),
                   item_row("letter", "FOOD_Apple", parent="inv-1", level=None, translate=(3.0, 0.0, 0.0))],
            inventories={"inv-1": "h-chest"})
        prepared, _, counts, _ = units_for(doc)
        by_guid = {entry["guid"]: entry for entry in prepared}
        self.assertTrue(by_guid["chest"]["container"])
        self.assertEqual([item["guid"] for item in by_guid["chest"]["items"]], ["letter"])
        self.assertEqual(counts["container_items"], 1)

    def test_a_bag_inside_a_chest_is_opened_too(self):
        doc = catalog(
            items=[item_row("chest", "FUR_Chest_Strong", translate=(3.0, 0.0, 0.0), inventory="inv-chest"),
                   item_row("bag", "CONT_Backpack_A", parent="inv-chest", level=None, inventory="inv-bag"),
                   item_row("gem", "LOOT_Gems_Diamond", parent="inv-bag", level=None)],
            inventories={"inv-chest": "h-chest", "inv-bag": "h-bag"})
        prepared, _, counts, _ = units_for(doc)
        chest = prepared[0]
        depths = {item["guid"]: item["depth"] for item in chest["items"]}
        self.assertEqual(depths, {"bag": 0, "gem": 1})
        self.assertEqual(counts["unopened_containers"], 0)

    def test_nesting_stops_at_the_depth_limit_and_says_so(self):
        items = [item_row("chest", "FUR_Chest_Strong", translate=(3.0, 0.0, 0.0), inventory="inv-0")]
        inventories = {"inv-0": "h-chest"}
        for depth in range(1, 5):
            items.append(item_row(f"bag{depth}", "CONT_Backpack_A", parent=f"inv-{depth - 1}",
                                  level=None, inventory=f"inv-{depth}"))
            inventories[f"inv-{depth}"] = f"h-bag{depth}"
        items.append(item_row("deep-gem", "LOOT_Gems_Diamond", parent="inv-4", level=None))
        doc = catalog(items=items, inventories=inventories)
        units, counts = nearby_items.save_units(doc, "RC_Main")
        seen = {entry["row"]["guid"]: entry["depth"] for entry in units[0]["items"]}
        self.assertEqual(max(seen.values()), nearby_items.CONTAINER_DEPTH_LIMIT - 1)
        self.assertNotIn("deep-gem", seen)
        self.assertEqual(counts["unopened_containers"], 1)


class CorpseUnitTests(unittest.TestCase):
    def corpse_catalog(self):
        return catalog(
            items=[item_row("sword", "WPN_RC_UNIQUE_DjinnsScimitar", parent="inv-corpse", level=None),
                   item_row("apple", "FOOD_Apple", parent="inv-corpse", level=None)],
            characters=[character_row("corpse-1", "h-corpse", translate=(6.0, 0.0, 0.0)),
                        character_row("body-without-level", "h-null", level=None,
                                      translate=(7.0, 0.0, 0.0)),
                        character_row("empty-body", "h-empty", translate=(4.0, 0.0, 0.0)),
                        character_row("body-without-position", "h-nopos", translate=())],
            inventories={"inv-corpse": "h-corpse", "inv-empty": "h-empty"})

    def test_a_character_with_items_becomes_a_corpse_candidate(self):
        _, corpses, counts, _ = units_for(self.corpse_catalog())
        self.assertIn("corpse-1", [entry["guid"] for entry in corpses])
        entry = next(item for item in corpses if item["guid"] == "corpse-1")
        self.assertEqual(entry["kind"], "corpse")
        self.assertEqual(entry["item_total"], 2)
        self.assertEqual(counts["characters_with_items"], 1)

    def test_a_body_that_lost_its_level_is_still_a_candidate(self):
        # 54 of the 58 characters the running game called dead on 2026-11-28 had
        # `Level: null` in the save.  A level filter throws all of them away
        # before the death query, which is what the panel was showing.
        _, corpses, counts, _ = units_for(self.corpse_catalog())
        self.assertIn("body-without-level", [entry["guid"] for entry in corpses])
        self.assertEqual(counts["characters_without_level"], 1)
        self.assertEqual(counts["characters_on_level"], 2)

    def test_a_body_without_a_position_is_skipped(self):
        _, corpses, _, _ = units_for(self.corpse_catalog())
        self.assertNotIn("body-without-position", [entry["guid"] for entry in corpses])

    def test_an_empty_body_stays_a_candidate_with_no_items(self):
        # Whether it holds anything is the game's answer now, so the save's empty
        # inventory must not remove the body from the pool.
        _, corpses, _, _ = units_for(self.corpse_catalog())
        entry = next(item for item in corpses if item["guid"] == "empty-body")
        self.assertEqual(entry["item_total"], 0)

    def test_the_corpse_item_is_the_best_of_its_contents(self):
        _, corpses, _, _ = units_for(self.corpse_catalog())
        entry = next(item for item in corpses if item["guid"] == "corpse-1")
        self.assertTrue(entry["high_value"])
        self.assertEqual([item["guid"] for item in entry["items"]], ["sword", "apple"])

    def test_only_a_confirmed_and_measurable_corpse_becomes_loot(self):
        _, corpses, _, _ = units_for(self.corpse_catalog())
        entry = next(item for item in corpses if item["guid"] == "corpse-1")
        self.assertEqual(nearby_items.lootable_corpses([entry], {"corpse-1"}, {"corpse-1": 6.0}),
                         [entry])
        self.assertEqual(nearby_items.lootable_corpses([entry], set(), {"corpse-1": 6.0}), [])
        self.assertEqual(nearby_items.lootable_corpses([entry], {"corpse-1"}, {}), [])


class FakeGame:
    """Stands in for the observer socket: inventories, container flags, Stats ids."""

    def __init__(self, *, inventories=None, containers=(), stats=None, fail=()):
        self.inventories = dict(inventories or {})
        self.containers = set(containers)
        self.stats = dict(stats or {})
        self.fail = set(fail)
        self.calls = []

    def __call__(self, info, command, **fields):
        self.calls.append((command, dict(fields)))
        if command == "inventory_view":
            guid = fields.get("guid")
            if guid in self.fail:
                return {"ok": True, "available": False, "complete": False,
                        "error": "object unavailable"}
            return {"ok": True, "available": True, "complete": True,
                    "data": {"inventory_present": True,
                             "item_ids": list(self.inventories.get(guid, []))}}
        if command != "read_batch":
            raise AssertionError(f"unexpected command {command}")
        results = []
        for query in fields.get("queries") or []:
            name, guid = query["name"], query["inputs"][0]
            if name == "ItemIsContainer":
                results.append({"name": name, "valid": True,
                                "value": 1 if guid in self.containers else 0})
            elif name == "GetStatString":
                value = self.stats.get(guid)
                results.append({"name": name, "valid": value is not None, "value": value or ""})
            else:
                raise AssertionError(f"unexpected query {name}")
        return {"ok": True, "results": results}


class RuntimeCorpseTests(unittest.TestCase):
    """The corpse's contents come from the running game; the save is the fallback."""

    def setUp(self):
        self.original = nearby_items.controller.observer_rpc
        self.addCleanup(setattr, nearby_items.controller, "observer_rpc", self.original)

    def use(self, fake):
        nearby_items.controller.observer_rpc = fake
        return fake

    def corpse(self, *, save_items=("sword",)):
        doc = catalog(
            items=[item_row("sword", "WPN_RC_UNIQUE_DjinnsScimitar", parent="inv-corpse", level=None),
                   item_row("apple", "FOOD_Apple", parent="inv-corpse", level=None)],
            characters=[character_row("corpse-1", "h-corpse", translate=(6.0, 0.0, 0.0))],
            inventories={"inv-corpse": "h-corpse"})
        # only the requested save items belong to the corpse
        doc["candidates"]["world_item_metadata_candidates"] = [
            row for row in doc["candidates"]["world_item_metadata_candidates"]
            if row["guid"] in save_items]
        units, _ = nearby_items.save_units(doc, "RC_Main")
        prepared, _ = nearby_items.rank_units(units, HOST, catalog=value_catalog(), names=NAMES)
        return prepared[0], nearby_items.items_by_guid(doc)

    def test_the_game_says_what_the_body_holds_now(self):
        entry, index = self.corpse()
        self.use(FakeGame(inventories={"corpse-1": ["sword", "apple"]},
                                 stats={"apple": "FOOD_Apple"}))
        source = nearby_items.read_corpse_items(None, entry, "1", "1",
                                                value_catalog(), NAMES, index)
        self.assertEqual(source, "game")
        self.assertEqual(entry["items_source"], "game")
        self.assertEqual(entry["item_total"], 2)
        self.assertEqual(sorted(item["guid"] for item in entry["items"]), ["apple", "sword"])

    def test_an_item_the_save_never_saw_is_named_by_the_game(self):
        entry, index = self.corpse(save_items=())
        self.use(FakeGame(inventories={"corpse-1": ["new-item"]},
                                 stats={"new-item": "LOOT_Gems_Diamond"}))
        nearby_items.read_corpse_items(None, entry, "1", "1",
                                       value_catalog(), NAMES, index)
        self.assertEqual(entry["item_total"], 1)
        self.assertEqual(entry["items"][0]["name"], "钻石")

    def test_an_item_the_game_cannot_name_stays_unidentified(self):
        entry, index = self.corpse(save_items=())
        self.use(FakeGame(inventories={"corpse-1": ["mystery"]}))
        nearby_items.read_corpse_items(None, entry, "1", "1",
                                       value_catalog(), NAMES, index)
        self.assertEqual(entry["items"][0]["name"], nearby_items.UNIDENTIFIED_NAME)

    def test_a_failed_read_falls_back_to_the_saved_inventory(self):
        entry, index = self.corpse()
        self.use(FakeGame(fail={"corpse-1"}))
        source = nearby_items.read_corpse_items(None, entry, "1", "1",
                                                value_catalog(), NAMES, index)
        self.assertEqual(source, "save")
        self.assertEqual(entry["items_source"], "save")
        self.assertEqual(entry["item_total"], 1)
        self.assertEqual(entry["items"][0]["guid"], "sword")

    def test_a_container_inside_the_body_is_opened(self):
        entry, index = self.corpse(save_items=())
        self.use(FakeGame(inventories={"corpse-1": ["bag"], "bag": ["apple"]},
                                 containers={"bag"},
                                 stats={"bag": "CONT_Backpack_A", "apple": "FOOD_Apple"}))
        nearby_items.read_corpse_items(None, entry, "1", "1",
                                       value_catalog(), NAMES, index)
        self.assertEqual([item["name"] for item in entry["items"]], ["背包", "苹果"])

    def test_the_nesting_depth_limit_is_reported(self):
        entry, index = self.corpse(save_items=())
        inventories = {"corpse-1": ["bag-0"]}
        for depth in range(nearby_items.CONTAINER_DEPTH_LIMIT + 1):
            inventories[f"bag-{depth}"] = [f"bag-{depth + 1}"]
        containers = {f"bag-{depth}" for depth in range(nearby_items.CONTAINER_DEPTH_LIMIT + 1)}
        self.use(FakeGame(inventories=inventories, containers=containers))
        nearby_items.read_corpse_items(None, entry, "1", "1",
                                       value_catalog(), NAMES, index)
        self.assertEqual(entry["unopened_containers"], 1)


class RankingTests(unittest.TestCase):
    def test_limit_keeps_the_nearest_units(self):
        doc = catalog(items=[item_row(f"g{index}", "FOOD_Apple", translate=(float(index), 0.0, 0.0))
                             for index in range(1, 11)])
        prepared, _, _, _ = units_for(doc)
        selected, added = nearby_items.select_units(prepared, 3)
        self.assertEqual([entry["guid"] for entry in selected], ["g1", "g2", "g3"])
        self.assertEqual(added, 0)

    def test_a_valuable_unit_beyond_the_limit_is_still_listed(self):
        items = [item_row(f"g{index}", "FOOD_Apple", translate=(float(index), 0.0, 0.0))
                 for index in range(1, 6)]
        items.append(item_row("essence", "LOOT_Essence_Air_A", translate=(900.0, 0.0, 0.0)))
        prepared, _, _, _ = units_for(catalog(items=items))
        selected, added = nearby_items.select_units(prepared, 3)
        self.assertEqual([entry["guid"] for entry in selected], ["g1", "g2", "g3", "essence"])
        self.assertEqual(selected[-1]["own"]["tier_label"], "点名类别")
        self.assertEqual(added, 1)

    def test_a_chest_holding_something_valuable_counts_as_valuable(self):
        doc = catalog(
            items=[item_row(f"g{index}", "FOOD_Apple", translate=(float(index), 0.0, 0.0))
                   for index in range(1, 6)]
                  + [item_row("chest", "FUR_Chest_Strong", translate=(900.0, 0.0, 0.0), inventory="inv-1"),
                     item_row("belt", "ARM_UNIQUE_AntiqueSpecialBelt", parent="inv-1", level=None)],
            inventories={"inv-1": "h-chest"})
        prepared, _, _, _ = units_for(doc)
        selected, added = nearby_items.select_units(prepared, 3)
        self.assertEqual([entry["guid"] for entry in selected], ["g1", "g2", "g3", "chest"])
        self.assertTrue(selected[-1]["high_value"])
        self.assertFalse(selected[-1]["own"]["high_value"])


class FlattenTests(unittest.TestCase):
    def entries(self, *, items_in_chest, chest_items=None):
        rows = [item_row("chest", "FUR_Chest_Strong", translate=(3.0, 0.0, 0.0), inventory="inv-1")]
        inventories = {"inv-1": "h-chest"}
        for index in range(items_in_chest):
            stats = (chest_items or ["FOOD_Apple"])[index % len(chest_items or ["FOOD_Apple"])]
            rows.append(item_row(f"inside{index}", stats, parent="inv-1", level=None))
        prepared, _, _, _ = units_for(catalog(items=rows, inventories=inventories))
        return nearby_items.apply_distances(prepared, {})[0]

    def test_a_full_chest_shows_a_few_and_says_how_many(self):
        entries = self.entries(items_in_chest=6, chest_items=[
            "FOOD_Apple", "GEN_Grenade", "LOOT_Gems_Diamond", "LOOT_Essence_Air_A",
            "QUEST_PhoenixEggStone", "ARM_UNIQUE_AntiqueSpecialBelt"])
        items, hidden = nearby_items.flatten_items(entries, 30.0)
        self.assertEqual(hidden, 2)
        inside = [item for item in items if item["origin"] == "container"]
        self.assertEqual(len(inside), nearby_items.ITEMS_PER_UNIT)
        self.assertEqual(inside[0]["location"], "在箱子里 · 共 6 件")
        self.assertEqual(inside[0]["unit_item_count"], 6)

    def test_a_stack_of_identical_items_becomes_one_row_with_its_count(self):
        entries = self.entries(items_in_chest=6)
        items, hidden = nearby_items.flatten_items(entries, 30.0)
        inside = [item for item in items if item["origin"] == "container"]
        self.assertEqual(len(inside), 1)
        self.assertEqual(inside[0]["amount"], 6)
        self.assertEqual(hidden, 0)

    def test_the_valuable_thing_in_the_chest_is_shown_first(self):
        entries = self.entries(items_in_chest=6, chest_items=["FOOD_Apple", "FOOD_Apple",
                                                              "LOOT_Gems_Diamond"])
        items, _ = nearby_items.flatten_items(entries, 30.0)
        inside = [item for item in items if item["origin"] == "container"]
        self.assertEqual(inside[0]["name"], "钻石")
        self.assertTrue(inside[0]["high_value"])

    def test_corpse_items_say_where_they_are_and_borrow_the_distance(self):
        corpse_catalog = CorpseUnitTests().corpse_catalog()
        _, corpses, _, _ = units_for(corpse_catalog)
        entry = next(item for item in corpses if item["guid"] == "corpse-1")
        corpses = nearby_items.apply_distances([entry], {"corpse-1": 6.4})[0]
        items, _ = nearby_items.flatten_items(corpses, 30.0)
        self.assertEqual({item["origin"] for item in items}, {"corpse"})
        self.assertEqual({item["distance"] for item in items}, {6.4})
        self.assertEqual(items[0]["location"], "尸体上")
        # the corpse itself is not a takeable item, so only its contents appear
        self.assertNotIn("corpse-1", [item["guid"] for item in items])

    def test_an_item_listed_twice_is_one_row(self):
        corpse_catalog = CorpseUnitTests().corpse_catalog()
        # the sword is on the ground at the same distance and also on the body
        corpse_catalog["candidates"]["world_item_metadata_candidates"].append(
            item_row("sword", "WPN_RC_UNIQUE_DjinnsScimitar", translate=(6.0, 0.0, 0.0)))
        units, _ = nearby_items.save_units(corpse_catalog, "RC_Main")
        prepared, _ = nearby_items.rank_units(units, HOST, catalog=value_catalog(), names=NAMES)
        prepared = nearby_items.apply_distances(prepared, {})[0]
        items, _ = nearby_items.flatten_items(prepared, 30.0)
        self.assertEqual([item["guid"] for item in items].count("sword"), 1)


class PayloadTests(unittest.TestCase):
    def payload(self, *, measured=None, radius=30.0):
        doc = catalog(
            items=[item_row("apple", "FOOD_Apple", translate=(9.0, 0.0, 0.0)),
                   item_row("essence", "LOOT_Essence_Air_A", translate=(40.0, 0.0, 0.0)),
                   item_row("chest", "FUR_Chest_Strong", translate=(12.0, 0.0, 0.0), inventory="inv-1"),
                   item_row("gem", "LOOT_Gems_Diamond", parent="inv-1", level=None)],
            inventories={"inv-1": "h-chest"})
        units, unit_counts = nearby_items.save_units(doc, "RC_Main")
        prepared, skipped = nearby_items.rank_units(units, HOST, catalog=value_catalog(), names=NAMES)
        selected, added = nearby_items.select_units(prepared, 24)
        entries, osiris_used, disagreeing = nearby_items.apply_distances(selected, measured or {})
        return nearby_items.build_payload(
            entries, save_name="QuickSave_4.lsv", save_modified="2026-11-26T23:56:38+08:00",
            host="host-guid", host_source="test", host_level="RC_Main", radius=radius,
            run_id="run-1", limit=24, counts=unit_counts, corpse_check="unavailable",
            unit_counts=unit_counts, skipped=skipped, measured_units=len(selected),
            osiris_used=osiris_used, disagreeing=disagreeing, added_for_high_value=added,
            published_at="2026-11-27T00:00:00+08:00")

    def test_game_distance_replaces_the_saved_one(self):
        payload = self.payload(measured={"apple": 9.4})
        by_guid = {item["guid"]: item for item in payload["items"]}
        self.assertEqual((by_guid["apple"]["distance"], by_guid["apple"]["distance_source"]),
                         (9.4, "osiris"))
        self.assertEqual((by_guid["essence"]["distance"], by_guid["essence"]["distance_source"]),
                         (40.0, "save"))
        self.assertEqual(payload["counts"]["distances_from_game"], 1)
        # two more units (the chest and nothing else) came from the save
        self.assertEqual(payload["counts"]["distances_from_save"], 2)

    def test_items_outside_the_radius_are_flagged_not_dropped(self):
        payload = self.payload()
        by_guid = {item["guid"]: item for item in payload["items"]}
        self.assertTrue(by_guid["apple"]["within_radius"])
        self.assertFalse(by_guid["essence"]["within_radius"])
        # the apple, the chest and the gem inside it borrow the chest distance
        self.assertEqual(payload["counts"]["within_radius"], 3)
        self.assertEqual(payload["nearest_outside"]["name"], "气之本源")

    def test_the_payload_counts_what_it_describes(self):
        payload = self.payload()
        counts = payload["counts"]
        self.assertEqual(counts["containers"], 1)
        self.assertEqual(counts["container_items"], 1)
        self.assertEqual(counts["corpses"], 0)
        self.assertEqual(counts["items_listed"], len(payload["items"]))
        self.assertEqual(counts["items_per_unit_cap"], nearby_items.ITEMS_PER_UNIT)

    def test_a_disagreeing_distance_is_counted_not_hidden(self):
        payload = self.payload(measured={"apple": 60.0})
        self.assertEqual(payload["counts"]["distance_disagreements"], 1)

    def test_corpse_bookkeeping_reaches_the_payload(self):
        doc = catalog(items=[item_row("apple", "FOOD_Apple", translate=(9.0, 0.0, 0.0))])
        units, unit_counts = nearby_items.save_units(doc, "RC_Main")
        prepared, skipped = nearby_items.rank_units(units, HOST, catalog=value_catalog(),
                                                    names=NAMES)
        selected, added = nearby_items.select_units(prepared, 24)
        entries, osiris_used, disagreeing = nearby_items.apply_distances(selected, {})
        payload = nearby_items.build_payload(
            entries, save_name="s", save_modified="", host="h", host_source="t",
            host_level="RC_Main", radius=30.0, run_id=None, limit=24, counts=unit_counts,
            corpse_check="osiris", unit_counts=unit_counts, skipped=skipped,
            measured_units=66, osiris_used=osiris_used, disagreeing=disagreeing,
            added_for_high_value=added,
            nearest_corpse={"guid": "body", "distance": 67.6, "within_radius": False,
                            "save_item_count": 1},
            corpses_dead=3, empty_corpses=1, corpse_items_from_game=2,
            corpse_items_from_save=0)
        self.assertEqual(payload["nearest_corpse"]["distance"], 67.6)
        self.assertFalse(payload["nearest_corpse"]["within_radius"])
        self.assertEqual(payload["counts"]["corpses_dead"], 3)
        self.assertEqual(payload["counts"]["corpses_empty"], 1)
        self.assertEqual(payload["counts"]["corpse_items_from_game"], 2)
        self.assertIn("所在层", payload["corpse_note"])

    def test_the_row_cap_never_drops_a_valuable_item(self):
        filler = [item_row(f"g{index}", "FOOD_Apple", translate=(float(index), 0.0, 0.0))
                  for index in range(1, nearby_items.ITEMS_TOTAL_LIMIT + 3)]
        filler.append(item_row("belt", "ARM_UNIQUE_AntiqueSpecialBelt", translate=(99.0, 0.0, 0.0)))
        units, unit_counts = nearby_items.save_units(catalog(items=filler), "RC_Main")
        prepared, skipped = nearby_items.rank_units(units, HOST, catalog=value_catalog(), names=NAMES)
        selected, added = nearby_items.select_units(prepared, 200)
        entries, osiris_used, disagreeing = nearby_items.apply_distances(selected, {})
        payload = nearby_items.build_payload(
            entries, save_name="s", save_modified="", host="h", host_source="t",
            host_level="RC_Main", radius=30.0, run_id=None, limit=200, counts=unit_counts,
            corpse_check="unavailable", unit_counts=unit_counts, skipped=skipped,
            measured_units=len(selected), osiris_used=osiris_used, disagreeing=disagreeing,
            added_for_high_value=added)
        names = [item["name"] for item in payload["items"]]
        self.assertIn("远古腰带", names)
        self.assertLessEqual(len(payload["items"]), nearby_items.ITEMS_TOTAL_LIMIT + 1)
        self.assertGreater(payload["counts"]["items_hidden_by_unit_cap"], 0)


class HostTests(unittest.TestCase):
    def test_the_flag_beats_the_first_party_member(self):
        party = [{"guid": "first", "saved_level": "L", "saved_translate": [1.0, 2.0, 3.0],
                  "saved_stats_flags": {}},
                 {"guid": "player", "saved_level": "L", "saved_translate": [4.0, 5.0, 6.0],
                  "saved_stats_flags": {"IsPlayer": True}}]
        host, level, position, source = nearby_items.host_from_save(party)
        self.assertEqual((host, level, position), ("player", "L", [4.0, 5.0, 6.0]))
        self.assertIn("IsPlayer", source)

    def test_no_party_is_reported_rather_than_guessed(self):
        self.assertEqual(nearby_items.host_from_save([]), (None, None, None,
                                                           "no party character in the save"))


class CatalogFileTests(unittest.TestCase):
    def test_the_shipped_catalog_loads_and_marks_the_named_items(self):
        document = nearby_items.load_value_catalog()
        items = document["items"]
        self.assertGreater(len(items), 4000)
        for stats_id in ("LOOT_Essence_Air_A", "LOOT_Feather_A", "LOOT_Gems_Diamond"):
            with self.subTest(stats_id=stats_id):
                self.assertIn(stats_id, items)
                _, marked = nearby_items.tiers_of(items[stats_id])
                self.assertTrue(marked)
        self.assertEqual(items["LOOT_Essence_Air_A"]["name_zh"], "气之本源")
        self.assertEqual(items["LOOT_Feather_A"]["name_zh"], "羽毛")

    def test_the_shipped_catalog_round_trips_through_the_template_index(self):
        document = nearby_items.load_value_catalog()
        row = nearby_items.value_row(document, None, "f3456c37-e06c-447a-8be8-3c90cc63b4f9")
        self.assertEqual(row["stats_id"], "LOOT_Essence_Air_A")

    def test_a_missing_name_map_is_an_empty_map(self):
        self.assertEqual(nearby_items.load_name_map(Path("/nonexistent/game-names.json")),
                         {"items": {}, "item_stats": {}, "item_templates": {}})


class QuestItemFieldTests(unittest.TestCase):
    """The quest mark travels as its own field, so the tier list is not the only source."""

    def test_the_field_marks_an_item_the_tier_list_missed(self):
        row = {"tiers": [], "quest_item": True, "quest_item_source": "shortlist"}
        tiers, marked = nearby_items.tiers_of(row)
        self.assertEqual(tiers, ["S2-quest-and-puzzle"])
        self.assertEqual(marked, ["S2-quest-and-puzzle"])

    def test_the_field_does_not_double_an_existing_tier(self):
        row = {"tiers": ["S2-quest-and-puzzle", "S3-script-granted"], "quest_item": True}
        tiers, marked = nearby_items.tiers_of(row)
        self.assertEqual(tiers.count("S2-quest-and-puzzle"), 1)
        self.assertEqual(marked, ["S2-quest-and-puzzle"])

    def test_an_absent_field_leaves_the_tier_list_alone(self):
        row = {"tiers": ["S4-unique-gear"]}
        tiers, marked = nearby_items.tiers_of(row)
        self.assertEqual(tiers, ["S4-unique-gear"])
        self.assertEqual(marked, ["S4-unique-gear"])

    def test_the_shipped_catalog_carries_the_quest_field(self):
        document = nearby_items.load_value_catalog()
        items = document["items"]
        listed = items["LOOT_Source_Orb"]
        self.assertTrue(listed["quest_item"])
        self.assertEqual(listed["quest_item_source"], "shortlist")
        self.assertIn("S2-quest-and-puzzle", nearby_items.tiers_of(listed)[1])
        self.assertEqual(nearby_items.tier_label(["S2-quest-and-puzzle"]), "关键道具")
        dropped = items["CON_Drink_Bottle_Beer_A"]
        self.assertFalse(dropped["quest_item"])
        self.assertNotIn("S2-quest-and-puzzle", nearby_items.tiers_of(dropped)[0])

    def test_the_shipped_catalog_marks_the_shortlist_once_each(self):
        document = nearby_items.load_value_catalog()
        marked = [row for row in document["items"].values()
                  if "S2-quest-and-puzzle" in (row.get("tiers") or [])]
        self.assertEqual(len(marked), 182)
        self.assertTrue(all(row["quest_item"] is True for row in marked))


class GatherableTests(unittest.TestCase):
    """Herbs, mushrooms and fish travel as their own field, not as a value tier."""

    def test_the_loader_keeps_the_gather_fields(self):
        fixture = value_catalog()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "item-values.json"
            path.write_text(json.dumps({"items": list(fixture["items"].values()),
                                        "template_index": fixture["template_index"]},
                                       ensure_ascii=False), encoding="utf-8")
            document = nearby_items.load_value_catalog(path)
        herb = document["items"]["CON_Herb_Augmentor_A"]
        self.assertTrue(herb["gatherable"])
        self.assertEqual(herb["gather_kind"], "herb")
        self.assertEqual(document["items"]["FOOD_FishA"]["gather_kind"], "fish")
        self.assertFalse(document["items"]["CON_Potion_Empty_A"]["gatherable"])
        self.assertIsNone(document["items"]["CON_Potion_Empty_A"]["gather_kind"])

    def test_an_old_catalog_row_reads_as_not_gatherable(self):
        self.assertEqual(nearby_items.gather_of({"stats_id": "CON_Herb_Augmentor_A"}),
                         (False, None, ""))
        self.assertEqual(nearby_items.gather_of(None), (False, None, ""))

    def test_a_gatherable_without_a_known_kind_still_says_so(self):
        self.assertEqual(nearby_items.gather_of({"gatherable": True, "gather_kind": "root"}),
                         (True, None, "采集物"))

    def test_a_ground_herb_carries_its_label(self):
        doc = catalog(items=[item_row("herb", "CON_Herb_Augmentor_A", translate=(5.0, 0.0, 0.0))])
        prepared, _, _, _ = units_for(doc)
        self.assertTrue(prepared[0]["gatherable"])
        self.assertEqual(prepared[0]["own"]["gather_label"], "药材")
        entries, _, _ = nearby_items.apply_distances(prepared, {})
        items, _ = nearby_items.flatten_items(entries, 30.0)
        self.assertEqual((items[0]["gatherable"], items[0]["gather_kind"], items[0]["gather_label"]),
                         (True, "herb", "药材"))

    def test_a_herb_survives_the_per_unit_cap_next_to_dearer_clutter(self):
        # Five distinct items, four of them worth at least as much as the herb.
        # A value-only order would fill the four rows and hide the herb.
        rows = [item_row("chest", "FUR_Chest_Strong", translate=(3.0, 0.0, 0.0), inventory="inv-1"),
                item_row("grenade", "GEN_Grenade", parent="inv-1", level=None),
                item_row("diamond", "LOOT_Gems_Diamond", parent="inv-1", level=None),
                item_row("bag", "CONT_Backpack_A", parent="inv-1", level=None),
                item_row("bottle", "CON_Potion_Empty_A", parent="inv-1", level=None),
                item_row("herb", "CON_Herb_Augmentor_A", parent="inv-1", level=None)]
        prepared, _, _, _ = units_for(catalog(items=rows, inventories={"inv-1": "h-chest"}))
        entries, _, _ = nearby_items.apply_distances(prepared, {})
        items, _ = nearby_items.flatten_items(entries, 30.0)
        inside = [item for item in items if item["origin"] == "container"]
        self.assertIn("接骨木花", [item["name"] for item in inside])
        self.assertLessEqual(len(inside), nearby_items.ITEMS_PER_UNIT)
        self.assertNotIn("空药瓶", [item["name"] for item in inside])

    def test_a_gatherable_beyond_the_per_unit_cap_is_still_shown(self):
        entry = {"items": [{"name": f"herb{index}", "gatherable": True} for index in range(6)]}
        shown = nearby_items.visible_items(entry)
        self.assertEqual(len(shown), nearby_items.ITEMS_PER_UNIT + nearby_items.GATHERABLE_EXTRA_PER_UNIT)
        self.assertTrue(all(item["gatherable"] for item in shown))

    def test_the_per_unit_gatherable_overflow_is_capped(self):
        entry = {"items": [{"name": f"herb{index}", "gatherable": True} for index in range(10)]}
        shown = nearby_items.visible_items(entry)
        self.assertEqual(len(shown), nearby_items.ITEMS_PER_UNIT + nearby_items.GATHERABLE_EXTRA_PER_UNIT)

    def test_ordinary_clutter_keeps_the_plain_cap(self):
        entry = {"items": [{"name": f"bottle{index}", "gatherable": False} for index in range(10)]}
        self.assertEqual(len(nearby_items.visible_items(entry)), nearby_items.ITEMS_PER_UNIT)

    def test_a_gatherable_unit_beyond_the_probe_limit_is_still_listed(self):
        items = [item_row(f"g{index}", "FOOD_Apple", translate=(float(index), 0.0, 0.0))
                 for index in range(1, 6)]
        items.append(item_row("herb", "CON_Herb_Augmentor_A", translate=(900.0, 0.0, 0.0)))
        prepared, _, _, _ = units_for(catalog(items=items))
        selected, added = nearby_items.select_units(prepared, 3)
        self.assertEqual([entry["guid"] for entry in selected], ["g1", "g2", "g3", "herb"])
        self.assertEqual(added, 1)

    def test_the_row_cap_never_drops_a_gatherable(self):
        filler = [item_row(f"g{index}", "FOOD_Apple", translate=(float(index), 0.0, 0.0))
                  for index in range(1, nearby_items.ITEMS_TOTAL_LIMIT + 4)]
        filler.append(item_row("herb", "CON_Herb_Augmentor_A", translate=(99.0, 0.0, 0.0)))
        units, unit_counts = nearby_items.save_units(catalog(items=filler), "RC_Main")
        prepared, skipped = nearby_items.rank_units(units, HOST, catalog=value_catalog(), names=NAMES)
        selected, added = nearby_items.select_units(prepared, 200)
        entries, osiris_used, disagreeing = nearby_items.apply_distances(selected, {})
        payload = nearby_items.build_payload(
            entries, save_name="s", save_modified="", host="h", host_source="t",
            host_level="RC_Main", radius=30.0, run_id=None, limit=200, counts=unit_counts,
            corpse_check="unavailable", unit_counts=unit_counts, skipped=skipped,
            measured_units=len(selected), osiris_used=osiris_used, disagreeing=disagreeing,
            added_for_high_value=added)
        names = [item["name"] for item in payload["items"]]
        self.assertIn("接骨木花", names)
        self.assertEqual(payload["counts"]["gatherable_listed"], 1)
        self.assertGreater(payload["counts"]["items_hidden_by_unit_cap"], 0)

    def test_the_payload_counts_gatherables_separately(self):
        doc = catalog(
            items=[item_row("herb", "CON_Herb_Augmentor_A", translate=(5.0, 0.0, 0.0)),
                   item_row("mushroom", "CON_Herb_Mushroom_A", translate=(40.0, 0.0, 0.0)),
                   item_row("apple", "FOOD_Apple", translate=(9.0, 0.0, 0.0))])
        units, unit_counts = nearby_items.save_units(doc, "RC_Main")
        prepared, skipped = nearby_items.rank_units(units, HOST, catalog=value_catalog(), names=NAMES)
        selected, added = nearby_items.select_units(prepared, 24)
        entries, osiris_used, disagreeing = nearby_items.apply_distances(selected, {})
        payload = nearby_items.build_payload(
            entries, save_name="s", save_modified="", host="h", host_source="t",
            host_level="RC_Main", radius=30.0, run_id=None, limit=24, counts=unit_counts,
            corpse_check="unavailable", unit_counts=unit_counts, skipped=skipped,
            measured_units=len(selected), osiris_used=osiris_used, disagreeing=disagreeing,
            added_for_high_value=added)
        counts = payload["counts"]
        self.assertEqual(counts["gatherable_listed"], 2)
        self.assertEqual(counts["gatherable_within_radius"], 1)
        self.assertEqual(counts["units_holding_gatherable"], 2)
        by_name = {item["name"]: item for item in payload["items"]}
        self.assertEqual(by_name["接骨木花"]["gather_label"], "药材")
        self.assertEqual(by_name["小面包菇"]["gather_kind"], "mushroom")
        self.assertFalse(by_name["苹果"]["gatherable"])
        self.assertEqual(by_name["苹果"]["gather_label"], "")

    def test_the_shipped_catalog_marks_the_herb_mushroom_and_fish_families(self):
        document = nearby_items.load_value_catalog()
        items = document["items"]
        self.assertEqual((items["CON_Herb_Augmentor_A"]["gatherable"],
                          items["CON_Herb_Augmentor_A"]["gather_kind"]), (True, "herb"))
        self.assertEqual(items["CON_Herb_Mushroom_A"]["gather_kind"], "mushroom")
        self.assertEqual(items["CON_Nature_Mushroom_Boletus_A"]["gather_kind"], "mushroom")
        self.assertEqual(items["FOOD_FishA"]["gather_kind"], "fish")
        self.assertEqual(items["HAR_Fish_Star"]["gather_kind"], "fish")
        # the crafting tab is not the rule: empty flasks and brewed tea stay out
        self.assertFalse(items["CON_Potion_Empty_A"]["gatherable"])
        self.assertFalse(items["CON_Herb_Tea_A"]["gatherable"])
        self.assertFalse(items["CON_Food_Carrot_A"]["gatherable"])
        marked = [row for row in items.values() if row["gatherable"]]
        self.assertEqual(len(marked), 36)
        self.assertEqual({row["gather_kind"] for row in marked}, {"herb", "mushroom", "fish"})

class PickableFilterTests(unittest.TestCase):
    """What counts as loot, and how many rows each reason removed."""

    def test_traps_are_dropped_and_counted_under_their_own_reason(self):
        doc = catalog(items=[
            item_row("apple", "FOOD_Apple", translate=(9.0, 0.0, 0.0)),
            item_row("spikes", "TRAP_SpikedFloor", translate=(1.0, 0.0, 0.0)),
            item_row("mine", "TRAP_Mine", translate=(2.0, 0.0, 0.0)),
            item_row("trap", "Gen_Trap_Indestructible", translate=(3.0, 0.0, 0.0)),
        ])
        prepared, _, _, skipped = units_for(doc)
        self.assertEqual([entry["guid"] for entry in prepared], ["apple"])
        self.assertEqual((skipped["scenery"], skipped["trap"]), (3, 3))

    def test_doors_stone_and_dressing_are_counted_apart(self):
        doc = catalog(items=[
            item_row("door", "Gen_Door_Normal", translate=(1.0, 0.0, 0.0)),
            item_row("rubble", "Gen_Stone_Indestructible", translate=(2.0, 0.0, 0.0)),
            item_row("candle", "Gen_LightSource", translate=(3.0, 0.0, 0.0)),
            item_row("scarecrow", "FARM_Scarecrow", translate=(4.0, 0.0, 0.0)),
        ])
        prepared, _, _, skipped = units_for(doc)
        self.assertEqual(prepared, [])
        self.assertEqual((skipped["structure"], skipped["decoration"]), (2, 2))
        self.assertEqual(skipped["scenery"], 4)

    def test_a_readable_book_is_not_furniture(self):
        # `Gen_Book` is a book left on a shelf; the family prefix alone must not
        # condemn it, or the panel loses a real item.
        doc = catalog(items=[item_row("book", "Gen_Book", translate=(2.0, 0.0, 0.0))])
        prepared, _, _, skipped = units_for(doc)
        self.assertEqual([entry["guid"] for entry in prepared], ["book"])
        self.assertEqual(skipped["scenery"], 0)

    def test_the_shipped_catalog_says_which_traps_are_not_loot(self):
        document = nearby_items.load_value_catalog()
        items = document["items"]
        for stats_id in ("TRAP_SpikedFloor", "TRAP_SpikedWall", "TRAP_Mine",
                         "TRAP_ElementalMine", "TRAP_Pit"):
            self.assertEqual(nearby_items.scenery_family(stats_id), "trap")
        self.assertEqual(nearby_items.scenery_family("Gen_Trap_Indestructible"), "trap")
        # Mixed families stay in the list: a book, a loose bottle, a body.
        self.assertIsNone(nearby_items.scenery_family("Gen_Book"))
        self.assertIsNone(nearby_items.scenery_family("Gen_Glass"))
        self.assertIsNone(nearby_items.scenery_family("Gen_Corpse_Heavy"))
        self.assertIsNone(nearby_items.scenery_family("ITEM_Log_Livewood"))
        self.assertTrue(items["TRAP_SpikedFloor"]["value"] is None)

    def test_the_family_lists_do_not_overlap(self):
        seen = set()
        for family, prefixes in nearby_items.SCENERY_FAMILIES.items():
            overlap = seen & set(prefixes)
            self.assertEqual(overlap, set(), f"{family} repeats {sorted(overlap)}")
            seen |= set(prefixes)


class ItemRankTests(unittest.TestCase):
    """The published order: quest, then price band, then rarity, then recipe."""

    def score(self, **fields):
        item = {"tiers": [], "value": 0, "unique": False,
                "object_category": None, "craftable": False, "gatherable": False}
        item.update(fields)
        return nearby_items.rank_factors(item)[0]

    def test_a_quest_item_outscores_any_price(self):
        self.assertGreater(self.score(tiers=["S2-quest-and-puzzle"], value=0),
                           self.score(value=5000))

    def test_a_price_band_outscores_the_recipe_and_gather_bonus(self):
        self.assertGreater(self.score(value=500),
                           self.score(value=30, craftable=True, gatherable=True))

    def test_rarity_decides_inside_one_price_band(self):
        self.assertGreater(self.score(value=100, unique=True),
                           self.score(value=100))
        self.assertGreater(self.score(value=100, object_category="Precious"),
                           self.score(value=100))

    def test_a_recipe_decides_inside_one_price_band(self):
        self.assertGreater(self.score(value=100, craftable=True), self.score(value=100))

    def test_higher_price_still_wins_inside_a_band(self):
        self.assertEqual(nearby_items.value_band(320), nearby_items.value_band(499))
        ordered = nearby_items.order_items([
            {"guid": "cheap", "name": "便宜", "value": 320, "tiers": [],
             "within_radius": True, "distance": 3.0},
            {"guid": "dear", "name": "贵", "value": 499, "tiers": [],
             "within_radius": True, "distance": 9.0},
        ])
        self.assertEqual([item["guid"] for item in ordered], ["dear", "cheap"])

    def test_distance_decides_between_two_equal_rows(self):
        rows = [{"guid": "far", "name": "同种", "value": 30, "tiers": [],
                 "within_radius": True, "distance": 20.0},
                {"guid": "near", "name": "同种", "value": 30, "tiers": [],
                 "within_radius": True, "distance": 4.0}]
        ordered = nearby_items.order_items(rows)
        self.assertEqual([item["guid"] for item in ordered], ["near", "far"])

    def test_rows_inside_the_radius_come_before_rows_outside_it(self):
        rows = [{"guid": "far-dear", "name": "远处", "value": 3000, "tiers": [],
                 "within_radius": False, "distance": 300.0},
                {"guid": "near-cheap", "name": "近处", "value": 2, "tiers": [],
                 "within_radius": True, "distance": 25.0}]
        ordered = nearby_items.order_items(rows)
        self.assertEqual([item["guid"] for item in ordered], ["near-cheap", "far-dear"])

    def test_every_row_gets_a_number_and_a_sentence(self):
        rows = [
            {"guid": "quest", "name": "皮普", "value": 0, "tiers": ["S2-quest-and-puzzle"],
             "within_radius": True, "distance": 8.0},
            {"guid": "belt", "name": "腰带", "value": 3700,
             "tiers": ["S4-unique-gear", "S6-value-1000"], "unique": True,
             "within_radius": True, "distance": 12.0},
            {"guid": "junk", "name": "空瓶", "value": 0, "tiers": [],
             "within_radius": True, "distance": 1.0},
        ]
        ordered = nearby_items.order_items(rows)
        self.assertEqual([item["rank"] for item in ordered], [1, 2, 3])
        self.assertEqual(ordered[0]["name"], "皮普")
        self.assertIn("任务道具", ordered[0]["rank_reason"])
        self.assertIn("唯一装备", ordered[1]["rank_reason"])
        self.assertIn("≥1000", ordered[1]["rank_reason"])
        self.assertIn("排在最后", ordered[2]["rank_reason"])
        self.assertTrue(all(item["rank_reason"] for item in ordered))

    def test_a_payload_row_carries_the_rank_the_page_renders(self):
        payload = PayloadTests().payload()
        items = payload["items"]
        self.assertEqual([item["rank"] for item in items], list(range(1, len(items) + 1)))
        self.assertTrue(all(item["pickable"] is True for item in items))
        self.assertTrue(all(item["rank_reason"] for item in items))
        self.assertEqual(payload["counts"]["pickable_items"], len(items))
        self.assertIn("任务道具最前", payload["rank_note"])

    def test_the_payload_says_how_big_the_whole_level_list_is(self):
        payload = PayloadTests().payload()
        counts = payload["counts"]
        self.assertEqual(counts["whole_level_items"], len(payload["items"]))
        self.assertEqual(counts["outside_radius"], len(payload["items"]) - counts["within_radius"])
        self.assertGreater(counts["outside_radius"], 0)

    def test_the_quest_item_leads_the_whole_level_block(self):
        payload = PayloadTests().payload()
        outside = [item for item in payload["items"] if not item["within_radius"]]
        self.assertEqual(outside[0]["name"], "气之本源")

    def test_a_trap_inside_a_chest_is_not_listed_as_loot(self):
        row = {"guid": "t", "stats_id": "TRAP_Mine", "name": "爆炸地雷",
               "value": None, "tiers": [], "high_value": False,
               "gatherable": False, "amount": None, "container": False,
               "depth": 0, "type": None, "min_level": None,
               "name_kind": "localized", "template_id": None,
               "gather_kind": None, "gather_label": ""}
        prepared = nearby_items.prepare_items([{"row": row, "depth": 0}],
                                              value_catalog(), NAMES)
        self.assertEqual(prepared, [])


class CharacterPoolTests(unittest.TestCase):
    """The component pool is the source the save cannot replace.

    A body killed after the last save has no saved coordinate and no saved
    inventory; it exists only as engine components.  These cases pin down what
    the reader accepts, what it reports when the library cannot answer, and that
    a refusal leaves the save-derived path exactly as it was.
    """

    def setUp(self):
        self.original = nearby_items.controller.observer_rpc
        self.addCleanup(setattr, nearby_items.controller, "observer_rpc", self.original)

    def use(self, fake):
        nearby_items.controller.observer_rpc = fake

    def payload(self, *, guids, status="Ok", available=True, error=None):
        def fake(info, command, *, timeout=None, **fields):
            self.assertEqual(command, "character_pool")
            self.assertEqual(fields.get("guid"), HOST)
            if error is not None:
                raise error
            if status == "rejected":
                return {"ok": False, "error": "expected_epoch is stale"}
            return {"ok": True, "available": available, "status": status,
                    "data": {"guids": guids, "pool_index": 14, "components": 41,
                             "component_capacity": 33, "stable_passes": 2,
                             "duration_ms": 3.5}}
        return fake

    def test_every_pooled_guid_comes_back_with_the_read_report(self):
        self.use(self.payload(guids=["a", "b", "a", ""]))
        guids, report = nearby_items.character_pool({}, HOST, "7", "3")
        self.assertEqual(guids, ["a", "b"])
        self.assertEqual(report["status"], "Ok")
        self.assertTrue(report["available"])
        self.assertEqual(report["components"], 41)
        self.assertEqual(report["guid_count"], 2)

    def test_a_rejected_read_is_reported_not_raised(self):
        self.use(self.payload(guids=[], status="rejected"))
        guids, report = nearby_items.character_pool({}, HOST, "7", "3")
        self.assertEqual(guids, [])
        self.assertIn("stale", report["error"])

    def test_an_old_library_falls_back_quietly(self):
        self.use(self.payload(guids=[], error=FileNotFoundError("no such socket")))
        guids, report = nearby_items.character_pool({}, HOST, "7", "3")
        self.assertEqual(guids, [])
        self.assertEqual(report["status"], "unavailable")
        self.assertIn("FileNotFoundError", report["error"])

    def test_no_host_means_no_read(self):
        def refuse(*args, **fields):
            raise AssertionError("must not reach the observer")
        self.use(refuse)
        guids, report = nearby_items.character_pool({}, "", "7", "3")
        self.assertEqual(guids, [])
        self.assertEqual(report["error"], "no host guid")

    def test_a_pool_only_body_becomes_a_corpse_row(self):
        entry = nearby_items.pool_corpse_entry("body-1", value_catalog(), NAMES)
        self.assertEqual(entry["kind"], "corpse")
        self.assertEqual(entry["guid"], "body-1")
        self.assertEqual(entry["unit_source"], "pool")
        self.assertIsNone(entry["save_distance"])
        self.assertEqual(entry["items"], [])
        self.assertEqual(entry["own"]["name"], "尸体")

    def test_a_body_without_a_saved_coordinate_is_not_a_disagreement(self):
        entries = [nearby_items.pool_corpse_entry("body-1", value_catalog(), NAMES)]
        entries[0]["save_distance"] = None
        entries, used, disagreeing = nearby_items.apply_distances(
            entries, {"body-1": 4.5})
        self.assertEqual(entries[0]["distance"], 4.5)
        self.assertEqual((used, disagreeing), (1, 0))

    def test_the_payload_counts_pool_bodies_separately(self):
        entry = nearby_items.pool_corpse_entry("body-1", value_catalog(), NAMES)
        entry.update({"distance": 4.5, "distance_source": "osiris",
                      "within_radius": True})
        payload = nearby_items.build_payload(
            [entry], save_name="QuickSave_7.lsv", save_modified="2026-11-28T12:00:00+08:00",
            host=HOST, host_source="test", host_level="RC_Main", radius=10.0,
            run_id=None, limit=10, counts={}, corpse_check="osiris", unit_counts={},
            skipped={}, measured_units=1, osiris_used=1, disagreeing=0,
            added_for_high_value=0, corpses_from_pool=1,
            character_pool={"status": "Ok", "guid_count": 41})
        self.assertEqual(payload["counts"]["corpses_from_pool"], 1)
        self.assertEqual(payload["character_pool"]["guid_count"], 41)


class FrameTests(unittest.TestCase):
    """The live frame already measured the neighbours; a round only reads it."""

    def test_the_frame_reports_guid_distance_and_death(self):
        entries, age = nearby_items.frame_characters({
            "characters_age_ms": 700,
            "characters": [
                {"guid": "a", "distance": 2.5, "dead": False, "party": True},
                {"guid": "b", "distance": 17.75, "dead": True, "party": False},
                {"guid": "c", "distance": None, "dead": False, "party": False},
                {"guid": "", "distance": 3.0},
                "not a row",
            ]})
        self.assertEqual(age, 700)
        self.assertEqual([entry["guid"] for entry in entries], ["a", "b"])
        self.assertEqual(entries[1]["distance"], 17.75)
        self.assertTrue(entries[1]["dead"])
        self.assertTrue(entries[0]["party"])

    def test_a_frame_without_an_age_is_reported_as_such(self):
        entries, age = nearby_items.frame_characters({"characters": []})
        self.assertEqual((entries, age), ([], None))
        self.assertIsNone(nearby_items.frame_characters(None)[1])

    def test_only_a_fresh_frame_speaks_for_the_game(self):
        self.assertTrue(nearby_items.frame_is_usable(0))
        self.assertTrue(nearby_items.frame_is_usable(nearby_items.FRAME_MAX_AGE_MS))
        self.assertFalse(nearby_items.frame_is_usable(nearby_items.FRAME_MAX_AGE_MS + 1))
        self.assertFalse(nearby_items.frame_is_usable(None))

    def test_a_dead_party_member_is_not_a_corpse(self):
        entries, _ = nearby_items.frame_characters({"characters_age_ms": 100, "characters": [
            {"guid": "downed", "distance": 1.0, "dead": True, "party": True}]})
        self.assertFalse(entries[0]["dead"] and not entries[0]["party"])


class LevelCacheTests(unittest.TestCase):
    """The level file is parsed and named once, not once per publish."""

    def setUp(self):
        self.original = nearby_items.level_items.load_level
        self.addCleanup(setattr, nearby_items.level_items, "load_level", self.original)

    def test_the_parsed_level_is_held_in_memory(self):
        calls = []

        def fake(level, **fields):
            calls.append(level)
            return {"level": level, "objects": [], "counts": {}}

        nearby_items.level_items.load_level = fake
        cache: dict = {}
        first = nearby_items.level_document("RC_Main", cache)
        second = nearby_items.level_document("RC_Main", cache)
        self.assertIs(first, second)
        self.assertEqual(calls, ["RC_Main"])
        nearby_items.level_document("RC_Other", cache)
        self.assertEqual(calls, ["RC_Main", "RC_Other"])

    def test_without_a_cache_nothing_is_held(self):
        calls = []
        nearby_items.level_items.load_level = lambda level, **fields: calls.append(level) or {}
        nearby_items.level_document("RC_Main")
        nearby_items.level_document("RC_Main")
        self.assertEqual(len(calls), 2)


class LevelProbeTests(unittest.TestCase):
    """What a round asks the game about the level's own placements."""

    def setUp(self):
        self.original_rpc = nearby_items.controller.observer_rpc
        self.original_loader = nearby_items.level_items.load_level
        self.addCleanup(setattr, nearby_items.controller, "observer_rpc", self.original_rpc)
        self.addCleanup(setattr, nearby_items.level_items, "load_level", self.original_loader)

    def use_level(self, objects):
        nearby_items.level_items.load_level = lambda level, **fields: {
            "level": level, "objects": objects, "counts": {"pickable": len(objects)}}

    def fake_game(self, *, stats, distances=None):
        distances = dict(distances or {})
        calls = []

        def fake(info, command, *, timeout=None, **fields):
            calls.append(fields.get("queries") or [])
            results = []
            for query in fields.get("queries") or []:
                name = query["name"]
                guid = query["inputs"][-1]
                if name == "GetDistanceTo":
                    value = distances.get(guid)
                    results.append({"name": name, "valid": value is not None,
                                    "value": value if value is not None else 0.0})
                elif name == "GetStatString":
                    value = stats.get(guid)
                    results.append({"name": name, "valid": value is not None,
                                    "value": value or ""})
                elif name == "ItemIsContainer":
                    results.append({"name": name, "valid": True, "value": 0})
                else:
                    raise AssertionError(f"unexpected query {name}")
            return {"ok": True, "results": results}

        nearby_items.controller.observer_rpc = fake
        return calls

    def round(self, objects, cache, *, radius=30.0, position=(0.0, 0.0, 0.0)):
        self.use_level(objects)
        return nearby_items.read_level_items(
            {"observer_socket": "/tmp/x"}, "host", "RC_Main", list(position), radius,
            set(), "7", "3", catalog=value_catalog(), cache=cache)

    def test_an_object_already_named_is_not_asked_its_name_again(self):
        objects = [{"guid": "chest", "name": "CONT_Chest_A", "template": None,
                    "position": [5.0, 0.0, 0.0]}]
        self.fake_game(stats={"chest": "FUR_Chest_Strong"}, distances={"chest": 5.0})
        cache: dict = {}
        first, first_counts = self.round(objects, cache)
        self.assertEqual(first_counts["listed"], 1)
        self.assertEqual(first[0]["row"]["stats_id"], "FUR_Chest_Strong")
        calls = self.fake_game(stats={"chest": "FUR_Chest_Strong"}, distances={"chest": 5.0})
        second, second_counts = self.round(objects, cache)
        self.assertEqual(second_counts["listed"], 1)
        self.assertEqual(second_counts["naming"], 0)
        names = [query["name"] for query in calls[0]]
        self.assertEqual(names, ["GetDistanceTo"],
                         "a named object costs one read, not two")

    def test_far_objects_are_not_asked_about(self):
        objects = [{"guid": "near", "name": "CONT_A", "template": None,
                    "position": [5.0, 0.0, 0.0]},
                   {"guid": "far", "name": "CONT_B", "template": None,
                    "position": [45.0, 0.0, 0.0]}]
        self.fake_game(stats={"near": "FUR_Chest_Strong", "far": "FUR_Chest_Strong"},
                       distances={"near": 5.0, "far": 45.0})
        units, counts = self.round(objects, {})
        self.assertEqual(counts["candidates"], 2)
        self.assertEqual([unit["row"]["guid"] for unit in units], ["near"])

    def test_an_object_the_game_does_not_answer_for_is_remembered_as_gone(self):
        objects = [{"guid": "taken", "name": "CONT_A", "template": None,
                    "position": [5.0, 0.0, 0.0]}]
        self.fake_game(stats={"taken": "FUR_Chest_Strong"}, distances={})
        cache: dict = {}
        units, counts = self.round(objects, cache)
        self.assertEqual(units, [])
        self.assertEqual(counts["missing"], 1)
        self.assertIn("taken", nearby_items.level_missing_index(cache))
        calls = self.fake_game(stats={"taken": "FUR_Chest_Strong"}, distances={})
        self.round(objects, cache)
        self.assertEqual(calls, [], "an object known to be gone is not asked about again")


class CorpseAnswerTests(unittest.TestCase):
    """One batch answers distance and death for a saved body."""

    def setUp(self):
        self.original = nearby_items.controller.observer_rpc
        self.addCleanup(setattr, nearby_items.controller, "observer_rpc", self.original)

    def test_distance_and_death_come_back_together(self):
        def fake(info, command, *, timeout=None, **fields):
            results = []
            for query in fields["queries"]:
                guid = query["inputs"][0] if query["name"] == "CharacterIsDead" \
                    else query["inputs"][1]
                if query["name"] == "GetDistanceTo":
                    results.append({"name": query["name"], "valid": True, "value": 6.5})
                else:
                    results.append({"name": query["name"], "valid": True,
                                    "value": 1 if guid == "body-1" else 0})
            return {"ok": True, "results": results}

        nearby_items.controller.observer_rpc = fake
        answers = nearby_items.corpse_answers({}, "host", ["body-1", "body-2"], "7", "3")
        self.assertEqual(answers["body-1"], (6.5, True))
        self.assertEqual(answers["body-2"], (6.5, False))


class PoolProtocolTests(unittest.TestCase):
    """The pool command is a read batch to the native side: it needs both fields."""

    def setUp(self):
        self.original = nearby_items.controller.observer_rpc
        self.addCleanup(setattr, nearby_items.controller, "observer_rpc", self.original)

    def test_the_request_carries_an_id_and_a_query_list(self):
        seen = {}

        def fake(info, command, *, timeout=None, **fields):
            seen.update(fields)
            seen["command"] = command
            return {"ok": True, "available": True, "status": "Ok",
                    "data": {"guids": ["a"], "duration_ms": 1.0}}

        nearby_items.controller.observer_rpc = fake
        guids, report = nearby_items.character_pool({}, "host", "7", "3")
        self.assertEqual(guids, ["a"])
        self.assertTrue(report["available"])
        self.assertIsInstance(seen.get("request_id"), str)
        self.assertEqual(seen.get("queries"), [{"name": "ObjectExists", "inputs": ["host"]}])


if __name__ == "__main__":
    unittest.main()
