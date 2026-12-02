"""Targeted checks for installed stat inheritance and override order."""
from __future__ import annotations

import unittest

from game_names import _resolve_stat


class StatInheritanceTests(unittest.TestCase):
    def test_child_inherits_parent_and_later_values_win(self) -> None:
        definitions = {
            "BaseSkill": [
                {"type": "SkillData", "parent": None, "fields": {"DisplayName": "BaseName", "Cooldown": "2"}},
                {"type": None, "parent": None, "fields": {"Cooldown": "3"}},
            ],
            "ChildSkill": [
                {"type": None, "parent": "BaseSkill", "fields": {"ActionPoints": "1"}},
                {"type": None, "parent": None, "fields": {"DisplayName": "ChildName"}},
            ],
        }

        fields, stat_type = _resolve_stat("ChildSkill", definitions)

        self.assertEqual(stat_type, "SkillData")
        self.assertEqual(fields["DisplayName"], "ChildName")
        self.assertEqual(fields["Cooldown"], "3")
        self.assertEqual(fields["ActionPoints"], "1")

    def test_inheritance_cycle_does_not_recurse_forever(self) -> None:
        definitions = {
            "First": [{"type": "Object", "parent": "Second", "fields": {"DisplayName": "FirstName"}}],
            "Second": [{"type": None, "parent": "First", "fields": {"Description": "SecondDescription"}}],
        }

        fields, stat_type = _resolve_stat("First", definitions)

        self.assertEqual(stat_type, "Object")
        self.assertEqual(fields, {"Description": "SecondDescription", "DisplayName": "FirstName"})


if __name__ == "__main__":
    unittest.main()
