"""Checks for the Chinese name table and the three lookups in game_text.py."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import game_text

LIVE = Path(__file__).resolve().parent
TABLE = LIVE / "game-text.json"


class TableShapeTests(unittest.TestCase):
    def test_table_is_present_and_parsed(self) -> None:
        table = game_text.load()
        for section in ("statuses", "talents", "characters", "character_templates"):
            self.assertIsInstance(table.get(section), dict, section)

    def test_every_value_is_a_real_chinese_label(self) -> None:
        for section in ("statuses", "talents", "characters"):
            names = json.loads(TABLE.read_text(encoding="utf-8"))[section]
            self.assertTrue(names, section)
            for identifier, name in names.items():
                self.assertTrue(identifier.strip(), section)
                self.assertIsInstance(name, str, identifier)
                self.assertTrue(name.strip(), identifier)
                # A raw identifier leaking into the table would render as
                # "RC_Lohar" on the page, which is what this round removes.
                self.assertNotIn("_", name, identifier)
                self.assertNotEqual(name, identifier, identifier)

    def test_talent_table_covers_the_installed_ids(self) -> None:
        table = json.loads(TABLE.read_text(encoding="utf-8"))
        coverage = table["coverage"]["talents"]
        self.assertEqual(len(table["talents"]), coverage["mapped"])
        self.assertEqual(sorted(coverage["missing_ids"]), ["ResurrectToFullHealth", "SurpriseAttack"])
        self.assertGreater(len(table["talents"]), 20)

    def test_status_table_covers_every_installed_status(self) -> None:
        table = json.loads(TABLE.read_text(encoding="utf-8"))
        coverage = table["coverage"]["statuses"]
        self.assertEqual(coverage["mapped"], coverage["installed"])
        self.assertEqual(len(table["statuses"]), coverage["mapped"])
        self.assertEqual(coverage["missing_ids"], [])

    def test_character_table_keeps_ambiguity_out_of_the_lookup(self) -> None:
        table = json.loads(TABLE.read_text(encoding="utf-8"))
        ambiguous = table["characters_ambiguous"]
        self.assertTrue(ambiguous)
        for identifier in ambiguous:
            self.assertNotIn(identifier, table["characters"])


class StatusNameTests(unittest.TestCase):
    def test_known_status(self) -> None:
        self.assertEqual(game_text.status_name("BLIND"), "失明")
        self.assertEqual(game_text.status_name("CLEAR_MINDED"), "冷静")

    def test_status_is_case_insensitive_on_the_retry(self) -> None:
        self.assertEqual(game_text.status_name("blind"), "失明")

    def test_unknown_status_returns_the_fallback_unchanged(self) -> None:
        self.assertEqual(game_text.status_name("NOT_A_STATUS", "COMBAT"), "COMBAT")
        self.assertEqual(game_text.status_name("NOT_A_STATUS"), "")

    def test_empty_status_returns_the_fallback(self) -> None:
        for value in ("", "   ", None, 7):
            self.assertEqual(game_text.status_name(value, "fallback"), "fallback")


class TalentNameTests(unittest.TestCase):
    def test_known_talent(self) -> None:
        # The four names below are the ones the game's own talent panel showed.
        self.assertEqual(game_text.talent_name("AnimalEmpathy"), "动物密友")
        self.assertEqual(game_text.talent_name("ResistDead"), "命不该绝")
        self.assertEqual(game_text.talent_name("Quest_SpidersKiss_Null"), "蜘蛛之吻")
        self.assertEqual(game_text.talent_name("QuickStep"), "轻兵锐卒")

    def test_talent_named_by_the_camel_case_convention(self) -> None:
        # No curated English text for these: the id spells the name.
        self.assertEqual(game_text.talent_name("WalkItOff"), "体格强健")
        self.assertEqual(game_text.talent_name("Torturer"), "拷问专家")
        self.assertEqual(game_text.talent_name("Bully"), "恃强凌弱")

    def test_talent_the_install_uses_but_the_tables_do_not_name(self) -> None:
        self.assertEqual(game_text.talent_name("SurpriseAttack", "天赋名称尚未读取"), "天赋名称尚未读取")

    def test_unknown_talent_returns_the_fallback_unchanged(self) -> None:
        self.assertEqual(game_text.talent_name("NoSuchTalent", "Talent"), "Talent")
        self.assertEqual(game_text.talent_name("NoSuchTalent"), "")

    def test_empty_talent_returns_the_fallback(self) -> None:
        for value in ("", None, []):
            self.assertEqual(game_text.talent_name(value, "fallback"), "fallback")


class CharacterNameTests(unittest.TestCase):
    def test_character_stat_id(self) -> None:
        self.assertEqual(game_text.character_name("RC_Lohar"), "洛哈")
        self.assertEqual(game_text.character_name("Undead_Scarecrow_A_Strong"), "永不安宁的稻草人")

    def test_origin_character(self) -> None:
        self.assertEqual(game_text.character_name("RC_Ifan"), "伊凡")

    def test_template_id_is_accepted_too(self) -> None:
        templates = game_text.load().get("character_templates", {})
        template_id, expected = sorted(templates.items())[0]
        self.assertEqual(game_text.character_name(template_id), expected)

    def test_party_guid_resolves_through_its_character_template(self) -> None:
        # A unique character's level template carries the same GUID the save
        # uses, so the GUID itself is a key in the table.
        self.assertEqual(
            game_text.character_name("ad9a3327-4456-42a7-9bf4-7ad60cc9e54f"), "伊凡·本-梅兹"
        )
        self.assertEqual(
            game_text.character_name("a26a1efb-cdc8-4cf3-a7b2-b2f9544add6f"), "猩红王子"
        )

    def test_unknown_guid_returns_the_fallback(self) -> None:
        guid = "00000000-0000-0000-0000-000000000000"
        self.assertEqual(game_text.character_name(guid, "队伍成员"), "队伍成员")

    def test_ambiguous_stat_id_returns_the_fallback(self) -> None:
        ambiguous = json.loads(TABLE.read_text(encoding="utf-8"))["characters_ambiguous"]
        identifier = sorted(ambiguous)[0]
        self.assertTrue(ambiguous[identifier])
        self.assertEqual(game_text.character_name(identifier, "某人"), "某人")

    def test_empty_character_returns_the_fallback(self) -> None:
        for value in ("", "  ", None):
            self.assertEqual(game_text.character_name(value, "fallback"), "fallback")


class GeneratorTests(unittest.TestCase):
    """The table has to be reproducible, so build it twice and compare bytes."""

    def test_two_runs_write_identical_files(self) -> None:
        try:
            sys.path.insert(0, str(LIVE))
            import build_game_text  # type: ignore[import-not-found]
        except ImportError:  # pragma: no cover - import side effects
            self.skipTest("generator not importable")
        data_dir = build_game_text.DEFAULT_DATA_DIR
        if not (data_dir / "Shared.pak").is_file():
            self.skipTest("installed game not available on this machine")
        with tempfile.TemporaryDirectory() as temporary:
            first = Path(temporary) / "first.json"
            second = Path(temporary) / "second.json"
            for target in (first, second):
                result = subprocess.run(
                    [sys.executable, "-B", str(LIVE / "build_game_text.py"),
                     "--data-dir", str(data_dir), "--output", str(target)],
                    cwd=LIVE, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            # A table built in a temp directory must equal the shipped one: the
            # file in the tree is the generator's own output, not a hand edit.
            self.assertEqual(first.read_bytes(), TABLE.read_bytes())


if __name__ == "__main__":
    unittest.main()
