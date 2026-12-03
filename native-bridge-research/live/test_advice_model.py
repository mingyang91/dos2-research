"""Tests for the advice adapter, with a faked Codex process -- no model is called.

Each test drives `advice_model.ask()` through a patched `_run`, so the JSON event
stream, the exit code and the timing are all under the test's control.
"""
from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import advice_model

SUMMARY = {
    "schema": "dos2-advisor-state/1",
    "save": {"name": "QuickSave_5"},
    "location": {"level": "RC_Main", "level_zh": "死神海岸（第二幕）"},
    "combat": {"in_combat": True, "turn": None},
    "party": [
        {"name": "伊凡·本-梅兹", "vitality": 837, "max_vitality": 837, "armor": 642,
         "magic_armor": 393, "action_points": 2,
         "statuses": [{"id": "COMBAT", "name": "COMBAT"}]},
        {"name": "费恩", "vitality": 775, "max_vitality": 775, "armor": 114,
         "magic_armor": 479, "action_points": 0,
         "statuses": [{"id": "VEILED_UNDEAD", "name": "隐藏面容的亡灵"}]},
    ],
    "quests": {"active_total": 63,
               "recently_advanced": [{"title_zh": "恶魔猎手", "game_minutes_ago": 28.6,
                                      "latest_update_zh": "我们发现了拥护者和他的爪牙们。"}]},
    "nearby": {"high_value": [{"name": "信件", "distance_m": 18.2, "quest_item": False}],
               "counts": {"listed": 20, "within_radius": 2, "radius_m": 30}},
}

def stream(text, *, terminal="turn.completed"):
    """The JSONL events produced by codex exec --json."""
    records = [
        {"type": "thread.started", "thread_id": "fixture"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "reasoning", "text": "ignored"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
    ]
    if terminal is not None:
        records.append({"type": terminal, "usage": {"input_tokens": 1013, "output_tokens": 210}})
    return "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n"


def answer(suggestions, reason="两件事值得看一眼。"):
    return json.dumps({"suggestions": suggestions, "reason": reason}, ensure_ascii=False)


def payload_json(payload):
    """A model answer as raw text, from either the prompt's schema or the caller's."""
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, ensure_ascii=False)


GROUNDED = {"severity": "warn", "title": "行动点只剩 2",
            "advice": "伊凡·本-梅兹还有 2 点行动点，先把控制技交出去。",
            "basis": ["伊凡·本-梅兹 行动点 2", "RC_Main 死神海岸（第二幕）"]}

INVENTED = {"severity": "warn", "title": "小心哥布林",
            "advice": "三只哥布林正在逼近，先撤退。",
            "basis": ["哥布林在 20 m 外", "第 3 回合先手"]}


class AdapterCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.binary = self.root / "codex"
        self.binary.write_text("#!/bin/sh\n", encoding="utf-8")
        self.binary.chmod(0o700)
        patcher = mock.patch.dict(os.environ, {
            "DOS2_ADVISOR_CODEX": str(self.binary),
            "DOS2_ADVISOR_DISABLE": "",
            "DOS2_ADVICE_MODEL": "",
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, stdout="", code=0, timeout=None):
        """Run ask() against a fake Codex process."""
        run = mock.Mock(return_value=(code, stdout))
        with mock.patch.object(advice_model, "_run", run):
            result = advice_model.ask(SUMMARY, **({"timeout": timeout} if timeout else {}))
        self.run = run
        return result

    def answered(self, payload, **kwargs):
        """Answer with a payload dict (or raw text) wrapped in a real event stream."""
        return self.ask(stdout=stream(payload_json(payload)), **kwargs)


class SuccessfulAnswerTests(AdapterCase):
    def test_grounded_suggestion_comes_back_with_usage_and_duration(self):
        result = self.answered({"suggestions": [GROUNDED], "reason": "伊凡还有 2 点行动点。"})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["dropped"], 0)
        self.assertEqual(result["reason"], "伊凡还有 2 点行动点。")
        self.assertEqual(result["usage"]["input_tokens"], 1013)
        self.assertEqual(result["usage"]["output_tokens"], 210)
        self.assertEqual(result["usage"]["model"], "")
        self.assertEqual(result["usage"]["provider"], "openai")
        self.assertIsNone(result["usage"]["cost_usd"])
        self.assertIsInstance(result["duration_s"], float)
        self.assertGreaterEqual(result["duration_s"], 0.0)
        (advice,) = result["advice"]
        self.assertEqual(advice["level"], "warn")
        self.assertEqual(advice["title"], "行动点只剩 2")
        self.assertEqual(advice["basis"], GROUNDED["basis"])
        self.assertIn("行动点", advice["text"])

    def test_severity_maps_to_level_and_caller_shape_is_accepted(self):
        payload = {"advice": [{"level": "info", "title": "附近有信", "text": "18.2 m 有一封信件。",
                               "basis": ["信件 18.2 m"]}]}
        result = self.answered(payload)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["advice"][0]["level"], "info")
        self.assertIn("18.2", result["advice"][0]["text"])

    def test_empty_suggestions_is_the_quiet_case(self):
        result = self.answered({"suggestions": [], "reason": "队伍满血，没有值得提醒的事。"})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["advice"], [])
        self.assertIn("没有值得提醒", result["reason"])

    def test_at_most_three_suggestions_are_shown(self):
        many = [dict(GROUNDED, title=f"第 {index} 条") for index in range(5)]
        result = self.answered({"suggestions": many})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["advice"]), advice_model.ADVICE_LIMIT)


