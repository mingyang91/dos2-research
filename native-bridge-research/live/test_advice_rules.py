from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

import advice_rules


IVAN = "ad9a3327-4456-42a7-9bf4-7ad60cc9e54f"
SIBIL = "b8f1a3d2-1111-4222-8333-444455556666"
SHADHA = "019e266d-2d45-4818-a778-2cebffdcd743"


def status_table():
    return {
        "PERMANENT_DECAY": {
            "zh_name": "腐烂", "status_type": "DECAYING_TOUCH",
            "healing_becomes_damage": {"value": True,
                                       "basis": "StatusType=DECAYING_TOUCH"},
            "removes": [
                {"kind": "skill", "id": "Target_CleanseWounds", "zh_name": "清洗伤口"},
                {"kind": "skill", "id": "Shout_MassCleanseWounds", "zh_name": "群体清洗伤口"},
                {"kind": "item", "id": "SKILLBOOK_Water_CleanseWounds", "zh_name": "清洗伤口技能书"},
            ],
        },
        "POISONED": {"zh_name": "中毒", "status_type": "DAMAGE",
                     "healing_becomes_damage": {"value": False}, "removes": []},
        "CURSED": {"zh_name": "诅咒", "status_type": "CONSUME",
                   "healing_becomes_damage": {"value": False}, "removes": []},
    }


def quest_table():
    return {"by_character_guid": {
        SHADHA: {"guid": SHADHA, "display_zh": "萨德哈", "level_object_name": "S_RC_X",
                 "quests": [{"death_kind": "event", "quest_id": "RC_X", "update_id": "KilledShadha",
                             "quest_title_zh": "蜥蜴人的噩梦", "update_text_zh": "萨德哈已死。",
                             "evidence": "pak-extract/goals/RC_X.txt#57"}]},
        "22222222-3333-4444-8555-666677778888": {
            "guid": "22222222-3333-4444-8555-666677778888", "display_zh": "加雷斯",
            "quests": [{"quest_id": "RC_Y", "update_id": "KilledGareth",
                        "quest_title_zh": "寻仇", "update_text_zh": "加雷斯已死。"}]},
    }}


def tables(status=True, quest=True):
    return {"status": status_table() if status else None,
            "quest": quest_table() if quest else None,
            "paths": {"status_effects.json": "/x/status_effects.json" if status else None,
                      "quest_npc.json": "/x/quest_npc.json" if quest else None},
            "notes": []}


def summary(**changes):
    state = {
        "schema": "dos2-advice-state/1",
        "save": {"name": "QuickSave_5", "file": "QuickSave_5.lsv"},
        "location": {"level": "RC_Main", "level_zh": "死神海岸（第二幕）", "position": [401.3, 12.0, 743.6]},
        "combat": {"in_combat": True, "evidence": "队伍成员身上有 COMBAT 状态", "turn": None},
        "party": [
            {"guid": IVAN, "name": "伊凡·本-梅兹", "vitality": 837, "max_vitality": 837,
             "vitality_percent": 100.0, "armor": 642, "magic_armor": 393, "action_points": 2,
             "statuses": [{"id": "COMBAT", "name": "战斗中"}, {"id": "PERMANENT_DECAY", "name": "腐烂"}]},
            {"guid": SIBIL, "name": "希贝尔", "vitality": 40, "max_vitality": 391,
             "vitality_percent": 10.2, "armor": 0, "magic_armor": 0, "action_points": 0,
             "statuses": [{"id": "COMBAT", "name": "战斗中"}]},
        ],
        "quests": {"active_total": 63, "recently_advanced": []},
        "nearby": {"radius_m": 35.0,
                   "items": [{"name": "凯姆的日志", "distance_m": 13.2, "quest_item": True,
                              "high_value": False, "origin": "ground"},
                             {"name": "信件", "distance_m": 18.2, "quest_item": False,
                              "high_value": False, "origin": "ground"}],
                   "characters": [{"guid": SHADHA, "template_id": SHADHA, "name": None,
                                   "distance_m": 12.5}]},
        "knowledge": [],
    }
    state.update(changes)
    return state


class DecayRuleTests(unittest.TestCase):
    def test_a_healing_inverting_status_warns_with_the_skills_that_remove_it(self):
        rows = advice_rules.advice(summary(), tables())
        decay = next(row for row in rows if "腐烂" in row["title"])
        self.assertEqual(decay["level"], "warn")
        self.assertEqual(decay["source"], "rules")
        self.assertIn("伊凡·本-梅兹", decay["title"])
        self.assertIn("治疗法术和药水会转为伤害", decay["text"])
        self.assertIn("清洗伤口", decay["text"])
        self.assertIn("药剂解不了", decay["text"])
        self.assertTrue(any("DECAYING_TOUCH" in line for line in decay["basis"]))
        self.assertTrue(any("Target_CleanseWounds" in line for line in decay["basis"]))

    def test_a_status_without_the_flag_does_not_warn(self):
        rows = advice_rules.advice(summary(), tables())
        self.assertFalse(any("中毒" in row["title"] or "诅咒" in row["title"] for row in rows))

    def test_the_flag_can_be_a_plain_boolean(self):
        table = status_table()
        table["PERMANENT_DECAY"]["healing_becomes_damage"] = True
        rows = advice_rules.advice(summary(), {"status": table, "quest": None})
        self.assertTrue(any("腐烂" in row["title"] for row in rows))

    def test_without_the_status_table_the_known_decay_facts_still_fire(self):
        rows = advice_rules.advice(summary(), tables(status=False))
        decay = next(row for row in rows if "腐烂" in row["title"])
        self.assertIn("清洗伤口", decay["text"])

    def test_an_unknown_status_is_not_treated_as_decay(self):
        state = summary()
        state["party"][0]["statuses"] = [{"id": "SOMETHING_NEW", "name": "某个新状态"}]
        rows = advice_rules.advice(state, tables(status=False))
        self.assertFalse(any("某个新状态" in row["title"] for row in rows))


