from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import os

from player_view import PlayerPresenter


class SilentAdvice:
    """Advice stays out of the tests that are not about it: no decode, no model."""

    def __init__(self):
        self.calls = 0

    def section(self, trigger=None, inputs=None):
        self.calls += 1
        return {"status": "unavailable", "title": "建议", "items": [],
                "model": {"state": "disabled", "label": ""},
                "message": "", "note": "", "generated_at": None,
                "age_label": "", "fingerprint": ""}


class PlayerPresentationTests(unittest.TestCase):
    guid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    item = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "live").mkdir()
        names = {"characters": {self.guid: "伊凡"}, "items": {self.item: "葡萄酒"},
                 "skills": {"Target_Fortify": "强化"}, "statuses": {}, "talents": {}}
        (self.root / "live/game-names.json").write_text(json.dumps(names), encoding="utf-8")
        self.advice = SilentAdvice()
        self.presenter = PlayerPresenter(self.root, advice_engine=self.advice)
        self.state = {"connection": {"state": "offline"}, "sources": []}

    def present_record(self, kind, payload, status="available"):
        snapshot = {"source": {"kind": kind, "status": status, "recorded_at": "2026-11-01T18:00:00+08:00"}, "payload": payload}
        return self.presenter.update({}, self.state, snapshot, {"source": "record.json"}, 1)["view"]

    def test_live_frame_lists_party_and_nearby_enemies(self):
        enemy = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        self.state["connection"] = {"state": "connected"}
        self.state["live"] = {
            "epoch": "23",
            "characters_epoch": "23",
            "player_snapshot": {"available": True, "fresh": True, "guid": self.guid, "epoch": "23"},
            "characters": [
                {"guid": self.guid, "party": True, "player": True,
                 "vitality_pct": 87.5, "vitality_current": 175, "vitality_max": 200,
                 "armor_pct": 40, "physical_armor_current": 60, "physical_armor_max": 150,
                 "magic_armor_pct": 20, "magic_armor_current": 30, "magic_armor_max": 150,
                 "distance": 0},
                {"guid": enemy, "party": False, "enemy": True, "stat_name": "Human",
                 "vitality_pct": 100, "armor_pct": 0, "magic_armor_pct": 0, "distance": 7.4}],
        }
        view = self.presenter.update({}, self.state, None, {"source": None}, 1)["view"]
        self.assertEqual(view["title"], "队伍与附近")
        self.assertEqual([character["name"] for character in view["characters"]], ["伊凡"])
        self.assertEqual(view["characters"][0]["meta"], "你")
        self.assertEqual(view["characters"][0]["vitality"], {"current": 175, "max": 200, "percent": 87.5})
        self.assertEqual(view["characters"][0]["physical_armor"], {"current": 60, "max": 150, "percent": 40})
        self.assertEqual(view["characters"][0]["magic_armor"], {"current": 30, "max": 150, "percent": 20})
        self.assertEqual([character["name"] for character in view["nearby"]], ["Human"])
        self.assertEqual(view["nearby"][0]["meta"], "敌人 · 7.4 米")
        self.assertEqual(view["nearby"][0]["vitality"]["percent"], 100)
        self.assertIsNone(view["nearby"][0]["vitality"]["current"])

    def test_live_frame_does_not_claim_stale_player_sample(self):
        self.state["connection"] = {"state": "connected"}
        self.state["live"] = {
            "epoch": "23",
            "characters_epoch": "23",
            "player_snapshot": {"available": True, "fresh": False, "guid": self.guid, "epoch": "23"},
            "characters": [{"guid": self.guid, "party": True, "player": True,
                            "vitality_pct": 100, "distance": 0}],
        }
        view = self.presenter.update({}, self.state, None, {"source": None}, 1)["view"]
        self.assertEqual(view["title"], "队伍与附近")
        self.assertNotIn("尚未更新", view["notice"])

    def test_stale_live_frame_falls_back_to_the_single_host_card(self):
        self.state["connection"] = {"state": "connected"}
        self.state["live"] = {
            "epoch": "23",
            "characters_epoch": "8",
            "player_snapshot": {"available": True, "fresh": True, "guid": self.guid, "epoch": "23"},
            "characters": [{"guid": self.guid, "party": True, "player": True, "vitality_pct": 50}],
        }
        view = self.presenter.update({}, self.state, None, {"source": None}, 1)["view"]
        self.assertEqual(view["title"], "当前角色")
        self.assertEqual(view["nearby"], [])
        self.assertEqual(len(view["characters"]), 1)

    def test_offline_live_view_does_not_reuse_character_values(self):
        self.state["live"] = {"player_snapshot": {"available": True, "guid": self.guid, "vitality_pct": 99}}
        view = self.presenter.update({}, self.state, None, {"source": None}, 1)["view"]
        self.assertEqual(view["characters"], [])
        self.assertEqual(view["kind"], "empty")

    def test_zero_health_and_missing_armor_remain_distinct(self):
        view = self.present_record("character", {"guid": self.guid, "available": True,
            "data": {"vitality_current": 0, "vitality_max": 100,
                     "magic_armor_current": None, "skills": [{"id": "Target_Fortify", "activation_state": 1, "active_cooldown": 2}]}})
        character = view["characters"][0]
        self.assertEqual(character["vitality"], {"current": 0, "max": 100, "percent": 0})
        self.assertEqual(character["magic_armor"], {"current": None, "max": None, "percent": None})
        self.assertEqual(character["skills"], [{"name": "强化", "state": "冷却中", "cooldown": 2}])

    def test_the_worst_gear_is_the_lowest_level_piece(self):
        view = self.present_record("character", {"guid": self.guid, "available": True,
            "data": {"equipped": [
                {"name": "龙鳞胸甲", "slot_placement": "equipment", "slot_label": "胸甲",
                 "level": 12, "armor": 240},
                {"name": "破旧头盔", "slot_placement": "equipment", "slot_label": "头盔",
                 "level": 3, "armor": 12},
                {"name": "灵魂之戒", "slot_placement": "equipment", "slot_label": "戒指",
                 "level": 9, "armor": 0, "magic_armor": 40},
                {"name": "苹果", "slot_placement": "inventory"}]}})
        character = view["characters"][0]
        # The lowest level wins even though the helmet guards the least armour.
        self.assertEqual(character["worst_gear"]["name"], "破旧头盔")
        self.assertEqual(character["worst_gear"]["level"], 3)
        self.assertEqual(character["worst_gear"]["slot_label"], "头盔")
        self.assertEqual(character["worst_gear"]["armor"], 12)
        # Everything worn is listed, the bag is not.
        self.assertEqual([row["name"] for row in character["equipped"]],
                         ["破旧头盔", "灵魂之戒", "龙鳞胸甲"])

    def test_two_pieces_at_the_same_level_break_on_armour_then_value(self):
        view = self.present_record("character", {"guid": self.guid, "available": True,
            "data": {"equipped": [
                {"name": "镶金腰带", "slot_placement": "equipment", "slot_label": "腰带",
                 "level": 5, "armor": 30, "value": 900},
                {"name": "布腰带", "slot_placement": "equipment", "slot_label": "腰带",
                 "level": 5, "armor": 30, "value": 10},
                {"name": "铁腰带", "slot_placement": "equipment", "slot_label": "腰带",
                 "level": 5, "armor": 20, "value": 400}]}})
        self.assertEqual(view["characters"][0]["worst_gear"]["name"], "铁腰带")

    def test_a_nearby_merchant_reports_its_gear_as_unread(self):
        view = self.live_frame([
            {"guid": "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "party": False,
             "stat_name": "Merchant", "distance": 4.0, "statuses_read": True, "statuses": []},
        ])
        merchant = view["nearby"][0]
        # The frame carries no equipment: say so instead of leaving it blank or
        # assuming there is nothing worth stealing.
        self.assertEqual(merchant["gear_known"], False)
        self.assertNotIn("equipped", merchant)
        self.assertNotIn("worst_gear", merchant)

    def test_a_nearby_enemy_uses_the_same_worst_gear_rule_when_the_frame_has_it(self):
        view = self.live_frame([
            {"guid": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee", "party": False, "enemy": True,
             "stat_name": "Raider", "distance": 6.0, "statuses_read": True, "statuses": [],
             "equipped": [{"name": "锈剑", "slot_placement": "equipment", "slot_label": "主手",
                           "level": 2, "armor": 0, "value": 30},
                          {"name": "皮甲", "slot_placement": "equipment", "slot_label": "胸甲",
                           "level": 9, "armor": 80}]},
        ])
        raider = view["nearby"][0]
        self.assertEqual(raider["gear_known"], True)
        self.assertEqual(raider["worst_gear"]["name"], "锈剑")
        self.assertEqual(raider["worst_gear"]["slot_label"], "主手")

    def test_a_worn_piece_without_a_level_is_listed_but_not_ranked(self):
        view = self.present_record("character", {"guid": self.guid, "available": True,
            "data": {"equipped": [{"name": "神秘披风", "slot_placement": "equipment"},
                                  {"name": "布靴", "slot_placement": "equipment",
                                   "slot_label": "靴子", "armor": 20, "armor_basis": "base"}]}})
        character = view["characters"][0]
        # No slot and no level: nothing to show.  A slot without a level is shown,
        # because the save really does not record the item's level.
        self.assertEqual([row["name"] for row in character["equipped"]], ["布靴"])
        self.assertTrue(character["equipped"][0]["level_missing"])
        self.assertEqual(character["equipped"][0]["armor_basis"], "base")
        # "Most worth replacing" is a level claim, so it is not made.
        self.assertNotIn("worst_gear", character)
        self.assertIn("等级", character["gear_note"])

    def test_the_worst_gear_line_names_only_what_is_known(self):
        view = self.present_record("character", {"guid": self.guid, "available": True,
            "data": {"equipped": [{"name": "破旧头盔", "slot_placement": "equipment",
                                    "level": 3}]}})
        worst = view["characters"][0]["worst_gear"]
        self.assertEqual(worst["level"], 3)
        self.assertNotIn("armor", worst)
        self.assertNotIn("slot_label", worst)

    def test_an_unnamed_talent_keeps_the_game_id_with_a_pending_mark(self):
        rows = [{"name": "CharacterHasTalent", "inputs": [self.guid, "FiveStarRestaurant"],
                 "valid": True, "value": 1}]
        view = self.present_record("queries", {"results": rows})
        talent = view["characters"][0]["talents"][0]
        # The id is the game's own text; the page marks it with a quiet "?" rather
        # than printing a "天赋名称尚未读取" placeholder.
        self.assertEqual(talent["name"], "FiveStarRestaurant")
        self.assertEqual(talent["name_pending"], True)

    def test_a_character_without_a_localised_name_falls_back_to_the_game_string(self):
        guid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        self.state["connection"] = {"state": "connected"}
        self.state["live"] = {
            "epoch": "23", "characters_epoch": "23",
            "player_snapshot": {"available": True, "fresh": True, "guid": self.guid, "epoch": "23"},
            "characters": [{"guid": guid, "party": False, "stat_name": "RC_Humans_Commoner",
                            "distance": 3.0, "statuses_read": False}],
        }
        view = self.presenter.update({}, self.state, None, {"source": None}, 1)["view"]
        neighbour = view["nearby"][0]
        self.assertEqual(neighbour["name"], "RC_Humans_Commoner")
        self.assertTrue(neighbour["name_pending"])

    def test_equipment_from_the_party_record_reaches_the_live_card(self):
        self.state["connection"] = {"state": "connected"}
        self.state["live"] = {
            "epoch": "23", "characters_epoch": "23",
            "player_snapshot": {"available": True, "fresh": True, "guid": self.guid, "epoch": "23"},
            "characters": [{"guid": self.guid, "party": True, "player": True, "distance": 0}],
        }
        self.state["party_record"] = {
            "source": {"id": "party-latest.json", "size": 10, "recorded_at": "2026-11-29T00:00:00+08:00"},
            "payload": {"available": True, "complete": True, "results": [], "equipped": {
                self.guid: [{"guid": self.item, "slot": 1, "slot_label": "胸甲",
                             "slot_placement": "equipment", "armor": 90, "armor_basis": "base",
                             "rarity": "Rare", "level_basis": "unreadable"}]}},
        }
        view = self.presenter.update({}, self.state, None, {"source": None}, 1)["view"]
        character = view["characters"][0]
        self.assertEqual(character["name"], "伊凡")
        self.assertTrue(character["gear_known"])
        row = character["equipped"][0]
        self.assertEqual(row["slot_label"], "胸甲")
        self.assertEqual(row["armor"], 90)
        self.assertEqual(row["armor_basis"], "base")
        self.assertTrue(row["level_missing"])
        self.assertNotIn("worst_gear", character)
        self.assertIn("等级", character["gear_note"])

    def test_failed_record_does_not_present_residual_values(self):
        view = self.present_record("character", {"guid": self.guid, "available": False,
            "data": {"vitality_current": 99, "vitality_max": 100}})
        self.assertEqual(view["characters"], [])
        self.assertEqual(view["kind"], "empty")

    def test_inventory_preserves_zero_without_showing_identifiers(self):
        view = self.present_record("inventory", {"guid": self.guid, "available": True,
            "data": {"items": [{"guid": self.item, "container_guid": self.guid, "amount": 0}], "containers": []}})
        self.assertEqual(view["items"][0]["quantity"], 0)
        self.assertEqual(view["items"][0]["name"], "葡萄酒")
        self.assertNotIn(self.guid, view["items"][0]["container"])
        self.assertNotIn(self.guid, view["title"])

    def test_effective_attributes_take_precedence_over_base_values(self):
        rows = [{"name": name, "inputs": [self.guid, "Strength"], "valid": True, "value": value}
                for name, value in [("CharacterGetAttribute", 19), ("CharacterGetBaseAttribute", 17)]]
        view = self.present_record("queries", {"results": rows})
        self.assertEqual(view["characters"][0]["attributes"], [{"label": "力量", "value": 19}])


    # ------------------------------------------------------------------ #
    # Nearby items panel
    # ------------------------------------------------------------------ #

    def write_items_record(self, payload):
        state = self.root / "state"
        state.mkdir(exist_ok=True)
        (state / "nearby-items.json").write_text(json.dumps(payload), encoding="utf-8")

    @staticmethod
    def items_record(**changes):
        record = {
            "schema": "dos2-nearby-items/1",
            "published_at": "2026-11-27T23:56:08+08:00",
            "save_modified_at": "2026-11-26T23:56:38+08:00",
            "radius_m": 30.0,
            "status": "ok",
            "counts": {"within_radius": 2, "high_value_within_radius": 1, "items_on_level": 58,
                       "distances_from_game": 0, "corpses": 1, "corpse_items": 1},
            "items": [
                {"guid": "11111111-1111-4111-8111-111111111111", "name": "气之本源",
                 "name_kind": "localized", "distance": 5.2, "distance_source": "save",
                 "high_value": True, "tier_label": "点名类别", "value": 30, "amount": 1,
                 "container": False, "origin": "ground", "location": "", "within_radius": True},
                {"guid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", "name": "苹果",
                 "name_kind": "localized", "distance": 9.3, "distance_source": "save",
                 "high_value": False, "tier_label": "", "value": 2, "amount": 1,
                 "container": False, "origin": "ground", "location": "", "within_radius": True},
            ],
            "corpse_note": "尸体上的物品要游戏运行才能确认死亡状态；本次没有连接游戏，所以没有列。",
            "nearest_outside": None,
            "note": "候选来自最近一次存档",
        }
        record.update(changes)
        return record

    def live_view(self):
        self.state["connection"] = {"state": "offline"}
        return self.presenter.update({}, self.state, None, {"source": None}, 1)["view"]

    def live_frame(self, nearby):
        self.state["connection"] = {"state": "connected"}
        self.state["live"] = {
            "epoch": "23", "characters_epoch": "23",
            "player_snapshot": {"available": True, "fresh": True, "guid": self.guid, "epoch": "23"},
            "characters": [{"guid": self.guid, "party": True, "player": True,
                            "vitality_pct": 100, "distance": 0}] + nearby,
        }
        return self.presenter.update({}, self.state, None, {"source": None}, 1)["view"]

    def test_the_live_view_says_the_turn_order_is_not_readable(self):
        view = self.live_frame([])
        self.assertIn("战斗回合与出手顺序现在读不到", view["combat_note"])
        self.assertIn("下次启动", view["combat_note"])

    def test_a_combat_status_on_a_nearby_character_marks_a_fight(self):
        view = self.live_frame([
            {"guid": "cccccccc-cccc-cccc-cccc-cccccccccccc", "party": False, "enemy": True,
             "stat_name": "Voidwoken", "distance": 4.0, "statuses_read": True,
             "statuses": ["COMBAT"]},
        ])
        self.assertEqual(view["combat"]["known"], True)
        self.assertEqual(view["combat"]["in_combat"], True)
        self.assertIn("COMBAT", view["combat"]["evidence"])

    def test_without_a_combat_status_the_fight_stays_unknown(self):
        # Nothing near, or nobody near fighting: the page must not claim either state.
        view = self.live_frame([])
        self.assertEqual(view["combat"]["known"], False)
        self.assertIsNone(view["combat"]["in_combat"])
        self.assertIn("看不出是否在战斗中", view["combat"]["evidence"])

    def test_a_saved_record_reports_the_fight_as_unknown(self):
        view = self.present_record("inventory", {"guid": self.guid, "data": {"items": []}})
        self.assertEqual(view["combat"]["known"], False)
        self.assertIsNone(view["combat"]["in_combat"])

    def test_status_turns_are_kept_and_permanent_ones_are_not_counted(self):
        rows = [{"name": "HasActiveStatus", "inputs": [self.guid, "BURNING"], "valid": True, "value": 1},
                {"name": "GetStatusTurns", "inputs": [self.guid, "BURNING"], "valid": True, "value": 3},
                {"name": "HasActiveStatus", "inputs": [self.guid, "DYING"], "valid": True, "value": 1},
                {"name": "GetStatusTurns", "inputs": [self.guid, "DYING"], "valid": True, "value": -1}]
        view = self.present_record("queries", {"results": rows})
        statuses = view["characters"][0]["statuses"]
        # No mapping for these ids in the test names file: placeholders, grey in the page.
        self.assertEqual([status.get("turns") for status in statuses], [3, None])
        self.assertEqual(statuses[0]["name_pending"], True)
        self.assertTrue(all(status.get("turns") != -1 for status in statuses))

    def test_a_localisation_module_names_statuses_and_talents(self):
        (self.root / "live/game_text.py").write_text(
            "def status_name(identifier):\n"
            "    return {'BURNING': '炙热'}.get(identifier, '')\n\n"
            "def talent_name(identifier):\n"
            "    return {'Talent_Opportunist': '机会主义'}.get(identifier, '')\n",
            encoding="utf-8")
        rows = [{"name": "HasActiveStatus", "inputs": [self.guid, "BURNING"], "valid": True, "value": 1},
                {"name": "CharacterHasTalent", "inputs": [self.guid, "Talent_Opportunist"],
                 "valid": True, "value": 1}]
        view = self.present_record("queries", {"results": rows})
        character = view["characters"][0]
        self.assertEqual([status["name"] for status in character["statuses"]], ["炙热"])
        self.assertNotIn("name_pending", character["statuses"][0])
        self.assertEqual([talent["name"] for talent in character["talents"]], ["机会主义"])

    def test_a_broken_localisation_module_leaves_the_original_text(self):
        (self.root / "live/game_text.py").write_text(
            "def status_name(identifier):\n    raise RuntimeError('half written')\n", encoding="utf-8")
        rows = [{"name": "HasActiveStatus", "inputs": [self.guid, "BURNING"], "valid": True, "value": 1}]
        view = self.present_record("queries", {"results": rows})
        status = view["characters"][0]["statuses"][0]
        # No name from either table: the page keeps the game's own text and marks
        # it with a quiet "?" instead of a placeholder sentence.
        self.assertEqual(status["name"], "BURNING")
        self.assertEqual(status["name_pending"], True)
        self.assertNotIn("名称尚未读取", status["name"])

    def test_a_saved_record_carries_no_combat_note(self):
        view = self.present_record("inventory", {"guid": self.guid, "data": {"items": []}})
        self.assertEqual(view["combat_note"], "")

    def test_each_character_carries_its_dead_flag(self):
        view = self.live_frame([
            {"guid": "cccccccc-cccc-cccc-cccc-cccccccccccc", "party": False,
             "enemy": True, "stat_name": "Scarecrow", "vitality_pct": 0, "distance": 5.0},
            {"guid": "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "party": False,
             "enemy": True, "dead": True, "stat_name": "Scarecrow", "distance": 9.0},
        ])
        by_name = {entry["key"]: entry for entry in view["nearby"]}
        self.assertFalse(by_name["cccccccc-cccc-cccc-cccc-cccccccccccc"]["dead"])
        self.assertTrue(by_name["dddddddd-dddd-4ddd-8ddd-dddddddddddd"]["dead"])
        self.assertIn("已倒下", by_name["dddddddd-dddd-4ddd-8ddd-dddddddddddd"]["meta"])

    def test_no_note_when_an_enemy_is_listed(self):
        view = self.live_frame([{"guid": "cccccccc-cccc-cccc-cccc-cccccccccccc",
                                 "party": False, "enemy": True, "stat_name": "Human",
                                 "vitality_pct": 100, "distance": 7.4}])
        self.assertEqual(view["nearby_note"], "")

    def test_the_nearby_note_counts_the_saved_characters(self):
        state_dir = self.root / "state"
        state_dir.mkdir(exist_ok=True)
        (state_dir / "nearby-keeper.json").write_text(
            json.dumps({"measured": 191, "within_30": 1,
                        "applied_at": "2026-11-28T15:49:53+08:00"}), encoding="utf-8")
        view = self.live_frame([])
        self.assertIn("191", view["nearby_note"])
        self.assertIn("30 米内 1 个", view["nearby_note"])
        self.assertIn("不在存档里", view["nearby_note"])

    def test_the_note_says_the_pool_decides_the_list(self):
        state_dir = self.root / "state"
        state_dir.mkdir(exist_ok=True)
        (state_dir / "nearby-keeper.json").write_text(
            json.dumps({"measured": 191, "within_30": 0,
                        "characters_source": "pool",
                        "character_pool": {"status": "Ok", "guid_count": 191}}),
            encoding="utf-8")
        view = self.live_frame([])
        self.assertIn("组件池", view["nearby_note"])
        self.assertIn("191", view["nearby_note"])
        # The old blind-spot sentence is wrong once the pool answers.
        self.assertNotIn("不在存档里", view["nearby_note"])
        self.assertIn("组件池", view["notice"])

    def test_a_failed_pool_read_is_named_in_the_note(self):
        state_dir = self.root / "state"
        state_dir.mkdir(exist_ok=True)
        (state_dir / "nearby-keeper.json").write_text(
            json.dumps({"measured": 191, "within_30": 0, "characters_source": "save",
                        "character_pool": {"status": "HostNotFound"}}),
            encoding="utf-8")
        view = self.live_frame([])
        self.assertIn("组件池这次没读成", view["nearby_note"])
        self.assertIn("HostNotFound", view["nearby_note"])
        self.assertIn("退回存档加脚本", view["nearby_note"])

    def test_the_note_still_reads_without_a_keeper_state(self):
        view = self.live_frame([])
        self.assertIn("不在存档里", view["nearby_note"])
        self.assertNotIn("量了", view["nearby_note"])

    def test_nearby_items_list_keeps_distance_order_and_marks_high_value(self):
        self.write_items_record(self.items_record())
        section = self.live_view()["nearby_items"]
        self.assertEqual(section["status"], "ok")
        self.assertEqual([item["name"] for item in section["items"]], ["气之本源", "苹果"])
        self.assertEqual(section["items"][0]["tier"], "high")
        self.assertEqual(section["items"][0]["meta"], "点名类别 · 5.2 米")
        self.assertEqual(section["items"][1]["tier"], "normal")
        self.assertEqual(section["counts"], {"within": 2, "high_value": 1, "gatherable": 0,
                                             "containers": 0, "corpse_items": 0,
                                             "corpses": 1, "on_level": 58})
        self.assertEqual(section["distance_source"], "save")
        self.assertIn("保存间隔", section["note"])

    def test_a_ranked_payload_keeps_its_own_order(self):
        record = self.items_record()
        # The nearby-items branch publishes rank, rank_reason and pickable; the
        # page paints the rows in the order it receives, so player_view must not
        # sort them again by distance (5.2 m would jump back above 9.3 m).
        record["items"] = [
            dict(record["items"][1], rank=2, rank_reason="配方材料", pickable=False),
            dict(record["items"][0], rank=1, rank_reason="任务物品", pickable=True),
        ]
        self.write_items_record(record)
        section = self.live_view()["nearby_items"]
        self.assertEqual([row["name"] for row in section["all_items"]], ["苹果", "气之本源"])
        self.assertEqual([row["rank"] for row in section["all_items"]], [2, 1])
        self.assertEqual(section["all_items"][1]["rank_reason"], "任务物品")
        self.assertEqual([row["pickable"] for row in section["all_items"]], [False, True])

    def test_items_outside_the_radius_read_as_nothing_nearby(self):
        record = self.items_record()
        record["items"] = [dict(item, within_radius=False) for item in record["items"]]
        record["nearest_outside"] = {"name": "纸张", "distance": 65.6}
        self.write_items_record(record)
        section = self.live_view()["nearby_items"]
        self.assertEqual(section["status"], "empty")
        self.assertEqual(section["items"], [])
        self.assertIn("没有可拾取物品", section["message"])
        # The rows are still there for the "whole level" toggle, nearest first,
        # and the hint names the closest ones instead of only "something".
        self.assertEqual([row["name"] for row in section["all_items"]], ["气之本源", "苹果"])
        self.assertIn("存档里最近的几件", section["hint"])
        self.assertIn("气之本源 5.2 米", section["hint"])
        self.assertNotIn("还没读到", section["message"])

    def test_an_empty_panel_says_what_the_level_file_knows(self):
        record = self.items_record()
        record["items"] = [dict(item, within_radius=False) for item in record["items"]]
        record["level_items"] = {"objects": 36204, "pickable": 4139, "candidates": 71,
                                 "missing": 12, "scenery": 20, "listed": 0,
                                 "outside": 0, "coarse_radius": 50.0}
        self.write_items_record(record)
        section = self.live_view()["nearby_items"]
        self.assertIn("36204 件", section["hint"])
        self.assertIn("4139 件", section["hint"])
        self.assertIn("71 件候选", section["hint"])
        self.assertIn("12 件已经不在原地", section["hint"])
        # One sentence about the save, quoted by the report as well.
        self.assertIn("存档只写被搬动、打开或拿走的物件", section["note"])
        self.assertNotIn("丢件", section["note"])

    def test_level_items_are_listed_as_ground_rows(self):
        record = self.items_record()
        record["level_items"] = {"objects": 36204, "pickable": 4139, "candidates": 71,
                                 "missing": 12, "scenery": 20, "listed": 1,
                                 "outside": 0, "coarse_radius": 50.0}
        record["items"] = record["items"] + [
            {"guid": "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "name": "花瓶",
             "name_kind": "localized", "distance": 2.5, "distance_source": "osiris",
             "high_value": False, "tier_label": "", "value": 0, "amount": None,
             "container": False, "origin": "ground", "location": "",
             "within_radius": True}]
        self.write_items_record(record)
        section = self.live_view()["nearby_items"]
        self.assertEqual(section["status"], "ok")
        self.assertIn("花瓶", [row["name"] for row in section["items"]])
        self.assertIn("存档只写被搬动、打开或拿走的物件", section["note"])

    def test_an_empty_corpse_list_says_where_the_nearest_body_is(self):
        record = self.items_record()
        record["counts"] = dict(record["counts"], corpses_dead=4)
        record["nearest_corpse"] = {"guid": "body", "distance": 67.61,
                                    "within_radius": False, "save_item_count": 1}
        self.write_items_record(record)
        section = self.live_view()["nearby_items"]
        self.assertIn("4 具尸体", section["note"])
        self.assertIn("67.6 米外", section["note"])

    def test_a_pool_only_body_says_where_its_row_came_from(self):
        record = self.items_record()
        record["counts"] = dict(record["counts"], corpses_dead=2, corpses_from_pool=2)
        record["character_pool"] = {"status": "Ok", "guid_count": 41,
                                    "stable_passes": 2}
        record["items"] = record["items"] + [
            {"guid": "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "name": "旧剑",
             "name_kind": "type", "distance": 5.0, "distance_source": "osiris",
             "high_value": False, "tier_label": "", "value": 20, "amount": 1,
             "container": False, "origin": "corpse", "location": "尸体上",
             "within_radius": True}]
        self.write_items_record(record)
        section = self.live_view()["nearby_items"]
        self.assertIn("2 具只存在于游戏内存里", section["note"])
        self.assertIn("组件池", section["note"])

    def test_a_corpse_row_is_not_hidden_by_the_body_distance_note(self):
        record = self.items_record()
        record["counts"] = dict(record["counts"], corpses_dead=1)
        record["nearest_corpse"] = {"guid": "body", "distance": 6.0,
                                    "within_radius": True, "save_item_count": 1}
        record["items"] = record["items"] + [
            {"guid": "cccccccc-cccc-4ccc-8ccc-cccccccccccc", "name": "匕首",
             "name_kind": "localized", "distance": 6.0, "distance_source": "osiris",
             "high_value": False, "tier_label": "", "value": 20, "amount": 1,
             "container": False, "origin": "corpse", "location": "尸体上",
             "within_radius": True}]
        self.write_items_record(record)
        section = self.live_view()["nearby_items"]
        self.assertEqual(section["counts"]["corpse_items"], 1)
        self.assertNotIn("最近的一具在", section["note"])

    def test_recipe_products_name_the_finished_item(self):
        record = self.items_record()
        record["items"] = [
            {"guid": "55555555-5555-4555-8555-555555555555", "name": "桶",
             "name_kind": "localized", "distance": 18.6, "distance_source": "osiris",
             "high_value": False, "tier_label": "", "value": 0, "amount": None,
             "container": True, "origin": "ground", "location": "", "within_radius": True,
             "craftable": True,
             "recipes": {"as_material": ["损坏的油泵 + 桶 → 油桶"], "as_result": [],
                         "material_total": 1, "result_total": 0}},
            {"guid": "66666666-6666-4666-8666-666666666666", "name": "恋人间的争吵",
             "name_kind": "localized", "distance": 25.4, "distance_source": "save",
             "high_value": True, "tier_label": "唯一装备", "value": 240, "amount": 1,
             "container": False, "origin": "ground", "location": "", "within_radius": True,
             "craftable": True,
             "recipes": {"as_material": ["恋人间的争吵 + 磨刀石 → 悔恨",
                                          "恋人间的争吵 + 精油 → 懊悔"],
                         "as_result": [], "material_total": 2, "result_total": 0}},
        ]
        self.write_items_record(record)
        section = self.live_view()["nearby_items"]
        barrel, quarrel = section["items"]
        # The tile writes the product name next to the item, not just "craftable".
        self.assertEqual(barrel["craft_product"], "油桶")
        self.assertEqual(barrel["craft_products"], ["油桶"])
        # Two recipes: the first product names the tile, both are kept for the drawer.
        self.assertEqual(quarrel["craft_product"], "悔恨")
        self.assertEqual(quarrel["craft_products"], ["悔恨", "懊悔"])

    def test_an_item_that_is_the_product_names_itself(self):
        record = self.items_record()
        record["items"] = [
            {"guid": "77777777-7777-4777-8777-777777777777", "name": "油桶",
             "name_kind": "localized", "distance": 8.5, "distance_source": "osiris",
             "high_value": False, "tier_label": "", "value": 0, "amount": None,
             "container": False, "origin": "ground", "location": "", "within_radius": True,
             "craftable": True,
             "recipes": {"as_material": [], "as_result": ["损坏的油泵 + 桶 → 油桶"],
                         "material_total": 0, "result_total": 1}},
        ]
        self.write_items_record(record)
        item = self.live_view()["nearby_items"]["items"][0]
        self.assertEqual(item["craft_product"], "油桶")

    def test_a_missing_record_reads_as_not_yet_read(self):
        section = self.live_view()["nearby_items"]
        self.assertEqual(section["status"], "unavailable")
        self.assertIn("还没读到", section["message"])
        self.assertNotIn("没有可拾取物品", section["message"])

    def test_item_age_is_stated_so_a_snapshot_is_not_read_as_live(self):
        self.write_items_record(self.items_record())
        section = self.live_view()["nearby_items"]
        self.assertIsNotNone(section["age_seconds"])
        self.assertTrue(section["age_label"])

    def test_browsing_a_saved_record_does_not_show_the_live_item_panel(self):
        self.write_items_record(self.items_record())
        view = self.present_record("inventory", {"guid": self.guid, "data": {"items": []}})
        self.assertIsNone(view["nearby_items"])

    def test_game_distances_are_labelled_as_such(self):
        record = self.items_record()
        record["counts"] = dict(record["counts"], distances_from_game=2)
        self.write_items_record(record)
        section = self.live_view()["nearby_items"]
        self.assertEqual(section["distance_source"], "osiris")
        self.assertEqual(section["from_game"], 2)

    def test_container_and_corpse_items_say_where_they_came_from(self):
        record = self.items_record()
        record["items"] = [
            {"guid": "44444444-4444-4444-8444-444444444444", "name": "远古腰带",
             "name_kind": "localized", "distance": 6.4, "distance_source": "osiris",
             "high_value": True, "tier_label": "唯一装备", "value": 3700, "amount": 1,
             "container": False, "origin": "corpse", "location": "尸体上", "within_radius": True},
            {"guid": "22222222-2222-4222-8222-222222222222", "name": "箱子", "name_kind": "localized",
             "distance": 12.4, "distance_source": "save", "high_value": False, "tier_label": "",
             "value": 0, "amount": None, "container": True, "origin": "ground", "location": "",
             "within_radius": True},
            {"guid": "33333333-3333-4333-8333-333333333333", "name": "钻石", "name_kind": "localized",
             "distance": 12.4, "distance_source": "save", "high_value": True, "tier_label": "贵重",
             "value": 800, "amount": 1, "container": False, "origin": "container",
             "location": "在箱子里 · 共 6 件", "within_radius": True},
        ]
        record["counts"] = dict(record["counts"], within_radius=3, high_value_within_radius=2,
                                corpse_items=1, corpses=1)
        self.write_items_record(record)
        section = self.live_view()["nearby_items"]
        # the published order is already distance-sorted, and the panel keeps it
        self.assertEqual([item["origin"] for item in section["items"]],
                         ["corpse", "ground", "container"])
        self.assertEqual([item["distance"] for item in section["items"]], [6.4, 12.4, 12.4])
        by_name = {item["name"]: item for item in section["items"]}
        self.assertEqual(by_name["箱子"]["meta"], "容器 · 12.4 米")
        self.assertEqual(by_name["钻石"]["meta"], "贵重 · 在箱子里 · 共 6 件 · 12.4 米")
        self.assertEqual(by_name["远古腰带"]["meta"], "唯一装备 · 尸体上 · 6.4 米")
        self.assertEqual(by_name["远古腰带"]["location"], "尸体上")
        self.assertEqual(section["counts"]["corpses"], 1)
        self.assertIn("尸体上的物品", section["note"])

    def test_gatherable_rows_carry_their_label_and_are_counted(self):
        record = self.items_record()
        record["items"] = [
            {"guid": "55555555-5555-4555-8555-555555555555", "name": "接骨木花",
             "name_kind": "localized", "distance": 4.1, "distance_source": "save",
             "high_value": False, "tier_label": "", "value": 30, "amount": 1,
             "container": False, "origin": "ground", "location": "",
             "within_radius": True, "gatherable": True, "gather_kind": "herb",
             "gather_label": "药材"},
            {"guid": "66666666-6666-4666-8666-666666666666", "name": "小面包菇",
             "name_kind": "localized", "distance": 7.5, "distance_source": "save",
             "high_value": False, "tier_label": "", "value": 30, "amount": 2,
             "container": False, "origin": "ground", "location": "",
             "within_radius": True, "gatherable": True, "gather_kind": "mushroom",
             "gather_label": "蘑菇"},
            {"guid": "77777777-7777-4777-8777-777777777777", "name": "鲱鱼",
             "name_kind": "localized", "distance": 40.0, "distance_source": "save",
             "high_value": False, "tier_label": "", "value": 1, "amount": 1,
             "container": False, "origin": "ground", "location": "",
             "within_radius": False, "gatherable": True, "gather_kind": "fish",
             "gather_label": "鱼"},
        ]
        self.write_items_record(record)
        section = self.live_view()["nearby_items"]
        self.assertEqual([item["gather_label"] for item in section["items"]], ["药材", "蘑菇"])
        self.assertEqual([item["gather_kind"] for item in section["items"]], ["herb", "mushroom"])
        self.assertTrue(all(item["gatherable"] for item in section["items"]))
        # only the two inside the radius are counted, matching the rest of the panel
        self.assertEqual(section["counts"]["gatherable"], 2)

    def test_an_old_publisher_payload_reads_as_not_gatherable(self):
        self.write_items_record(self.items_record())
        section = self.live_view()["nearby_items"]
        self.assertEqual(section["counts"]["gatherable"], 0)
        self.assertTrue(all(item["gatherable"] is False for item in section["items"]))
        self.assertTrue(all(item["gather_label"] == "" for item in section["items"]))
        self.assertTrue(all(item["gather_kind"] is None for item in section["items"]))

    def test_a_corrupt_record_does_not_take_the_page_down(self):
        (self.root / "state").mkdir(exist_ok=True)
        (self.root / "state/nearby-items.json").write_text("{not json", encoding="utf-8")
        section = self.live_view()["nearby_items"]
        self.assertEqual(section["status"], "unavailable")


    def test_negative_and_failed_quest_updates_are_not_presented_as_progress(self):
        journal = {"quest_update_index": [
            {"quest_id": "quest", "update_id": key, "quest_titles": [{"display_text": "强力觉醒"}],
             "state_description": {"display_text": text}}
            for key, text in [("found", "已找到导师。"), ("ritual", "已完成仪式。")]]}
        (self.root / "live/journal_catalog.json").write_text(json.dumps(journal), encoding="utf-8")
        rows = [
            {"name": "QuestHasUpdate", "inputs": [self.guid, "quest", "found"], "valid": True, "value": 1},
            {"name": "QuestHasUpdate", "inputs": [self.guid, "quest", "ritual"], "valid": True, "value": 0},
            {"name": "QuestIsClosed", "inputs": [self.guid, "quest"], "valid": False, "value": 1}]
        view = self.present_record("queries", {"results": rows})
        self.assertEqual(view["quests"], [{"key": "quest", "title": "强力觉醒", "state": "进展已记录", "updates": ["已找到导师。"]}])


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------------------------------------- #
# Advice column
# --------------------------------------------------------------------------- #

