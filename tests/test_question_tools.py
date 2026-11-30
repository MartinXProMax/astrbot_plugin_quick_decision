"""从完整问题配置到同一轮工具调用和日志。"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_v11_config import DecisionBooleanAnswer, DecisionChoiceAnswer  # isort: skip

from astrbot_plugin_quick_decision.config_util import (
    WORKFLOW_VERSION,
    PluginSettings,
    default_graph,
    default_decision_questions,
    default_questions,
    _load_graph,
    legacy_questions,
    load_questions,
    migrate_probability,
)
from astrbot_plugin_quick_decision.decision_engine import ask_decision
from engine_helpers import _parse_answers
from astrbot_plugin_quick_decision.decision_tools import run_tools
from astrbot_plugin_quick_decision.session_store import SessionStore
from astrbot_plugin_quick_decision.workflow_actions import migrate_actions


def choice(key):
    return DecisionChoiceAnswer(
        choice=key, probability=1.0, probabilities={key: 1.0}, confidence=1.0
    )


class QuestionToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.questions = [q.to_dict() for q in legacy_questions(default_decision_questions())]
        self.gate, _, self.length, self.trigger, self.picture = self.questions
        self.gate.update(id="speak", ask_private=True, instructions="现在要回吗？")
        self.picture["id"] = "illustration"
        self.trigger["enabled"] = False
        self.length["options"][0]["tool"] = "send_meme"

    async def evaluate(self, answers, scene="private_passive"):
        service = AsyncMock(return_value=answers)
        result = await ask_decision(
            SimpleNamespace(decision=SimpleNamespace(ask=service)),
            settings=PluginSettings(
                {"decision_questions": {"version": 2, "questions": self.questions}}
            ),
            scene=scene,
            is_private=scene == "private_passive",
            messages=[],
            at_or_quoted=False,
            memes=[{"id": "cat", "description": "点头"}],
        )
        return result, service

    async def test_edited_questions_decide_and_call_once_after_text(self):
        self.trigger.update(enabled=True, true_tool="", false_tool="send_meme")
        result, ask = await self.evaluate(
            {
                "speak": choice("reply"),
                "illustration": choice("cat"),
                "length": choice("short"),
                "use_meme": DecisionBooleanAnswer(probability=0),
            }
        )
        asked = ask.call_args.args[0]
        self.assertEqual(asked["speak"].instructions, "现在要回吗？")
        self.assertIn("点头", asked["illustration"].criteria["cat"])
        call = result.tool_calls["send_meme"]
        self.assertEqual(call.sources, ["length=short", "use_meme=false"])
        self.assertEqual(call.args, {"meme_id": "cat"})
        self.assertTrue(result.session_hints)
        send = AsyncMock(return_value=True)
        with patch(
            "astrbot_plugin_quick_decision.decision_tools.meme_chain",
            return_value=SimpleNamespace(chain=["image"]),
        ):
            ctx = SimpleNamespace(send_message=send)
            await asyncio.gather(
                *(
                    run_tools(ctx, umo="room", resolver=None, decision=result)
                    for _ in range(2)
                )
            )
        send.assert_awaited_once()
        self.assertEqual(call.status, "executed")

    async def test_missing_candidate_dry_run_and_silence_never_send(self):
        for gate, image, dry in [
            ("reply", "outside", False),
            ("reply", "cat", True),
            ("none", "cat", False),
        ]:
            with self.subTest(gate=gate, image=image, dry=dry):
                result, _ = await self.evaluate(
                    {
                        "speak": choice(gate),
                        "illustration": choice(image),
                        "length": choice("short"),
                    }
                )
                result.dry_run = dry
                ctx = SimpleNamespace(send_message=AsyncMock())
                await run_tools(ctx, umo="room", resolver=None, decision=result)
                ctx.send_message.assert_not_awaited()
                if gate == "none":
                    self.assertFalse(result.tool_calls)
                else:
                    self.assertEqual(result.tool_calls["send_meme"].status, "skipped")

    async def test_deleted_questions_stay_deleted_after_reload(self):
        self.questions.clear()
        for scene, expected in [
            ("private_passive", "none"),
            ("group_passive", "none"),
            ("group_proactive", "none"),
        ]:
            result, ask = await self.evaluate({}, scene)
            self.assertEqual(result.action, expected)
            self.assertFalse(result.tool_calls)
            ask.assert_not_awaited()
        self.assertEqual(len(load_questions("[]")[0]), 6)

    def test_reject_unknown_tools_and_ambiguous_role_before_save(self):
        self.questions.append(dict(self.picture, id="other"))
        self.assertIn(
            "只能启用一个",
            load_questions({"version": 2, "questions": self.questions}, strict=True)[1],
        )
        self.questions.pop()
        self.length["options"][0]["tool"] = "some_module.handler"
        self.assertIn(
            "工具",
            load_questions({"version": 2, "questions": self.questions}, strict=True)[1],
        )

    def test_loading_skips_only_the_conflicting_role(self):
        duplicate = dict(self.picture, id="duplicate_picture")
        self.questions.insert(0, dict(duplicate, id="disabled_picture", enabled=False))
        self.questions.extend([duplicate, dict(self.trigger, id="tone", enabled=True)])
        saved = {"version": 2, "questions": self.questions}
        questions, warning = load_questions(saved)
        expected_ids = [q["id"] for q in self.questions if q is not duplicate]
        expected_ids.insert(expected_ids.index("speak") + 1, "idle_speak")
        expected_ids.insert(expected_ids.index("target_message_id"), "address_message")
        self.assertEqual([q.id for q in questions], expected_ids)
        self.assertIn("duplicate_picture", warning)
        self.assertIn("illustration", warning)
        self.assertEqual(load_questions(saved, strict=True)[0], [])

    def test_branch_config_roundtrip_and_invalid_graphs(self):
        self.length["branches"] = {"short": "use_meme"}
        self.trigger["branches"] = {"true": "illustration"}
        saved = {"version": 2, "questions": self.questions}
        questions, warning = _load_graph(saved, strict=True)
        self.assertIsNone(warning)
        upgraded = {"version": 3, "questions": [q.to_dict() for q in questions]}
        self.assertEqual(_load_graph(upgraded, strict=True), (questions, None))
        for branches, message in [
            ({"true": "missing"}, "不存在"),
            ({"other": "length"}, "选项不存在"),
            ({"false": "use_meme"}, "循环"),
            ({"false": "length"}, "循环"),
            (["length"], "对象"),
        ]:
            self.trigger["branches"] = branches
            for strict in (True, False):
                questions, warning = load_questions(saved, strict=strict)
                self.assertEqual(questions, [])
                self.assertIn(message, warning)

    def test_legacy_invalid_configs_keep_the_old_defaults(self):
        # 旧默认题读入后，「使用插件判断阈值」换算成 50% 阈值。
        expected = [q.to_dict() for q in migrate_actions(migrate_probability(default_questions(default_decision_questions())))[0]]
        for old in ("{}", {}, [{"id": "action", "type": "boolean", "instructions": "旧问题"}]):
            with self.subTest(old=old):
                loaded, warning = load_questions(old)
                self.assertEqual([q.to_dict() for q in loaded], expected)
                self.assertIn("回退", warning)
                self.assertTrue(load_questions(old, strict=True)[1])
        self.assertEqual(load_questions('{"version": 2, "questions": []}'), ([], None))

    def test_post_question_stage_and_forward_links_are_validated(self):
        saved = {"version": 2, "questions": self.questions}
        self.gate["branches"] = {"reply": "length"}
        self.length["stage"] = "post_reply"
        questions, warning = _load_graph(saved, strict=True)
        self.assertIsNone(warning)
        upgraded = {"version": 3, "questions": [q.to_dict() for q in questions]}
        self.assertEqual(_load_graph(upgraded, strict=True), (questions, None))
        self.length["branches"] = {"short": "illustration"}
        self.assertIn("不能指向输出前", load_questions(saved, strict=True)[1])
        self.gate["stage"] = "post_reply"
        self.assertIn("只支持记录答案", load_questions(saved, strict=True)[1])
        self.gate["stage"] = "unknown"
        self.assertIn("阶段无效", load_questions(saved, strict=True)[1])

    def test_legacy_extra_fields_do_not_grant_new_roles_or_tools(self):
        old = dict(self.gate, id="tone")
        old["options"][1]["tool"] = "send_meme"
        questions, warning = _load_graph([old])
        self.assertIsNone(warning)
        self.assertEqual([q.id for q in questions if q.role == "action"], ["action", "idle_action"])
        tone = next(q for q in questions if q.id == "tone")
        self.assertEqual(tone.role, "answer")
        self.assertFalse(tone.use_threshold)
        self.assertFalse(any(o.tool for o in tone.options))

    def test_v3_invalid_triggers_fail_as_a_unit(self):
        base = [q.to_dict() for q in default_questions()]
        for condition in ({"event": "unknown"}, {"question": "action", "option": "none"},
                          {"question": "missing", "option": "short"}, {"question": "length", "option": "short"},
                          {"event": "message_received", "ask_with_parent": 1}, {"event": []}):
            with self.subTest(condition=condition):
                edited = [dict(q, triggers=[condition]) if q["id"] == "length" else q for q in base]
                questions, error = load_questions({"version": 3, "questions": edited})
                self.assertEqual(questions, [])
                self.assertTrue(error)
        duplicate = dict(base[0], id="second_gate")
        self.assertIn("已有", load_questions({"version": 3, "questions": [*base, duplicate]})[1])

    def test_target_gate_upgrade_preserves_inputs_and_remains_deleted_in_v4(self):
        base = [q.to_dict() for q in default_questions() if q.role != "target_gate"]
        target = next(q for q in base if q["role"] == "target")
        conditions = [{"question": "action", "option": "reply", "ask_with_parent": True},
                      {"question": "length", "option": "short"}]
        target["triggers"] = conditions
        for version in (3, 4):
            questions, warning = _load_graph({"version": version, "questions": base}, strict=True)
            self.assertIsNone(warning)
            gates = [q for q in questions if q.role == "target_gate"]
            if version == 4:
                self.assertEqual(gates, [])
            else:
                self.assertEqual(gates[0].triggers, conditions)
                self.assertEqual(next(q for q in questions if q.role == "target").triggers,
                                 [{"question": gates[0].id, "option": "true", "ask_with_parent": True}])
                saved = {"version": 4, "questions": [q.to_dict() for q in questions]}
                self.assertEqual(_load_graph(saved, strict=True), (questions, None))
        target["enabled"] = False
        self.assertFalse(any(q.role == "target_gate" for q in _load_graph({"version": 3, "questions": base})[0]))

    def test_migrate_renamed_gate_collision_and_conflicting_silence_edge(self):
        self.gate["branches"] = {"none": "length", "proactive": "illustration"}
        self.gate["proactive_instructions"] = "冷场问这个"
        self.questions.append({"id": "idle_speak", "type": "boolean", "instructions": "另一个问题"})
        migrated, warning = _load_graph({"version": 2, "questions": self.questions})
        q = {item.id: item for item in migrated}
        self.assertIn("沉默", warning)
        self.assertEqual(q["length"].triggers, [])
        self.assertEqual(q["idle_speak_2"].instructions, "冷场问这个")
        self.assertEqual(q["illustration"].triggers, [{"question":"idle_speak_2", "option":"proactive"}])
        self.assertEqual(_load_graph({"version": 3, "questions":[item.to_dict() for item in migrated]})[1], None)

    async def test_tool_receipt_updates_only_its_original_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp), log_limit=2)
            for key in ("first", "second"):
                await store.append_log(
                    {"round_id": key, "raw": {"p": 0.5}, "tool_calls": []}
                )
            await store.update_tool_log("first", [{"status": "failed"}])
            await store.update_tool_log("already-pruned", [])
            second, first = store.recent_logs()
            self.assertEqual(second["tool_calls"], [])
            self.assertEqual(first["raw"], {"p": 0.5})
            self.assertEqual(first["tool_calls"], [{"status": "failed"}])


class ProbabilityConfigTests(unittest.TestCase):
    """版本 7 按题设置阈值和抽签；读入旧版本时，把原来的全局阈值和温度换算到每道题。"""

    @staticmethod
    def old_graph(**boolean):
        gate = {"id": "gate", "type": "choice", "instructions": "说话？", "use_threshold": True,
                "triggers": [{"event": "message_received"}],
                "options": [{"id": "none", "criteria": "不说"}, {"id": "reply", "criteria": "说"}],
                "actions": {"reply": [{"tool": "request_reply"}]}, "default_option": "none"}
        flag = {"id": "flag", "type": "boolean", "instructions": "配图？", "use_threshold": True,
                "triggers": [{"question": "gate", "option": "reply"}], "actions": {}, **boolean}
        plain = {"id": "plain", "type": "boolean", "instructions": "追问？",
                 "triggers": [{"question": "gate", "option": "reply"}], "actions": {}}
        return {"version": 6, "questions": [gate, flag, plain]}

    def test_old_global_threshold_moves_onto_the_questions_that_used_it(self):
        questions = {q.id: q for q in PluginSettings({"choice_threshold": 0.7,
                                                      "decision_questions": self.old_graph()}).decision_questions}
        self.assertEqual({key: q.threshold for key, q in questions.items()}, {"gate": 0.7, "flag": 0.7, "plain": None})
        self.assertFalse(any(q.use_threshold for q in questions.values()))
        self.assertNotIn("use_threshold", questions["gate"].to_dict())

    def test_weighted_threshold_boolean_becomes_an_equivalent_threshold(self):
        # 旧规则：勾了阈值的是否题一改权重就不看阈值，「是」的概率 × 权重不低于「否」时判为是。
        for weights in ((3, 1), (1, 4), (0, 1), (2, 0)):
            with self.subTest(weights=weights):
                graph = self.old_graph(true_weight=weights[0], false_weight=weights[1])
                settings = PluginSettings({"choice_threshold": 0.9, "decision_questions": graph})
                flag = next(q for q in settings.decision_questions if q.id == "flag")
                self.assertEqual((flag.true_weight, flag.false_weight), tuple(float(w > 0) for w in weights))
                for p in (0.01, 0.1, 0.2, 0.3, 0.45, 0.55, 0.7, 0.85, 0.99):
                    before = p * weights[0] >= (1 - p) * weights[1] and weights[0] > 0
                    result = _parse_answers({"gate": DecisionChoiceAnswer(choice="reply", probability=1, probabilities={"none": 0, "reply": 1}, confidence=1),
                                             "flag": DecisionBooleanAnswer(probability=p)},
                                            scene="group_passive", settings=settings, memes=[])
                    self.assertEqual(result.answers["flag"], before, p)

    def test_version_7_reads_per_question_settings_and_ignores_the_old_globals(self):
        saved = {"version": WORKFLOW_VERSION, "questions": [q.to_dict() for q in default_graph()]}
        loaded = PluginSettings({"choice_threshold": 0.9, "choice_temperature": 1, "decision_questions": saved})
        self.assertEqual([q.to_dict() for q in loaded.decision_questions], saved["questions"])
        thresholds = {q.id: q.threshold for q in default_graph() if q.threshold is not None}
        self.assertEqual(thresholds, dict.fromkeys(
            ("action", "idle_action", "address_message", "use_meme", "meme_id", "use_voice"), 0.5))
        self.assertFalse(any(q.sample for q in default_graph()))

    def test_version_7_rejects_the_old_flag_and_invalid_values(self):
        base = default_graph()[0].to_dict()
        for field, value, message in (
            ("use_threshold", True, "use_threshold 已停用"),
            ("threshold", 1.5, "阈值"), ("threshold", True, "阈值"), ("threshold", "0.5", "阈值"),
            ("threshold", float("nan"), "阈值"), ("sample", "yes", "sample"),
        ):
            with self.subTest(field=field, value=value):
                question = {**base, field: value}
                questions, error = load_questions({"version": WORKFLOW_VERSION, "questions": [question]}, strict=True)
                self.assertEqual(questions, [])
                self.assertIn(message, error)
        accepted, error = load_questions({"version": WORKFLOW_VERSION, "questions": [{**base, "threshold": 0, "sample": True}]},
                                         strict=True)
        self.assertIsNone(error)
        self.assertEqual((accepted[0].threshold, accepted[0].sample), (0.0, True))