class QuestCharacterRuleTests(unittest.TestCase):
    def test_a_character_in_the_death_link_table_warns_with_its_quest_update(self):
        rows = advice_rules.advice(summary(), tables())
        hit = next(row for row in rows if "萨德哈" in row["title"])
        self.assertEqual(hit["level"], "warn")
        self.assertIn("12.5 米", hit["title"])
        self.assertIn("萨德哈已死", hit["text"])
        self.assertTrue(any("by_character_guid" in line for line in hit["basis"]))
        self.assertTrue(any("死亡状态未知" in line for line in hit["basis"]))

    def test_a_character_outside_the_table_is_silent(self):
        state = summary()
        state["nearby"]["characters"] = [{"guid": "99999999-9999-4999-8999-999999999999",
                                          "name": None, "distance_m": 4.0}]
        rows = advice_rules.advice(state, tables())
        self.assertFalse(any("与任务相关" in row["title"] for row in rows))

    def test_a_dead_character_becomes_an_info_line_about_its_body(self):
        rows = advice_rules.advice(summary(), tables(), dead_guids=[SHADHA])
        hit = next(row for row in rows if "萨德哈" in row["title"])
        self.assertEqual(hit["level"], "info")
        self.assertIn("已经死了", hit["title"])
        self.assertIn("可以拿", hit["text"])
        self.assertTrue(any("CharacterIsDead" in line for line in hit["basis"]))

    def test_the_death_answer_is_matched_case_insensitively(self):
        rows = advice_rules.advice(summary(), tables(), dead_guids=[SHADHA.upper()])
        self.assertTrue(any("已经死了" in row["title"] for row in rows))

    def test_without_the_quest_table_the_rule_stays_silent_and_the_note_says_so(self):
        rows = advice_rules.advice(summary(), tables(quest=False))
        self.assertFalse(any("与任务相关" in row["title"] for row in rows))
        note = advice_rules.tables_note(tables(quest=False))
        self.assertIn("quest_npc.json", note)
        self.assertIn("不发言", note)


class LowVitalityRuleTests(unittest.TestCase):
    def test_a_member_nearly_out_of_health_in_a_fight_warns(self):
        rows = advice_rules.advice(summary(), tables())
        hit = next(row for row in rows if "希贝尔" in row["title"])
        self.assertEqual(hit["level"], "warn")
        self.assertIn("10%", hit["title"])
        self.assertIn("40/391", hit["text"])
        self.assertIn("行动点是 0", hit["text"])

    def test_out_of_combat_the_rule_is_silent(self):
        state = summary(combat={"in_combat": False})
        rows = advice_rules.advice(state, tables())
        self.assertFalse(any("希贝尔" in row["title"] for row in rows))

    def test_a_healthy_party_is_silent(self):
        state = summary()
        state["party"][1]["vitality_percent"] = 60.0
        rows = advice_rules.advice(state, tables())
        self.assertFalse(any("希贝尔" in row["title"] for row in rows))

    def test_the_threshold_can_be_lowered(self):
        state = summary()
        state["party"][1]["vitality_percent"] = 30.0
        self.assertFalse(any("希贝尔" in row["title"]
                             for row in advice_rules.advice(state, tables(), threshold=0.2)))
        self.assertTrue(any("希贝尔" in row["title"]
                            for row in advice_rules.advice(state, tables(), threshold=0.35)))


class QuestItemRuleTests(unittest.TestCase):
    def test_a_quest_item_within_reach_is_an_info_line(self):
        state = summary(combat={"in_combat": False})
        state["party"] = [{"guid": IVAN, "name": "伊凡·本-梅兹", "vitality": 837,
                           "max_vitality": 837, "vitality_percent": 100.0, "action_points": 2,
                           "statuses": []}]
        state["nearby"]["characters"] = []
        rows = advice_rules.advice(state, tables())
        hit = next(row for row in rows if "凯姆的日志" in row["title"])
        self.assertEqual(hit["level"], "info")
        self.assertIn("13.2 米", hit["title"])
        self.assertTrue(any("quest_item" in line for line in hit["basis"]))

    def test_ordinary_items_are_not_mentioned(self):
        state = summary(combat={"in_combat": False})
        state["party"] = []
        state["nearby"]["characters"] = []
        rows = advice_rules.advice(state, tables())
        self.assertFalse(any("信件" in row["title"] for row in rows))