IVAN = "ad9a3327-4456-42a7-9bf4-7ad60cc9e54f"
SHADHA = "019e266d-2d45-4818-a778-2cebffdcd743"


def advice_summary(**changes):
    state = {
        "schema": "dos2-advice-state/1",
        "generated_at": "2026-11-28T13:00:00+08:00",
        "save": {"name": "QuickSave_5", "file": "QuickSave_5.lsv"},
        "location": {"level": "RC_Main", "level_zh": "死神海岸（第二幕）", "position": [401.3, 12.0, 743.6]},
        "combat": {"in_combat": True, "evidence": "队伍成员身上有 COMBAT 状态", "turn": None},
        "party": [
            {"guid": IVAN, "name": "伊凡·本-梅兹", "vitality": 837, "max_vitality": 837,
             "vitality_percent": 100.0, "armor": 642, "magic_armor": 393, "action_points": 2,
             "statuses": [{"id": "COMBAT", "name": "战斗中"},
                          {"id": "PERMANENT_DECAY", "name": "腐烂"}]},
        ],
        "quests": {"active_total": 63, "recently_advanced": []},
        "nearby": {"radius_m": 35.0,
                   "items": [{"name": "凯姆的日志", "distance_m": 13.2, "quest_item": True,
                              "high_value": False, "origin": "ground"}],
                   "characters": [{"guid": SHADHA, "name": None, "distance_m": 12.5}]},
        "knowledge": [],
        "compact": "位置：RC_Main = 死神海岸（第二幕）",
        "fingerprint": "f" * 64,
    }
    state.update(changes)
    return state


