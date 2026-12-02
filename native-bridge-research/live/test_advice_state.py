from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import advice_state


IVAN = "ad9a3327-4456-42a7-9bf4-7ad60cc9e54f"
FYAN = "b8f1a3d2-1111-4222-8333-444455556666"
QUEST_NPC = "019e266d-2d45-4818-a778-2cebffdcd743"
NEAR_NPC = "11111111-2222-4333-8444-555566667777"


def decoded_document():
    """The shape `decoder.decode_capture` produces, trimmed to what the summary reads."""
    return {
        "game_time": {"CurrentGameTime": 1_000_000.0},
        "characters": [
            {"handle": "1",
             "identity": {"uuid": IVAN, "display_name": None},
             "stats_flags": {"IsPlayer": True, "InParty": True},
             "attributes": {"Vitality": 837, "MaxVitalityPatchCheck": 837, "Armor": 642,
                            "MagicArmor": 393, "ActionPoints": 2},
             "statuses": [{"attributes": {"ID": "COMBAT", "LifeTime": 0}},
                          {"attributes": {"ID": "ENCOURAGED", "LifeTime": 30.0,
                                          "CurrentLifeTime": 12.5}}]},
            {"handle": "2",
             "identity": {"uuid": FYAN, "display_name": None},
             "stats_flags": {"IsPlayer": False, "InParty": True},
             "attributes": {"Vitality": 120, "MaxVitalityPatchCheck": 800, "Armor": 0,
                            "MagicArmor": 0, "ActionPoints": 0},
             "statuses": [{"attributes": {"ID": "RESTED", "LifeTime": 0}}]},
        ],
        "journal": {"Quests": [
            {"Character": "one", "AcceptedQuest": [{"MapKey": "RC_A", "MapValue": [{"Quest": [{
                "QuestClosed": False,
                "ActivatedState": [{"Status": "old", "TimeStamp": 999_000},
                                   {"Status": "new", "TimeStamp": 999_900}]}]}]}]},
            {"Character": "two", "AcceptedQuest": [{"MapKey": "RC_A", "MapValue": [{"Quest": [{
                "QuestClosed": False,
                "ActivatedState": [{"Status": "new", "TimeStamp": 999_900}]}]}]}]},
            {"Character": "one", "ClosedQuest": [{"MapKey": "RC_B", "MapValue": [{"Quest": [{
                "QuestClosed": True,
                "ActivatedState": [{"Status": "done", "TimeStamp": 998_000}]}]}]}]},
        ]},
    }


def catalog_document():
    return {"candidates": {
        "party_characters": [
            {"guid": IVAN, "handle": "1", "saved_level": "RC_Main",
             "saved_translate": [401.3, 12.0, 743.6]},
            {"guid": FYAN, "handle": "2", "saved_level": "RC_Main",
             "saved_translate": [402.0, 12.0, 744.0]},
        ],
        "non_party_character_candidates_for_death_queries": [
            {"guid": QUEST_NPC, "level": "RC_Main", "translate": [411.3, 12.0, 743.6]},
            {"guid": NEAR_NPC, "level": "RC_Main", "translate": [401.3, 12.0, 800.0]},
            {"guid": "dddddddd-1111-4222-8333-444455556666", "level": "ARX_Main",
             "translate": [401.3, 12.0, 743.6]},
        ],
    }}


def nearby_record(**changes):
    record = {
        "schema": "dos2-nearby-items/1",
        "published_at": "2026-11-28T12:56:07+08:00",
        "save": "QuickSave_5.lsv",
        "save_modified_at": "2026-11-28T12:11:16+08:00",
        "host_level": "RC_Main",
        "radius_m": 30.0,
        "status": "ok",
        "counts": {"within_radius": 2},
        "items": [
            {"guid": "aaa", "stats_id": "Gen_Letter", "name": "信件",
             "distance": 18.2, "high_value": False, "origin": "ground"},
            {"guid": "bbb", "stats_id": "OBJ_QuestThing", "name": "凯姆的日志",
             "distance": 13.2, "high_value": False, "origin": "ground"},
            {"guid": "ccc", "stats_id": "ARM_Gold", "name": "金甲",
             "distance": 4.0, "high_value": True, "origin": "ground"},
            {"guid": "ddd", "stats_id": "Gen_Scenery", "name": "石头",
             "distance": 120.0, "high_value": False, "origin": "ground"},
        ],
    }
    record.update(changes)
    return record


def value_index():
    return {"items": {"OBJ_QuestThing": {"stats_id": "OBJ_QuestThing", "quest_item": True,
                                         "tiers": ["S2-quest-and-puzzle"]},
                      "ARM_Gold": {"stats_id": "ARM_Gold", "quest_item": False, "tiers": []}},
            "template_index": {"ffff": "OBJ_QuestThing"}}