class OrderAndShapeTests(unittest.TestCase):
    def test_warnings_come_first_and_there_are_never_more_than_three(self):
        state = summary()
        state["nearby"]["characters"] = [
            {"guid": SHADHA, "name": None, "distance_m": 12.5},
            {"guid": "22222222-3333-4444-8555-666677778888", "name": None, "distance_m": 20.0},
            {"guid": "99999999-9999-4999-8999-999999999999", "name": None, "distance_m": 3.0},
        ]
        rows = advice_rules.advice(state, tables())
        self.assertEqual(len(rows), 3)
        self.assertEqual([row["level"] for row in rows], ["warn", "warn", "warn"])

    def test_every_row_has_the_model_shape(self):
        for row in advice_rules.advice(summary(), tables(), dead_guids=[SHADHA]):
            self.assertEqual(set(row), {"level", "title", "text", "basis", "source"})
            self.assertIn(row["level"], ("warn", "info"))
            self.assertEqual(row["source"], "rules")
            self.assertIsInstance(row["basis"], list)
            self.assertTrue(row["basis"])

    def test_an_empty_summary_yields_no_advice(self):
        self.assertEqual(advice_rules.advice({"error": "no save"}, tables()), [])
        self.assertEqual(advice_rules.advice({"party": [], "combat": {}}, tables()), [])

    def test_knowledge_lines_are_short_and_capped(self):
        facts = advice_rules.knowledge(summary(), tables())
        self.assertTrue(1 <= len(facts) <= 5)
        self.assertTrue(any("PERMANENT_DECAY" in line for line in facts))
        self.assertTrue(any("萨德哈" in line for line in facts))
        self.assertTrue(any("40/391" in line or "10%" in line for line in facts))

    def test_knowledge_marks_a_dead_character_as_dead(self):
        facts = advice_rules.knowledge(summary(), tables(), dead_guids=[SHADHA])
        self.assertTrue(any("萨德哈" in line and "已死" in line for line in facts))


class TableLocationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.saved = os.environ.pop("DOS2_ADVISOR_TABLES", None)

        def restore():
            os.environ.pop("DOS2_ADVISOR_TABLES", None)
            if self.saved is not None:
                os.environ["DOS2_ADVISOR_TABLES"] = self.saved
        self.addCleanup(restore)

    def write_table(self, directory, name, payload):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_the_environment_override_wins(self):
        other = self.root / "tables"
        self.write_table(other, "status_effects.json", status_table())
        self.write_table(other, "quest_npc.json", quest_table())
        os.environ["DOS2_ADVISOR_TABLES"] = str(other)
        tables = advice_rules.load_tables(self.root)
        self.assertTrue(tables["status"])
        self.assertTrue(tables["quest"])
        self.assertEqual(str(tables["paths"]["status_effects.json"]), str(other / "status_effects.json"))

    def test_live_tables_are_used_before_the_research_copy(self):
        local = self.root / "live" / "tables"
        self.write_table(local, "quest_npc.json", quest_table())
        self.write_table(local, "status_effects.json", status_table())
        paths = advice_rules.table_paths(self.root)
        self.assertEqual(Path(paths["quest_npc.json"]), local / "quest_npc.json")

    def test_missing_tables_are_reported_not_raised(self):
        tables = advice_rules.load_tables(self.root, paths={"status_effects.json": None,
                                                           "quest_npc.json": None,
                                                           "searched": []})
        self.assertIsNone(tables["status"])
        self.assertIsNone(tables["quest"])
        self.assertIn("缺少 status_effects.json", tables["notes"])
        self.assertIn("都没找到", advice_rules.tables_note(tables))

    def test_a_corrupt_table_is_reported_not_raised(self):
        broken = self.root / "tables"
        broken.mkdir()
        (broken / "status_effects.json").write_text("{not json", encoding="utf-8")
        tables = advice_rules.load_tables(self.root, paths={"status_effects.json": broken / "status_effects.json",
                                                           "quest_npc.json": None, "searched": [str(broken)]})
        self.assertIsNone(tables["status"])
        self.assertIn("无法解析", tables["notes"][0])

    def test_tables_are_cached_until_the_file_changes(self):
        other = self.root / "tables"
        self.write_table(other, "status_effects.json", status_table())
        self.write_table(other, "quest_npc.json", quest_table())
        cache = {}
        paths = {"status_effects.json": other / "status_effects.json",
                 "quest_npc.json": other / "quest_npc.json", "searched": [str(other)]}
        first = advice_rules.load_tables(self.root, cache, paths)
        second = advice_rules.load_tables(self.root, cache, paths)
        self.assertIs(first["status"], second["status"])
        self.write_table(other, "quest_npc.json", {"by_character_guid": {}})
        third = advice_rules.load_tables(self.root, cache, paths)
        self.assertEqual(third["quest"], {"by_character_guid": {}})


if __name__ == "__main__":
    unittest.main()