class GroundingTests(AdapterCase):
    def test_everything_invented_is_invalid_and_nothing_is_shown(self):
        result = self.answered({"suggestions": [INVENTED]})
        self.assertEqual(result["status"], "invalid")
        self.assertEqual(result["advice"], [])
        self.assertEqual(result["dropped"], 1)
        self.assertIn("能对上", result["reason"])
        # the reason quotes the failing basis so the log can explain the drop
        self.assertIn("哥布林", result["reason"])

    def test_one_grounded_suggestion_survives_next_to_an_invented_one(self):
        result = self.answered({"suggestions": [INVENTED, GROUNDED]})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["advice"]), 1)
        self.assertEqual(result["advice"][0]["title"], "行动点只剩 2")
        self.assertEqual(result["dropped"], 1)

    def test_wrong_number_in_a_real_name_is_dropped(self):
        warped = dict(GROUNDED, basis=["伊凡·本-梅兹 生命 999/999"])
        result = self.answered({"suggestions": [warped]})
        self.assertEqual(result["status"], "invalid")
        self.assertEqual(result["advice"], [])

    def test_basis_without_a_checkable_fact_is_dropped(self):
        prose = dict(GROUNDED, basis=["治疗法术会转为伤害"])
        result = self.answered({"suggestions": [prose]})
        self.assertEqual(result["status"], "invalid")

    def test_suggestion_without_basis_is_dropped(self):
        bare = {"severity": "info", "title": "先休息", "advice": "回营地休整一下。"}
        result = self.answered({"suggestions": [bare]})
        self.assertEqual(result["status"], "invalid")
        self.assertEqual(result["dropped"], 1)

    def test_anchors_reject_made_up_rounds_and_allow_real_identifiers(self):
        corpus = advice_model._corpus(SUMMARY)
        names = advice_model._summary_names(SUMMARY)
        self.assertEqual(advice_model._anchors("RC_Main 死神海岸（第二幕）", corpus, names), (True, True))
        self.assertEqual(advice_model._anchors("伊凡·本-梅兹 生命 837/837", corpus, names), (True, True))
        # a round number is not in the summary at all; 3 must not match 3.3 or 837
        self.assertEqual(advice_model._anchors("第 3 回合先手", corpus, names), (False, False))
        # a real two digit fact is present, but on its own it proves little
        self.assertEqual(advice_model._anchors("任务：进行中 63", corpus, names), (True, False))
        self.assertFalse(advice_model._anchors("伊凡·本-梅兹 生命 999/999", corpus, names)[0])
        self.assertEqual(advice_model._anchors("", corpus, names), (False, False))

    def test_a_two_digit_fact_is_kept_when_the_entry_also_carries_a_strong_one(self):
        entry = {"severity": "info", "title": "任务与线索",
                 "advice": "跟进「恶魔猎手」，任务进行中 63 个。",
                 "basis": ["任务：进行中 63", "「恶魔猎手」"]}
        kept, dropped = advice_model._ground([entry], SUMMARY)
        self.assertEqual(len(kept), 1)
        self.assertEqual(dropped, [])

    def test_a_coincidental_number_alone_does_not_ground_an_entry(self):
        entry = {"severity": "warn", "title": "小心哥布林", "advice": "哥布林在 20 m 外。",
                 "basis": ["哥布林在 20 m 外"]}
        self.assertEqual(advice_model._ground([entry], SUMMARY)[0], [])


