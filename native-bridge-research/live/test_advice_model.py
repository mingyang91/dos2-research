"""Tests for the advice adapter, with a faked pi process -- no model is called.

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

MODELS = {
    "providers": {
        "gateway": {
            "api": "openai-completions",
            "baseUrl": "http://127.0.0.1:9/v1",
            "models": [
                # ranked by price for the 963/250 budget
                {"id": "vendor/pricey-model", "cost": {"input": 4, "output": 20}},
                {"id": "vendor/cheap-model", "cost": {"input": 0.15, "output": 0.6}},
                {"id": "vendor/cheapest-model", "cost": {"input": 0.01, "output": 0.04}},
                # every one of these is skipped for a stated reason
                {"id": "vendor/cheapest-model:free", "cost": {"input": 0, "output": 0}},
                {"id": "vendor/free-tier-model", "cost": {"input": 0, "output": 0}},
                {"id": "vendor/same-price:batch", "cost": {"input": 0.01, "output": 0.04}},
                {"id": "group/personal", "cost": {"input": 0, "output": 0}},
                {"id": "vendor/unpriced-model"},
                {"id": "vendor/partial-cost", "cost": {"input": 0.01}},
            ],
        }
    }
}


def stream(text, usage=None, role="assistant"):
    """The JSONL event stream pi writes in --mode json."""
    usage = usage if usage is not None else {
        "input": 1013, "output": 210, "totalTokens": 1223,
        "cost": {"input": 0.0000101, "output": 0.0000084, "total": 0.0000185},
    }
    records = [
        {"type": "session", "version": 3, "id": "s", "cwd": "/tmp"},
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "message_end", "message": {"role": "user", "content": "局面摘要"}},
        {"type": "message_start", "message": {"role": "assistant", "content": []}},
        {"type": "message_update", "usage": usage,
         "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": text[:10]}},
        {"type": "message_end", "message": {"role": role,
                                            "content": [{"type": "text", "text": text}],
                                            "usage": usage}},
        {"type": "turn_end", "message": {"role": role}, "toolResults": []},
        {"type": "agent_end", "messages": [], "willRetry": False},
        {"type": "agent_settled", "aborted": False},
    ]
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
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.models = self.root / "models.json"
        self.models.write_text(json.dumps(MODELS), encoding="utf-8")
        self.binary = self.root / "pi"
        self.binary.write_text("#!/bin/sh\n", encoding="utf-8")
        environment = {"DOS2_ADVISOR_MODELS": str(self.models),
                       "DOS2_ADVISOR_PI": str(self.binary),
                       "DOS2_ADVISOR_THINKING": "off"}
        patcher = mock.patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("DOS2_ADVISOR_DISABLE", "DOS2_ADVISOR_MODEL"):
            self.assertNotIn(name, os.environ)
        self.selection = {"provider": "gateway", "model": "vendor/cheapest-model",
                          "input_per_million": 0.01, "output_per_million": 0.04,
                          "usd_per_call": 1.963e-05, "source": "cheapest per call"}

    def ask(self, stdout="", code=0, stderr="", timeout=None):
        """Run ask() against a fake pi that writes `stdout` and exits with `code`."""
        run = mock.Mock(return_value=(code, stdout or "", stderr))
        patches = [mock.patch.object(advice_model, "_run", run),
                   mock.patch.object(advice_model, "select_model", return_value=self.selection)]
        with patches[0] as run, patches[1]:
            if timeout is None:
                result = advice_model.ask(SUMMARY)
            else:
                result = advice_model.ask(SUMMARY, timeout=timeout)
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
        self.assertEqual(result["usage"]["model"], "vendor/cheapest-model")
        self.assertAlmostEqual(result["usage"]["cost_usd"], 1.85e-05, places=8)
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
        run = mock.Mock(side_effect=subprocess.TimeoutExpired("pi", 20.0))
        with mock.patch.object(advice_model, "_run", run), \
                mock.patch.object(advice_model, "select_model", return_value=self.selection):
            result = advice_model.ask(SUMMARY, timeout=20.0)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["advice"], [])
        self.assertIn("超时 20 秒", result["reason"])
        self.assertIn("cheapest-model", result["reason"])
        self.assertIsInstance(result["duration_s"], float)

    def test_non_zero_exit_returns_unavailable_with_the_last_line(self):
        result = self.ask(stdout="", code=1, stderr="pi: 401 Unauthorized\n")
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("退出码 1", result["reason"])
        self.assertIn("401", result["reason"])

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

    def test_a_broken_selection_step_never_raises(self):
        with mock.patch.object(advice_model, "select_model", side_effect=RuntimeError("boom")):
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


class RedactionTests(AdapterCase):
    def test_credentials_in_stderr_do_not_reach_the_reason(self):
        result = self.ask(stdout="", code=2, stderr="auth failed for Bearer abcdef1234567890xyz\n")
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("abcdef1234567890xyz", result["reason"])
        self.assertIn("<redacted>", result["reason"])


class CommandShapeTests(AdapterCase):
    def test_child_process_gets_the_users_config_root_not_the_parent_session(self):
        with mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": "/some/session/agent",
                                         "PI_MODEL": "deepseek/something",
                                         "PI_PROVIDER": "openrouter",
                                         "PI_SESSION_FILE": "/some/session.jsonl"}):
            environment = advice_model._child_env()
        self.assertEqual(environment["PI_CODING_AGENT_DIR"], str(Path.home() / ".pi/agent"))
        self.assertNotIn("PI_MODEL", environment)
        self.assertNotIn("PI_PROVIDER", environment)
        self.assertNotIn("PI_SESSION_FILE", environment)

    def test_config_root_can_be_pointed_elsewhere(self):
        with mock.patch.dict(os.environ, {"DOS2_ADVISOR_AGENT_DIR": "/tmp/other-agent"}):
            self.assertEqual(advice_model._child_env()["PI_CODING_AGENT_DIR"], "/tmp/other-agent")

    def test_command_isolates_the_completion(self):
        self.answered({"suggestions": []})
        command = self.run.call_args.args[0]
        for flag in ("-p", "--mode", "--no-session", "--no-tools", "--no-extensions",
                     "--no-mcp", "--no-skills", "--no-prompt-templates",
                     "--no-context-files", "--system-prompt"):
            self.assertIn(flag, command)
        self.assertEqual(command[command.index("--mode") + 1], "json")
        self.assertEqual(command[command.index("--model") + 1], "vendor/cheapest-model")
        self.assertEqual(command[command.index("--provider") + 1], "gateway")
        self.assertEqual(command[command.index("--thinking") + 1], "off")
        # the state block travels as the prompt and carries the facts, not the whole save
        prompt = command[-1]
        self.assertIn("局面摘要", prompt)
        self.assertIn("伊凡·本-梅兹", prompt)
        self.assertIn("837/837", prompt)

    def test_timeout_defaults_to_twenty_seconds(self):
        self.assertEqual(inspect.signature(advice_model.ask).parameters["timeout"].default, 20.0)
        self.assertEqual(advice_model.DEFAULT_TIMEOUT, 20.0)

    def test_timeout_is_passed_to_the_process(self):
        self.answered({"suggestions": []}, timeout=7.5)
        self.assertEqual(self.run.call_args.args[1], 7.5)


class AvailabilityTests(AdapterCase):
    def test_available_with_a_pi_binary_and_a_priced_model(self):
        self.assertTrue(advice_model.available())

    def test_unavailable_when_turned_off(self):
        with mock.patch.dict(os.environ, {"DOS2_ADVISOR_DISABLE": "true"}):
            self.assertFalse(advice_model.available())

    def test_the_panels_own_off_switch_also_disables_it(self):
        with mock.patch.dict(os.environ, {"DOS2_ADVICE_MODEL": "off"}):
            self.assertFalse(advice_model.available())
            self.assertEqual(advice_model.ask(SUMMARY)["status"], "unavailable")

    def test_unavailable_without_a_pi_binary(self):
        with mock.patch.object(advice_model, "_pi_path", return_value=None):
            self.assertFalse(advice_model.available())

    def test_unavailable_when_the_configured_binary_is_missing(self):
        with mock.patch.dict(os.environ, {"DOS2_ADVISOR_PI": str(self.root / "nope")}):
            self.assertFalse(advice_model.available())

    def test_unavailable_without_a_models_file(self):
        with mock.patch.dict(os.environ, {"DOS2_ADVISOR_MODELS": str(self.root / "nope.json")}):
            self.assertFalse(advice_model.available())
            self.assertEqual(advice_model.ask(SUMMARY)["status"], "unavailable")

    def test_unavailable_when_every_model_is_excluded(self):
        broken = {"providers": {"gateway": {"models": [
            {"id": "vendor/free-tier-model", "cost": {"input": 0, "output": 0}},
            {"id": "group/personal", "cost": {"input": 0, "output": 0}},
            {"id": "vendor/unpriced-model"}]}}}
        self.models.write_text(json.dumps(broken), encoding="utf-8")
        self.assertFalse(advice_model.available())


class SelectionTests(AdapterCase):
    def test_cheapest_priced_model_wins(self):
        rows = advice_model.candidates()
        self.assertEqual(rows[0]["model"], "vendor/cheapest-model")
        self.assertEqual([row["model"] for row in rows],
                         ["vendor/cheapest-model", "vendor/cheap-model", "vendor/pricey-model"])
        self.assertLess(rows[0]["usd_per_call"], rows[1]["usd_per_call"])

    def test_excluded_models_are_not_offered(self):
        offered = {row["model"] for row in advice_model.candidates()}
        for model in ("vendor/cheapest-model:free", "vendor/free-tier-model",
                      "vendor/same-price:batch", "group/personal",
                      "vendor/unpriced-model", "vendor/partial-cost"):
            self.assertNotIn(model, offered)

    def test_environment_override_wins(self):
        with mock.patch.dict(os.environ, {"DOS2_ADVISOR_MODEL": "vendor/pricey-model"}):
            choice = advice_model.select_model()
        self.assertEqual(choice["model"], "vendor/pricey-model")
        self.assertEqual(choice["source"], "DOS2_ADVISOR_MODEL")

    def test_override_may_name_a_model_the_ranking_skips(self):
        with mock.patch.dict(os.environ, {"DOS2_ADVISOR_MODEL": "gateway/group/personal"}):
            choice = advice_model.select_model()
        self.assertEqual((choice["provider"], choice["model"]), ("gateway", "group/personal"))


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
