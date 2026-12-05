"""主动发言的生成容错（备用模型、重试次数、按轮截断）与重启后恢复会话状态。"""

import json
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_official_inbound_handoff import FakeConvMgr, FakeConversation, _drain_proactive, _make_plugin
from astrbot_plugin_quick_decision.models import BufferedMessage, DecisionResult, SessionProfile
from astrbot_plugin_quick_decision.reply_generator import generate_text
from astrbot_plugin_quick_decision.session_store import SessionStore


class _Provider:
    async def text_chat(self, prompt=None, contexts=None, request_max_retries=None, **_k):
        return None


class _LegacyProvider:
    async def text_chat(self, prompt=None, contexts=None, **_k):
        return None


def _context(config, outcomes, providers=None, conversation=None):
    calls = []

    async def llm_generate(**kwargs):
        calls.append(kwargs)
        outcome = outcomes[kwargs["chat_provider_id"]]
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(completion_text=outcome)

    providers = providers or {}
    context = SimpleNamespace(
        conversation_manager=FakeConvMgr(conversation),
        get_current_chat_provider_id=AsyncMock(return_value="main"),
        get_config=lambda umo: config,
        get_provider_by_id=lambda pid: providers.get(pid),
        llm_generate=llm_generate,
    )
    return context, calls


def _result():
    return DecisionResult(action="proactive", scene="group_proactive", trigger_event="silence_elapsed")


class GenerationResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def test_falls_back_to_backup_models_with_agent_retries(self):
        for key in ("agent", "agent_runner"):  # 4.30 / 4.29
            with self.subTest(key):
                config = {key: {"config": {"model": {"fallback_provider_ids": ["main", "b1", "b2"],
                                                     "request_max_retries": 3}}}}
                context, calls = _context(config, {"main": RuntimeError("503"), "b1": "  ", "b2": "嗨"},
                                          providers={"main": _Provider(), "b1": _LegacyProvider(), "b2": _Provider()})
                self.assertEqual(await generate_text(context, umo="g", decision=_result()), "嗨")
                self.assertEqual([c["chat_provider_id"] for c in calls], ["main", "b1", "b2"])
                self.assertEqual(calls[0]["request_max_retries"], 3)
                # 不认识这个参数的模型接口不传，免得直接报错。
                self.assertNotIn("request_max_retries", calls[1])
                self.assertEqual(context.conversation_manager.updated[0]["history"][-1],
                                 {"role": "assistant", "content": "嗨"})

    async def test_all_models_failing_raises_and_writes_nothing(self):
        config = {"agent": {"config": {"model": {"fallback_provider_ids": ["b1"]}}}}
        context, calls = _context(config, {"main": RuntimeError("down"), "b1": RuntimeError("also down")})
        with self.assertRaisesRegex(RuntimeError, "also down"):
            await generate_text(context, umo="g", decision=_result())
        self.assertEqual(len(calls), 2)
        self.assertEqual(context.conversation_manager.updated, [])

    async def test_no_config_keeps_single_call_without_extra_arguments(self):
        context, calls = _context(None, {"main": "嗨"})
        self.assertEqual(await generate_text(context, umo="g", decision=_result()), "嗨")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("request_max_retries", calls[0])

    async def test_stops_switching_models_once_the_silence_is_broken(self):
        config = {"agent": {"config": {"model": {"fallback_provider_ids": ["b1"]}}}}
        context, calls = _context(config, {"main": RuntimeError("down"), "b1": "嗨"})
        with self.assertRaises(RuntimeError):
            await generate_text(context, umo="g", decision=_result(), interrupted=lambda: True)
        self.assertEqual(len(calls), 1)

    async def test_history_is_cut_to_the_agent_turn_limit(self):
        history = [{"role": "system", "content": "s"}]
        for i in range(4):
            history += [{"role": "user", "content": f"u{i}"}, {"role": "assistant", "content": f"a{i}"}]
        conversation = FakeConversation()
        conversation.history = json.dumps(history)
        for max_turns, expected in ((2, ["s", "u2", "a2", "u3", "a3"]), (-1, [h["content"] for h in history])):
            with self.subTest(max_turns=max_turns):
                config = {"agent_runner": {"config": {"compression": {"max_turns": max_turns}}}}
                context, calls = _context(config, {"main": "嗨"}, conversation=conversation)
                await generate_text(context, umo="g", decision=_result())
                self.assertEqual([c["content"] for c in calls[0]["contexts"]], expected)
                # 写回历史仍以完整历史为底。
                self.assertEqual(context.conversation_manager.updated[0]["history"][:len(history)], history)


class SessionStateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _plugin(self):
        plugin, main = _make_plugin(self.tmp.name)
        plugin.context.get_config = lambda umo: {"timezone": "UTC"}
        plugin.config["group"].update(enable_proactive_after_silence=True, silence_seconds=60, hourly_proactive_limit=3)
        plugin._self_generate_and_send = AsyncMock()
        return plugin, main

    def _fill(self, plugin, now):
        profile = SessionProfile("aiocqhttp:GroupMessage:1", False, platform_id="aiocqhttp", session_id="1", bot_id="b")
        for i, ts in enumerate((now - 300, now - 200)):
            plugin.sessions.append_message(profile, BufferedMessage(
                message_id=f"m{i}", sender_id="u", sender_name="小明", role="user", text=f"第{i}句", timestamp=ts,
                is_at_bot=i == 1), 20)
        runtime = plugin.sessions.get(profile.umo)
        runtime.display_name = "测试群"
        runtime.proactive_times.extend([now - 100])
        return profile

    async def test_restart_restores_buffer_and_cold_chat_still_fires(self):
        now = time.time()
        old, _ = self._plugin()
        profile = self._fill(old, now)
        await old.terminate()

        new, main = self._plugin()
        runtime = new.sessions.get(profile.umo)
        self.assertIsNotNone(runtime)
        self.assertEqual(runtime.profile, profile)
        self.assertEqual(runtime.display_name, "测试群")
        self.assertEqual([m.text for m in runtime.messages], ["第0句", "第1句"])
        self.assertTrue(runtime.messages[1].is_at_bot)
        self.assertEqual(runtime.consumed_seq, runtime.seq)
        self.assertEqual(len(runtime.proactive_times), 1)

        seen = {}

        async def ask(*_a, **k):
            seen["messages"] = [m.text for m in k["messages"]]
            return DecisionResult(action="proactive", scene=k["scene"], trigger_event=k["trigger_event"])

        with patch.object(main, "ask_decision", ask):
            await new._check_silence()
            await _drain_proactive(new)
            new._self_generate_and_send.assert_awaited_once()
            self.assertEqual(seen["messages"], ["第0句", "第1句"])
            await new.terminate()
            # 已评估过的这段冷场重启后不再开口。
            again, _ = self._plugin()
            again._self_generate_and_send = AsyncMock()
            await again._check_silence()
            await _drain_proactive(again)
            again._self_generate_and_send.assert_not_awaited()
        await again.terminate()

    async def test_stale_sessions_and_bad_files_are_skipped(self):
        now = time.time()
        store = SessionStore(__import__("pathlib").Path(self.tmp.name))
        profile = SessionProfile("old", False)
        store.append_message(profile, BufferedMessage(message_id="1", sender_id="u", sender_name="u", role="user",
                                                      text="很久以前", timestamp=now - 90000), 20)
        store.get("old").last_user_ts = now - 90000
        store.save_state()
        self.assertEqual(SessionStore(store.data_dir).load_state(), 0)
        store.state_path.write_text("{broken", encoding="utf-8")
        self.assertEqual(SessionStore(store.data_dir).load_state(), 0)
        store.state_path.write_text(json.dumps({"version": 1, "sessions": [{"profile": {}}, {"nope": 1}]}),
                                    encoding="utf-8")
        self.assertEqual(SessionStore(store.data_dir).load_state(), 0)

    async def test_live_session_is_not_overwritten_by_the_snapshot(self):
        now = time.time()
        old, _ = self._plugin()
        profile = self._fill(old, now)
        old.sessions.save_state()
        store = SessionStore(old.sessions.data_dir)
        store.append_message(profile, BufferedMessage(message_id="new", sender_id="u", sender_name="u", role="user",
                                                      text="刚到", timestamp=now), 20)
        self.assertEqual(store.load_state(), 0)
        self.assertEqual([m.text for m in store.get(profile.umo).messages], ["刚到"])


if __name__ == "__main__":
    unittest.main()