class UnavailableTests(AdapterCase):
    def test_timeout_returns_unavailable_instead_of_raising(self):
        run = mock.Mock(side_effect=subprocess.TimeoutExpired("codex", 20.0))
        with mock.patch.object(advice_model, "_run", run):
            result = advice_model.ask(SUMMARY, timeout=20.0)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["advice"], [])
        self.assertIn("超时 20 秒", result["reason"])
        self.assertIsInstance(result["duration_s"], float)

    def test_non_zero_exit_rejects_even_a_completed_turn(self):
        result = self.ask(stdout=stream(answer([GROUNDED])), code=1)
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("退出码 1", result["reason"])

    def test_unparseable_output_returns_unavailable(self):
        result = self.ask(stdout=stream("好的，我建议先打治疗。"))
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("不是 JSON", result["reason"])

    def test_output_without_a_suggestion_list_is_invalid(self):
        result = self.ask(stdout=stream(json.dumps({"reason": "没什么可说"})))
        self.assertEqual(result["status"], "invalid")
        self.assertIn("建议列表", result["reason"])

    def test_malformed_suggestion_entries_are_invalid(self):
        result = self.answered({"suggestions": ["不是对象", {"title": ""}]})
        self.assertEqual(result["status"], "invalid")
        self.assertIn("结构完整", result["reason"])

    def test_a_broken_binary_check_never_raises(self):
        with mock.patch.object(advice_model, "_codex_path", side_effect=RuntimeError("boom")):
            result = advice_model.ask(SUMMARY)
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("RuntimeError", result["reason"])

    def test_disabled_adapter_does_not_start_a_process(self):
        run = mock.Mock()
        with mock.patch.dict(os.environ, {"DOS2_ADVISOR_DISABLE": "1"}), \
                mock.patch.object(advice_model, "_run", run):
            result = advice_model.ask(SUMMARY)
            self.assertFalse(advice_model.available())
        run.assert_not_called()
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("关闭", result["reason"])


    def test_failed_or_incomplete_turn_ignores_a_valid_message(self):
        for terminal in ("turn.failed", None):
            with self.subTest(terminal=terminal):
                result = self.ask(stdout=stream(answer([GROUNDED]), terminal=terminal))
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(result["advice"], [])

    def test_last_completed_assistant_message_supplies_the_suggestions(self):
        final = answer([GROUNDED])
        event = json.dumps({"type": "item.completed",
                            "item": {"type": "agent_message", "text": "前面的消息"}}, ensure_ascii=False)
        first, second, rest = stream(final).split("\n", 2)
        result = self.ask(stdout="\n".join((first, second, event, rest)))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["advice"]), 1)

    def test_login_failure_reports_no_user_details(self):
        status = subprocess.CompletedProcess([], 0, "", "Logged in using API key (private)\n")
        with mock.patch.object(advice_model.subprocess, "run", return_value=status) as run:
            result = advice_model.ask(SUMMARY)
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("未使用 ChatGPT 登录", result["reason"])
        self.assertNotIn("private", result["reason"])
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][1:3], ["login", "status"])
        self.assertNotIn("input", run.call_args.kwargs)


class CommandShapeTests(AdapterCase):
    def test_child_environment_keeps_no_api_keys_or_parent_overrides(self):
        overrides = {
            "OPENAI_API_KEY": "fixture", "CODEX_API_KEY": "fixture", "CODEX_ACCESS_TOKEN": "fixture",
            "OPENAI_BASE_URL": "fixture", "CODEX_HOME": "fixture", "PI_SESSION_FILE": "fixture",
        }
        with mock.patch.dict(os.environ, overrides):
            environment = advice_model._child_env()
        self.assertEqual(environment["HOME"], str(Path.home()))
        self.assertTrue(overrides.keys().isdisjoint(environment))

    def test_executable_uses_safe_default_model_and_passes_game_data_on_stdin(self):
        self.answered({"suggestions": []})
        command, prompt, _ = self.run.call_args.args
        self.assertEqual(command[:2], [str(self.binary.resolve()), "exec"])
        self.assertEqual(command[-1], "-")
        for flag in ("--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                     "read-only", 'model_provider="openai"', "mcp_servers={}",
                     "project_doc_max_bytes=0", "skip_host_skill_discovery",
                     "plugins", "apps", "hooks", "shell_tool"):
            self.assertIn(flag, command)
        self.assertNotIn("--model", command)
        self.assertNotIn("-m", command)
        self.assertNotIn("伊凡·本-梅兹", command)
        self.assertIn("局面摘要", prompt)
        self.assertIn("伊凡·本-梅兹", prompt)
        self.assertIn("837/837", prompt)

    def test_invocation_checks_chatgpt_and_runs_in_a_clean_directory(self):
        login = subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT\n")
        response = subprocess.CompletedProcess([], 0, stream(answer([GROUNDED])), None)
        with mock.patch.object(advice_model.subprocess, "run", side_effect=[login, response]) as run:
            result = advice_model.ask(SUMMARY)
        self.assertEqual(result["status"], "ok")
        status, request = run.call_args_list
        self.assertEqual(status.args[0][1:3], ["login", "status"])
        self.assertEqual(status.kwargs["cwd"], request.kwargs["cwd"])
        self.assertFalse(Path(request.kwargs["cwd"]).exists())
        self.assertEqual(status.kwargs["env"], request.kwargs["env"])
        self.assertIn("局面摘要", request.kwargs["input"])
        self.assertEqual(request.kwargs["stderr"], subprocess.DEVNULL)

    def test_timeout_defaults_to_twenty_seconds(self):
        self.assertEqual(inspect.signature(advice_model.ask).parameters["timeout"].default, 20.0)
        self.assertEqual(advice_model.DEFAULT_TIMEOUT, 20.0)

    def test_timeout_is_passed_to_the_process(self):
        self.answered({"suggestions": []}, timeout=7.5)
        self.assertEqual(self.run.call_args.args[2], 7.5)