class FakeAdviceModel:
    """Stands in for live/advice_model.py: same interface, no network."""

    def __init__(self, rows=None, status="ok", available=True, fail_first=0):
        self.rows = rows if rows is not None else [
            {"level": "info", "title": "先控住弓手再收尾", "text": "弓手这一轮还能行动。",
             "basis": ["队伍摘要：敌人在 7 米内"]}]
        self.status = status
        self.available_flag = available
        self.fail_first = fail_first
        self.calls = 0
        self.summaries = []

    def available(self):
        return self.available_flag

    def ask(self, summary, timeout=None):
        self.calls += 1
        self.summaries.append(summary)
        if self.calls <= self.fail_first:
            return {"status": "unavailable", "advice": [], "usage": {}, "duration_s": 0.1}
        if self.status != "ok":
            return {"status": self.status, "advice": [], "usage": {}, "duration_s": 0.1}
        return {"status": "ok", "advice": self.rows,
                "usage": {"input_tokens": 900, "output_tokens": 120, "model": "fake"},
                "duration_s": 0.1}


class AdvicePanelTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "live").mkdir()
        (self.root / "live/game-names.json").write_text(
            json.dumps({"characters": {IVAN: "伊凡", SHADHA: "萨德哈"}, "items": {}, "skills": {},
                        "statuses": {}, "talents": {}}), encoding="utf-8")
        tables = self.root / "tables"
        tables.mkdir()
        (tables / "status_effects.json").write_text(json.dumps({
            "PERMANENT_DECAY": {"zh_name": "腐烂", "status_type": "DECAYING_TOUCH",
                                "healing_becomes_damage": {"value": True},
                                "removes": [{"kind": "skill", "id": "Target_CleanseWounds",
                                             "zh_name": "清洗伤口"}]}}, ensure_ascii=False),
            encoding="utf-8")
        (tables / "quest_npc.json").write_text(json.dumps({"by_character_guid": {SHADHA: {
            "guid": SHADHA, "display_zh": "萨德哈",
            "quests": [{"quest_id": "RC_X", "update_id": "Killed", "quest_title_zh": "蜥蜴人的噩梦",
                        "update_text_zh": "萨德哈已死。"}]}}}, ensure_ascii=False), encoding="utf-8")
        saved = os.environ.get("DOS2_ADVISOR_TABLES")
        self.addCleanup(lambda: os.environ.__setitem__("DOS2_ADVISOR_TABLES", saved)
                        if saved is not None else os.environ.pop("DOS2_ADVISOR_TABLES", None))
        os.environ["DOS2_ADVISOR_TABLES"] = str(tables)

        self.now = 1000.0
        self.summary = advice_summary()
        self.summary_calls = []
        self.model = FakeAdviceModel()
        self.engine = self.make_engine(self.model)
        self.presenter = PlayerPresenter(self.root, advice_engine=self.engine)
        self.state = {"connection": {"state": "offline"}, "sources": []}

    def builder(self, project, *, cache=None, live_statuses=None, sources=None, **kwargs):
        self.summary_calls.append({"project": project, "live_statuses": live_statuses,
                                   "sources": sources, "kwargs": kwargs})
        return json.loads(json.dumps(self.summary))

    def make_engine(self, model):
        import player_view
        return player_view.AdviceEngine(self.root, builder=self.builder, model=lambda: model,
                                        clock=lambda: self.now, retry_delay=0)

    def live_view(self):
        return self.presenter.update({}, self.state, None, {"source": None}, 1)["view"]

    # -- the section itself -------------------------------------------------- #

    def test_the_view_carries_an_advice_section(self):
        view = self.live_view()
        self.assertIn("advice", view)
        self.assertEqual(view["advice"]["status"], "loading")
        section = self.engine.wait(10)
        self.assertEqual(section["title"], "建议")
        self.assertIn(section["status"], ("ok", "empty"))
        json.dumps(section)  # the WebSocket path serialises it

    def test_rules_run_even_when_no_model_is_configured(self):
        engine = self.make_engine(None)
        self.engine = engine
        self.presenter = PlayerPresenter(self.root, advice_engine=engine)
        self.live_view()
        section = engine.wait(10)
        self.assertEqual(section["model"]["state"], "disabled")
        self.assertIn("规则判断", section["model"]["label"])
        self.assertTrue(section["items"])
        self.assertTrue(all(item["source"] == "rules" for item in section["items"]))
        self.assertTrue(any("腐烂" in item["title"] for item in section["items"]))

    def test_a_working_model_adds_its_rows_after_the_rule_rows(self):
        self.summary["nearby"]["items"] = []
        self.live_view()
        section = self.engine.wait(10)
        self.assertEqual(section["model"]["state"], "ok")
        self.assertEqual(section["model"]["label"], "")
        self.assertEqual([item["source"] for item in section["items"]],
                         ["rules", "rules", "model"])
        self.assertEqual(section["items"][-1]["title"], "先控住弓手再收尾")
        self.assertEqual(self.model.calls, 1)
        self.assertIn("compact", self.model.summaries[0])
        self.assertIn("knowledge", self.model.summaries[0])

    def test_the_model_is_told_the_rule_facts_and_reads_the_compact_block(self):
        self.live_view()
        self.engine.wait(10)
        handed = self.model.summaries[0]
        self.assertTrue(handed["knowledge"])
        self.assertIn("PERMANENT_DECAY", " ".join(handed["knowledge"]))
        self.assertIn("位置：RC_Main", handed["compact"])

    def test_an_unavailable_model_leaves_the_rules_standing(self):
        engine = self.make_engine(FakeAdviceModel(available=False))
        self.engine = engine
        self.presenter = PlayerPresenter(self.root, advice_engine=engine)
        self.live_view()
        section = engine.wait(10)
        self.assertEqual(section["model"]["state"], "unavailable")
        self.assertIn("模型暂时不可用", section["model"]["label"])
        self.assertTrue(any(item["source"] == "rules" for item in section["items"]))

    def test_an_invalid_model_answer_is_labelled_and_not_shown(self):
        engine = self.make_engine(FakeAdviceModel(rows=[{"level": "fatal", "title": "", "text": ""}],
                                                  status="invalid"))
        self.engine = engine
        self.presenter = PlayerPresenter(self.root, advice_engine=engine)
        self.live_view()
        section = engine.wait(10)
        self.assertEqual(section["model"]["state"], "invalid")
        self.assertIn("没有给出可用的建议", section["model"]["label"])
        self.assertFalse(any(item["source"] == "model" for item in section["items"]))

    def test_model_rows_that_cannot_be_shown_are_dropped(self):
        self.summary["nearby"] = {"radius_m": 35.0, "items": [], "characters": []}
        engine = self.make_engine(FakeAdviceModel(rows=[
            {"level": "warn", "title": "", "text": "没有标题"},
            {"level": "info", "title": "可以显示", "text": "这句话有内容。", "basis": ["事实"]}]))
        self.engine = engine
        self.presenter = PlayerPresenter(self.root, advice_engine=engine)
        self.live_view()
        section = engine.wait(10)
        titles = [item["title"] for item in section["items"]]
        self.assertIn("可以显示", titles)
        self.assertNotIn("", titles)

    def test_nothing_worth_saying_reads_as_the_empty_message(self):
        self.summary = advice_summary(
            combat={"in_combat": False},
            party=[{"guid": IVAN, "name": "伊凡", "vitality": 837, "max_vitality": 837,
                    "vitality_percent": 100.0, "action_points": 2, "statuses": []}],
            nearby={"radius_m": 35.0,
                    "items": [{"name": "信件", "distance_m": 18.0, "quest_item": False,
                               "high_value": False, "origin": "ground"}],
                    "characters": []})
        engine = self.make_engine(None)
        self.engine = engine
        self.presenter = PlayerPresenter(self.root, advice_engine=engine)
        self.live_view()
        section = engine.wait(10)
        self.assertEqual(section["status"], "empty")
        self.assertEqual(section["items"], [])
        self.assertEqual(section["message"], "暂无值得提醒的事")

    def test_a_failing_summary_leaves_the_rest_of_the_page_alone(self):
        def explode(*args, **kwargs):
            raise RuntimeError("decoder fell over")

        engine = self.make_engine(None)
        engine._builder = explode
        self.engine = engine
        self.presenter = PlayerPresenter(self.root, advice_engine=engine)
        view = self.live_view()
        section = engine.wait(10)
        self.assertEqual(section["status"], "unavailable")
        self.assertIn("算不出来", section["message"])
        self.assertIsNotNone(view["nearby_items"])

    def test_a_project_that_never_read_the_game_does_not_decode_a_save(self):
        bare = self.root / "bare"
        (bare / "live").mkdir(parents=True)
        presenter = PlayerPresenter(bare)
        view = presenter.update({}, self.state, None, {"source": None}, 1)["view"]
        self.assertEqual(view["advice"]["status"], "unavailable")
        self.assertIn("没有依据", view["advice"]["message"])
        self.assertIsNone(presenter._advice._thread)

    def test_a_saved_record_says_advice_is_live_only(self):
        snapshot = {"source": {"kind": "character", "status": "available",
                               "recorded_at": "2026-11-01T18:00:00+08:00"},
                    "payload": {"guid": IVAN, "available": True, "data": {"vitality_current": 10,
                                                                          "vitality_max": 100}}}
        view = self.presenter.update({}, self.state, snapshot, {"source": "record.json"}, 1)["view"]
        self.assertEqual(view["advice"]["status"], "unavailable")
        self.assertIn("历史记录", view["advice"]["message"])
        self.assertEqual(self.engine._pending, None)

    # -- triggering and caching ---------------------------------------------- #

    def test_the_same_state_is_asked_only_once(self):
        self.live_view()
        self.engine.wait(10)
        self.assertEqual(self.model.calls, 1)
        self.now += 5
        self.engine.section(("changed",), {"sources": {}})
        section = self.engine.wait(10)
        self.assertEqual(self.model.calls, 1)
        self.assertIn("没有重新问模型", section["note"])

    def test_a_changed_state_waits_for_the_minute_between_calls(self):
        self.live_view()
        self.engine.wait(10)
        self.assertEqual(self.model.calls, 1)
        self.summary = advice_summary(fingerprint="a" * 64)
        self.now += 5
        self.engine.section(("next",), {"sources": {}})
        section = self.engine.wait(10)
        self.assertEqual(self.model.calls, 1)
        self.assertEqual(section["model"]["state"], "unavailable")
        self.now += 61
        self.engine.section(("next",), {"sources": {}})
        self.engine.wait(10)
        self.assertEqual(self.model.calls, 2)

    def test_the_hourly_cap_holds(self):
        self.engine._calls = [self.now - 10] * 12
        self.assertFalse(self.engine._gate())
        self.engine._calls = [self.now - 4000] * 12
        self.assertTrue(self.engine._gate())

    def test_one_failed_call_is_retried_once(self):
        engine = self.make_engine(FakeAdviceModel(fail_first=1))
        self.engine = engine
        self.presenter = PlayerPresenter(self.root, advice_engine=engine)
        self.live_view()
        section = engine.wait(20)
        self.assertEqual(section["model"]["state"], "ok")
        self.assertEqual(engine._adapter().calls, 2)

    def test_a_failed_call_is_not_cached(self):
        model = FakeAdviceModel(available=True)
        model.status = "unavailable"
        engine = self.make_engine(model)
        self.engine = engine
        self.presenter = PlayerPresenter(self.root, advice_engine=engine)
        self.live_view()
        engine.wait(10)
        self.assertEqual(engine._answers, {})
        self.now += 61
        model.status = "ok"
        engine.section(("again",), {"sources": {}})
        section = engine.wait(10)
        self.assertEqual(section["model"]["state"], "ok")

    def test_the_page_asks_again_after_a_quiet_spell(self):
        self.live_view()
        self.engine.wait(10)
        first = self.engine._trigger
        self.now += 5
        self.live_view()
        second = self.engine._trigger
        self.assertTrue(first[-1])          # page_open on the first request
        self.assertFalse(second[-1])        # and not on the next poll
        self.now += 120
        self.live_view()
        self.assertTrue(self.engine._trigger[-1])

    def test_the_trigger_follows_save_identity_and_live_statuses(self):
        self.state["party_record"] = {"source": {"id": "party-1",
                                                 "recorded_at": "2026-11-28T13:00:00+08:00"},
                                      "payload": {"available": True, "complete": True, "results": [
                                          {"name": "HasActiveStatus", "inputs": [IVAN, "COMBAT"],
                                           "valid": True, "value": 1},
                                          {"name": "CharacterIsDead", "inputs": [SHADHA],
                                           "valid": True, "value": 1}]}}
        self.live_view()
        inputs = self.presenter._advice_inputs(self.state)
        self.assertEqual(inputs["live_statuses"], {IVAN: ["COMBAT"]})
        self.assertEqual(inputs["dead_guids"], [SHADHA])
        self.assertIn("nearby_record", inputs["sources"])
        self.assertIn("quest_titles", inputs["sources"])
        self.assertEqual(self.engine._trigger[1], ((IVAN, ("COMBAT",)),))
        self.assertEqual(self.engine._trigger[2], (SHADHA,))

    def test_a_dead_answer_turns_the_quest_character_into_a_loot_hint(self):
        self.state["party_record"] = {"source": {"id": "party-1",
                                                 "recorded_at": "2026-11-28T13:00:00+08:00"},
                                      "payload": {"available": True, "complete": True, "results": [
                                          {"name": "CharacterIsDead", "inputs": [SHADHA],
                                           "valid": True, "value": 1}]}}
        engine = self.make_engine(None)
        self.engine = engine
        self.presenter = PlayerPresenter(self.root, advice_engine=engine)
        self.live_view()
        section = engine.wait(10)
        dead = [item for item in section["items"] if "萨德哈" in item["title"]]
        self.assertEqual(dead[0]["level"], "info")
        self.assertIn("已经死了", dead[0]["title"])

    def test_the_save_identity_is_part_of_the_trigger(self):
        self.write_items_record({"save": "QuickSave_5.lsv",
                                 "save_modified_at": "2026-11-28T12:11:16+08:00",
                                 "published_at": "2026-11-28T12:56:07+08:00", "items": []})
        self.live_view()
        first = self.engine._trigger
        self.write_items_record({"save": "QuickSave_6.lsv",
                                 "save_modified_at": "2026-11-28T12:40:16+08:00",
                                 "published_at": "2026-11-28T12:57:07+08:00", "items": []})
        self.now += 5
        self.live_view()
        self.assertNotEqual(first, self.engine._trigger)

    def write_items_record(self, payload):
        state = self.root / "state"
        state.mkdir(exist_ok=True)
        (state / "nearby-items.json").write_text(json.dumps(payload), encoding="utf-8")