def sources(**changes):
    base = {
        "save": None,
        "decoded": decoded_document(),
        "catalog": catalog_document(),
        "names": {"characters": {IVAN: "伊凡·本-梅兹", FYAN: "费恩"},
                  "statuses": {"ENCOURAGED": "被鼓舞", "RESTED": "休息", "COMBAT": "战斗中"}},
        "nearby_record": nearby_record(),
        "value_index": value_index(),
        "quest_titles": {"RC_A": "恶魔猎手", "RC_B": "已结束的任务"},
        "quest_updates": {("RC_A", "new"): "我们发现了爪牙们。", ("RC_B", "done"): "结束了。"},
    }
    base.update(changes)
    return base


class AdviceStateTests(unittest.TestCase):
    def build(self, **changes):
        given = {key: changes.pop(key) for key in ("live_statuses", "radius") if key in changes}
        return advice_state.build(sources=sources(**changes), **given)

    def test_party_carries_pools_percentages_statuses_and_action_points(self):
        state = self.build()
        self.assertEqual([member["name"] for member in state["party"]], ["伊凡·本-梅兹", "费恩"])
        ivan, fyan = state["party"]
        self.assertEqual(ivan["vitality"], 837)
        self.assertEqual(ivan["vitality_percent"], 100.0)
        self.assertEqual(ivan["armor"], 642)
        self.assertEqual(ivan["action_points"], 2)
        self.assertEqual([status["id"] for status in ivan["statuses"]], ["COMBAT", "ENCOURAGED"])
        self.assertEqual(ivan["statuses"][1]["name"], "被鼓舞")
        self.assertEqual(ivan["statuses"][1]["seconds_left"], 12.5)
        self.assertEqual(fyan["vitality_percent"], 15.0)

    def test_combat_is_read_from_the_party_statuses(self):
        state = self.build()
        self.assertTrue(state["combat"]["in_combat"])
        self.assertIn("COMBAT", state["combat"]["evidence"])
        self.assertIsNone(state["combat"]["turn"])

    def test_live_statuses_override_the_save_and_say_so(self):
        state = self.build(live_statuses={IVAN: ["COMBAT", "PERMANENT_DECAY"]})
        ivan = state["party"][0]
        self.assertEqual([status["id"] for status in ivan["statuses"]], ["COMBAT", "PERMANENT_DECAY"])
        self.assertEqual(ivan["statuses_source"], "live")
        self.assertEqual(state["party"][1]["statuses_source"], "save")

    def test_journal_rows_are_one_per_quest_and_the_newest_scope_wins(self):
        state = self.build()
        quests = state["quests"]
        self.assertEqual(quests["active_total"], 1)
        row = quests["recently_advanced"][0]
        self.assertEqual(row["quest_id"], "RC_A")
        self.assertEqual(row["title_zh"], "恶魔猎手")
        self.assertEqual(row["latest_update_id"], "new")
        self.assertEqual(row["latest_update_zh"], "我们发现了爪牙们。")
        self.assertEqual(row["members_seen"], 2)
        self.assertAlmostEqual(row["game_minutes_ago"], 1.7, places=1)

    def test_quest_update_text_is_also_read_from_the_presenter_index_shape(self):
        state = self.build(quest_updates={("RC_A", "new"): {"text": "换了索引形状。"}})
        self.assertEqual(state["quests"]["recently_advanced"][0]["latest_update_zh"], "换了索引形状。")

    def test_nearby_items_are_ranked_quest_first_and_capped(self):
        state = self.build()
        names = [item["name"] for item in state["nearby"]["items"]]
        self.assertEqual(names[0], "凯姆的日志")
        self.assertTrue(state["nearby"]["items"][0]["quest_item"])
        self.assertEqual(names[1], "金甲")
        self.assertEqual(names[2], "信件")
        self.assertNotIn("石头", names)
        self.assertEqual(len(names), 3)

    def test_quest_item_mark_is_filled_from_the_value_catalog_when_the_record_lacks_it(self):
        record = nearby_record()
        for item in record["items"]:
            item.pop("quest_item", None) if "quest_item" in item else None
        state = self.build(nearby_record=record)
        by_name = {item["name"]: item for item in state["nearby"]["items"]}
        self.assertTrue(by_name["凯姆的日志"]["quest_item"])
        self.assertFalse(by_name["金甲"]["quest_item"])

    def test_published_quest_item_flag_wins_over_the_catalog(self):
        record = nearby_record()
        record["items"][2]["quest_item"] = True   # 金甲 marked by the publisher
        state = self.build(nearby_record=record)
        by_name = {item["name"]: item for item in state["nearby"]["items"]}
        self.assertTrue(by_name["金甲"]["quest_item"])

    def test_nearby_characters_are_same_level_only_within_radius(self):
        state = self.build()
        characters = state["nearby"]["characters"]
        self.assertEqual([row["guid"] for row in characters], [QUEST_NPC])
        self.assertAlmostEqual(characters[0]["distance_m"], 10.0)
        self.assertIsNone(characters[0]["name"])

    def test_location_is_act_level_and_says_so(self):
        state = self.build()
        self.assertEqual(state["location"]["level"], "RC_Main")
        self.assertEqual(state["location"]["level_zh"], "死神海岸（第二幕）")
        self.assertIn("act", state["location"]["granularity"])
        self.assertEqual(state["location"]["position"], [401.3, 12.0, 743.6])

    def test_compact_rendering_stays_near_five_hundred_tokens(self):
        state = self.build()
        compact = state["compact"]
        self.assertIn("位置：RC_Main", compact)
        self.assertIn("战斗：进行中", compact)
        self.assertIn("伊凡·本-梅兹", compact)
        self.assertIn("「恶魔猎手」", compact)
        self.assertIn("凯姆的日志", compact)
        tokens = advice_state.estimate_tokens(compact)
        self.assertLess(tokens, 700, compact)
        self.assertGreater(tokens, 80, compact)

    def test_compact_rendering_includes_the_rule_facts_handed_to_the_model(self):
        state = self.build()
        state["knowledge"] = ["伊凡 带 PERMANENT_DECAY：治疗变伤害"]
        compact = advice_state.render_compact(state)
        self.assertIn("已知事实：", compact)
        self.assertIn("治疗变伤害", compact)

    def test_fingerprint_ignores_timestamps_and_follows_status_changes(self):
        first = self.build()
        second = self.build()
        second["generated_at"] = "2020-01-01T00:00:00+08:00"
        second["compact"] = "别的渲染"
        self.assertEqual(advice_state.fingerprint(first), advice_state.fingerprint(second))
        changed = self.build(live_statuses={IVAN: ["COMBAT", "PERMANENT_DECAY"]})
        self.assertNotEqual(advice_state.fingerprint(first), advice_state.fingerprint(changed))

    def test_a_missing_save_reads_as_empty_without_raising(self):
        state = advice_state.build(sources={"save": None, "decoded": None, "catalog": None,
                                            "nearby_record": {}})
        self.assertEqual(state["party"], [])
        self.assertEqual(state["compact"], "")
        self.assertTrue(state["error"])
        self.assertTrue(state["fingerprint"])

    def test_a_broken_save_is_reported_not_raised(self):
        state = advice_state.build(sources={"save": Path("/definitely/not/a/save.lsv"),
                                            "decoded": None, "catalog": None,
                                            "nearby_record": {}})
        self.assertEqual(state["party"], [])
        self.assertIn("save.lsv", state["error"])

    def test_summary_does_not_reach_the_real_save_when_sources_supply_everything(self):
        # The build above would take seconds and touch the home directory if it
        # fell back to disk; this one must not.
        state = self.build()
        self.assertEqual(state["save"], {"name": None, "file": None})