class AvailabilityTests(AdapterCase):
    def test_available_with_a_codex_binary(self):
        self.assertTrue(advice_model.available())

    def test_unavailable_when_turned_off(self):
        with mock.patch.dict(os.environ, {"DOS2_ADVISOR_DISABLE": "true"}):
            self.assertFalse(advice_model.available())

    def test_the_panels_own_off_switch_also_disables_it(self):
        with mock.patch.dict(os.environ, {"DOS2_ADVICE_MODEL": "off"}):
            self.assertFalse(advice_model.available())
            self.assertEqual(advice_model.ask(SUMMARY)["status"], "unavailable")

    def test_unavailable_when_the_configured_binary_is_missing(self):
        with mock.patch.dict(os.environ, {"DOS2_ADVISOR_CODEX": str(self.root / "nope")}):
            self.assertFalse(advice_model.available())

    def test_a_job_path_still_finds_homebrew_codex(self):
        with mock.patch.dict(os.environ, {"DOS2_ADVISOR_CODEX": "", "PATH": "/usr/bin:/bin"}), \
                mock.patch.object(advice_model.shutil, "which", return_value="/opt/homebrew/bin/codex") as which:
            self.assertEqual(advice_model._codex_path(), "/opt/homebrew/bin/codex")
        which.assert_called_once_with("codex", path="/opt/homebrew/bin:/usr/local/bin")


class PromptTests(AdapterCase):
    def test_brief_reports_unknown_rounds_instead_of_inventing_them(self):
        brief = advice_model._render_brief(SUMMARY)
        self.assertIn("回合数未知", brief)
        self.assertIn("RC_Main = 死神海岸（第二幕）", brief)
        self.assertIn("伊凡·本-梅兹：生命 837/837，护甲 642，魔甲 393，行动点 2", brief)
        self.assertIn("信件 18.2 m", brief)

    def test_unknown_sections_are_passed_through(self):
        summary = dict(SUMMARY, status_effects={"PERMANENT_DECAY": {"removes": ["清洗伤口"]}})
        self.assertIn("清洗伤口", advice_model._prompt(summary))

    def test_odd_summary_still_produces_a_prompt(self):
        prompt = advice_model._prompt({"something": object.__class__.__name__})
        self.assertIn("局面摘要", prompt)

    def test_summary_with_its_own_compact_block_is_used_verbatim(self):
        summary = dict(SUMMARY, compact="位置：RC_Main = 死神海岸（第二幕）\n队伍：\n- 伊凡·本-梅兹：生命 837/837")
        self.assertEqual(advice_model._prompt(summary),
                         "局面摘要：\n" + summary["compact"])

    def test_brief_understands_the_state_module_shape(self):
        summary = dict(SUMMARY, nearby={
            "items": [{"name": "气之本源", "distance_m": 12.3, "high_value": True, "quest_item": False}],
            "characters": [{"name": "萨德哈", "distance_m": 6.5, "quest_links": [1]}],
            "radius_m": 35})
        brief = advice_model._render_brief(summary)
        self.assertIn("附近 35 m 内物品", brief)
        self.assertIn("气之本源 12.3 m（高价值）", brief)
        self.assertIn("附近角色", brief)
        self.assertIn("萨德哈 6.5 m（与任务有关）", brief)

    def test_a_fact_only_in_the_compact_block_still_grounds(self):
        summary = {"compact": "位置：RC_Main = 死神海岸（第二幕）",
                   "party": [{"name": "伊凡·本-梅兹", "action_points": 2}]}
        entry = {"severity": "info", "title": "位置", "advice": "在死神海岸。",
                 "basis": ["RC_Main 死神海岸（第二幕）"]}
        self.assertEqual(len(advice_model._ground([entry], summary)[0]), 1)


if __name__ == "__main__":
    unittest.main()
