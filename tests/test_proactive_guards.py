"""冷场与定时发言的守卫：冷场被打破就不再开口、遵守 AstrBot 的 LLM 开关、冷却和上限过后仍会评估。"""

import sys
import tempfile
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_official_inbound_handoff import FakeConvMgr, _drain_proactive, _make_plugin
from astrbot_plugin_quick_decision.models import BufferedMessage, DecisionResult, SessionProfile
from astrbot_plugin_quick_decision.reply_generator import generate_text


def timer_question():
    return dict(id="timer", type="boolean", instructions="现在适合开口吗？", true_weight=1, false_weight=0,
                decision_mode="random", triggers=[dict(event="timer_elapsed", interval_seconds=60)],
                actions={"true": [{"tool": "request_reply"}]})


class ProactiveGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.plugin, self.main = _make_plugin(self.tmp.name)
        self.config = {"timezone": "UTC"}
        self.plugin.context.get_config = lambda umo: self.config
        self.plugin._self_generate_and_send = AsyncMock()
        self.plugin.config["cooldown_seconds"] = 0
        self.plugin.config["group"].update(enable_proactive_after_silence=True, silence_seconds=60,
                                           hourly_proactive_limit=3)
        self.profile = SessionProfile("group", False)
        self.runtime = self.plugin.sessions.ensure(self.profile)
        self.runtime.last_user_ts = 1000
        self.asked = 0
        self.on_ask = None

        async def ask(*_a, **k):
            self.asked += 1
            if self.on_ask:
                self.on_ask()
            return DecisionResult(action="proactive", scene=k["scene"], trigger_event=k["trigger_event"])

        patcher = patch.object(self.main, "ask_decision", ask)
        patcher.start()
        self.addCleanup(patcher.stop)

    def user_says(self, text="我回来了", ts=1065):
        self.plugin.sessions.append_message(self.profile, BufferedMessage(
            message_id=f"m{ts}", sender_id="u", sender_name="u", role="user", text=text, timestamp=ts), 20)

    async def silence_check(self, now):
        with patch("time.time", return_value=now):
            await self.plugin._check_silence()
            await _drain_proactive(self.plugin)

    async def test_message_during_decision_cancels_cold_message(self):
        self.on_ask = self.user_says
        await self.silence_check(1070)
        self.plugin._self_generate_and_send.assert_not_awaited()
        log = self.plugin.sessions.recent_logs()[0]
        self.assertEqual(log["trigger_event"], "silence_elapsed")
        self.assertIs(log["reply_sent"], False)

    async def test_message_during_generation_skips_history_and_send(self):
        del self.plugin._self_generate_and_send
        self.plugin.context.get_current_chat_provider_id = AsyncMock(return_value="provider")

        async def llm_generate(**_k):
            self.user_says()
            return SimpleNamespace(completion_text="好安静啊")

        self.plugin.context.llm_generate = llm_generate
        sent = AsyncMock()
        with patch.object(self.main, "send_decision_message", sent):
            await self.silence_check(1070)
        sent.assert_not_awaited()
        self.assertEqual(self.plugin.context.conversation_manager.updated, [])
        self.assertEqual(len(self.runtime.proactive_times), 0)

    async def test_generate_text_does_not_write_history_when_interrupted(self):
        conv = FakeConvMgr()
        context = SimpleNamespace(conversation_manager=conv, get_current_chat_provider_id=AsyncMock(return_value="p"),
                                  llm_generate=AsyncMock(return_value=SimpleNamespace(completion_text="嗨")))
        result = DecisionResult(action="proactive", scene="group_proactive", trigger_event="silence_elapsed")
        self.assertEqual(await generate_text(context, umo="group", decision=result, interrupted=lambda: True), "")
        self.assertEqual(conv.updated, [])
        self.assertEqual(await generate_text(context, umo="group", decision=result, interrupted=lambda: False), "嗨")
        self.assertEqual(len(conv.updated), 1)

    async def test_timer_round_is_not_cancelled_by_new_messages(self):
        self.plugin.config["decision_questions"] = {"version": 5, "questions": [timer_question()]}
        self.on_ask = self.user_says
        for now in (1000, 1060):
            with patch("time.time", return_value=now):
                await self.plugin._check_timers()
                await _drain_proactive(self.plugin)
        self.plugin._self_generate_and_send.assert_awaited_once()

    async def test_llm_switches_block_cold_and_timer_messages(self):
        session_off = types.ModuleType("astrbot.core.star.session_llm_manager")
        session_off.SessionServiceManager = SimpleNamespace(is_llm_enabled_for_session=AsyncMock(return_value=False))
        cases = (
            ("AI 能力关闭（4.29 / 4.30 会话覆盖）", {"timezone": "UTC", "provider_settings": {"enable": False}}, {}),
            ("4.29 会话 LLM 关闭", {"timezone": "UTC"}, {"astrbot.core.star.session_llm_manager": session_off}),
        )
        self.plugin.config["decision_questions"] = {"version": 5, "questions": [timer_question()]}
        for label, config, modules in cases:
            with self.subTest(label), patch.dict(sys.modules, modules):
                self.config = config
                self.runtime.silence_evaluated_at_user_ts = 0
                self.runtime.timer_due.clear()
                self.plugin._self_generate_and_send.reset_mock()
                await self.silence_check(1070)
                for now in (1000, 1060):
                    with patch("time.time", return_value=now):
                        await self.plugin._check_timers()
                        await _drain_proactive(self.plugin)
                self.plugin._self_generate_and_send.assert_not_awaited()
        # 开关打开（4.30 没有 session_llm_manager 模块）时照常开口。
        with patch.dict(sys.modules, {"astrbot.core.star.session_llm_manager": None}):
            self.config = {"timezone": "UTC"}
            self.runtime.silence_evaluated_at_user_ts = 0
            await self.silence_check(1070)
        self.plugin._self_generate_and_send.assert_awaited_once()

    async def test_cooldown_longer_than_silence_delays_instead_of_dropping(self):
        self.plugin.config["cooldown_seconds"] = 300
        self.runtime.last_bot_ts = 990
        await self.silence_check(1070)
        self.assertEqual(self.asked, 0)
        self.assertEqual(self.runtime.last_decision.raw["skip_reason"], "冷却中跳过")
        await self.silence_check(1300)
        self.plugin._self_generate_and_send.assert_awaited_once()
        await self.silence_check(1400)
        self.plugin._self_generate_and_send.assert_awaited_once()

    async def test_hourly_quota_delays_until_a_slot_frees(self):
        self.runtime.proactive_times.extend([500, 600, 700])
        await self.silence_check(1070)
        self.assertEqual(self.asked, 0)
        await self.silence_check(4101)
        self.plugin._self_generate_and_send.assert_awaited_once()

    async def test_disabled_cold_chat_still_ends_the_silence(self):
        self.plugin.config["group"]["enable_proactive_after_silence"] = False
        await self.silence_check(1070)
        self.assertEqual(self.runtime.silence_evaluated_at_user_ts, 1000)
        self.assertEqual(self.asked, 0)


if __name__ == "__main__":
    unittest.main()