class TokenBudgetTests(unittest.TestCase):
    """The design asks for about 500 tokens; check the estimate, not a guess."""

    def test_a_full_four_member_party_fits_the_budget(self):
        document = decoded_document()
        template = document["characters"][0]
        for index in range(2, 6):
            member = json.loads(json.dumps(template))
            member["handle"] = str(index + 10)
            member["identity"]["uuid"] = f"00000000-0000-4000-8000-00000000000{index}"
            member["statuses"] = [{"attributes": {"ID": status}} for status in
                                  ("COMBAT", "ENCOURAGED", "RESTED", "ADRENALINE", "BLESSED")]
            document["characters"].append(member)
        catalog = catalog_document()
        for index in range(2, 6):
            catalog["candidates"]["party_characters"].append(
                {"guid": f"00000000-0000-4000-8000-00000000000{index}",
                 "saved_level": "RC_Main", "saved_translate": [401.0, 12.0, 743.0]})
        journal = document["journal"]["Quests"][0]["AcceptedQuest"][0]
        for index in range(8):
            entry = json.loads(json.dumps(journal))
            entry["MapKey"] = f"RC_Q{index}"
            document["journal"]["Quests"][0]["AcceptedQuest"].append(entry)
        titles = {f"RC_Q{index}": "一条任务的中文标题" for index in range(8)}
        updates = {(f"RC_Q{index}", "new"): "任务更新的一句话说明，用来观察体积。" for index in range(8)}
        record = nearby_record()
        record["items"] = [dict(item, name="一件物品的名称") for item in record["items"][:6]]
        state = advice_state.build(sources={"save": None, "decoded": document, "catalog": catalog,
                                            "names": sources()["names"], "nearby_record": record,
                                            "value_index": value_index(), "quest_titles": titles,
                                            "quest_updates": updates})
        tokens = advice_state.estimate_tokens(state["compact"])
        self.assertLess(tokens, 760, f"compact block grew to ~{tokens} tokens")


if __name__ == "__main__":
    unittest.main()