class AdvisorBinaryTests(unittest.TestCase):
    """The viewer runs under launchd, whose PATH is the system one."""

    def setUp(self):
        saved = os.environ.get("DOS2_ADVISOR_PI")
        self.addCleanup(lambda: os.environ.__setitem__("DOS2_ADVISOR_PI", saved)
                        if saved is not None else os.environ.pop("DOS2_ADVISOR_PI", None))
        os.environ.pop("DOS2_ADVISOR_PI", None)

    def test_a_job_path_still_finds_the_user_binary(self):
        import player_view
        home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(home, ignore_errors=True))
        (home / ".local/bin").mkdir(parents=True)
        (home / ".local/bin/pi").write_text("#!/bin/sh\n", encoding="utf-8")
        saved_home = os.environ.get("HOME")
        os.environ["HOME"] = str(home)
        self.addCleanup(lambda: os.environ.__setitem__("HOME", saved_home)
                        if saved_home is not None else os.environ.pop("HOME", None))
        player_view._ensure_advisor_binary()
        self.assertEqual(os.environ.get("DOS2_ADVISOR_PI"), str(home / ".local/bin/pi"))

    def test_a_job_path_without_node_gains_one(self):
        import player_view
        saved_path = os.environ.get("PATH")
        self.addCleanup(lambda: os.environ.__setitem__("PATH", saved_path)
                        if saved_path is not None else os.environ.pop("PATH", None))
        # A node-less PATH: the helper must add a directory that holds one when
        # this machine has such a directory, and must not fail when it does not.
        os.environ["PATH"] = "/usr/bin:/bin"
        player_view._ensure_advisor_binary()
        found = __import__("shutil").which("node")
        candidates = [Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node"),
                      Path.home() / ".local/share/pi-node/current/bin/node"]
        if any(candidate.exists() for candidate in candidates):
            self.assertIsNotNone(found)
        else:
            self.assertEqual(os.environ["PATH"], "/usr/bin:/bin")

    def test_an_explicit_path_is_left_alone(self):
        import player_view
        os.environ["DOS2_ADVISOR_PI"] = "/opt/other/pi"
        player_view._ensure_advisor_binary()
        self.assertEqual(os.environ["DOS2_ADVISOR_PI"], "/opt/other/pi")
