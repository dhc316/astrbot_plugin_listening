"""Behavior tests using the real AstrBot SDK and simulated network boundaries."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

package_root = Path(__file__).resolve().parents[1]
test_output = package_root / "_validation"
test_output.mkdir(exist_ok=True)
os.environ["ASTRBOT_ROOT"] = tempfile.mkdtemp(
    prefix="listening_v2_test_", dir=test_output
)
sys.path.insert(0, str(package_root.parent))
package_spec = importlib.util.spec_from_file_location(
    "astrbot_plugin_listening_v2",
    package_root / "__init__.py",
    submodule_search_locations=[str(package_root)],
)
package = importlib.util.module_from_spec(package_spec)
sys.modules["astrbot_plugin_listening_v2"] = package
package_spec.loader.exec_module(package)

from astrbot.api.event import AstrMessageEvent  # noqa: E402
from astrbot.api.message_components import Plain  # noqa: E402
from astrbot.api.platform import (  # noqa: E402
    AstrBotMessage,
    MessageMember,
    MessageType,
    PlatformMetadata,
)
from astrbot.api.provider import (  # noqa: E402
    DecisionBooleanAnswer,
    DecisionProvider,
    Provider,
    ProviderRequest,
)
from astrbot.core.provider.decision import DecisionService  # noqa: E402
from astrbot_plugin_listening_v2.config import Settings, normalize  # noqa: E402
from astrbot_plugin_listening_v2.judge import Judge, Verdict, parse  # noqa: E402
from astrbot_plugin_listening_v2.main import (  # noqa: E402
    EXTRA,
    EnabledGroups,
    ListeningPlugin,
    group_key,
)
from astrbot_plugin_listening_v2.state import Store  # noqa: E402


class Event(AstrMessageEvent):
    def __init__(
        self, text="普通讨论", *, user="u1", group="g1", bot="bot1", explicit=False
    ):
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE
        message.self_id = bot
        message.session_id = f"{group}:{user}"
        message.message_id = "test"
        message.group_id = group
        message.sender = MessageMember(user, user)
        message.message = [Plain(text)]
        message.message_str = text
        message.raw_message = {}
        super().__init__(
            text, message, PlatformMetadata("test", "test", bot), message.session_id
        )
        self.is_at_or_wake_command = explicit
        self.delivered = []
        self.fail_send = False

    async def send(self, message):
        if self.fail_send:
            raise OSError("simulated platform failure")
        self.delivered.append(message)
        self._has_send_oper = True

    async def send_streaming(self, generator, use_fallback=False):
        async for message in generator:
            await self.send(message)


class Context:
    def __init__(self):
        conversation = SimpleNamespace(cid="cid", history="[]", persona_id=None)
        self.conversation_manager = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="cid"),
            new_conversation=AsyncMock(return_value="new-cid"),
            get_conversation=AsyncMock(return_value=conversation),
        )
        self.provider = Mock(spec=Provider)
        self.llm_generate = AsyncMock(
            return_value=SimpleNamespace(
                role="assistant",
                completion_text='{"reply": true, "confidence": 0.9}',
            )
        )
        self.decision = SimpleNamespace(
            ask=AsyncMock(return_value={"reply": DecisionBooleanAnswer(0.9)})
        )

    def get_provider_by_id(self, provider_id):
        return self.provider


def response(text="回答", role="assistant"):
    return SimpleNamespace(completion_text=text, role=role, result_chain=None)


class SettingsTests(unittest.TestCase):
    def test_normalization(self):
        self.assertEqual(normalize(" Ｂ\u200bot   你好 "), "bot 你好")

    def test_bad_numbers_are_finite(self):
        for value in ("Infinity", "NaN", None, [], {}):
            s = Settings.load(
                {
                    "max_rounds": value,
                    "judge_schedule": [{"every_seconds": value}],
                }
            )
            self.assertEqual(s.max_rounds, 3)
            self.assertEqual(s.schedule[0].seconds, 0)

    def test_default_staircase(self):
        s = Settings.load({})
        self.assertEqual(s.stage(29).messages, 1)
        self.assertEqual(s.stage(30).messages, 3)
        self.assertEqual(s.stage(90).messages, 5)

    def test_string_boolean_and_empty_words(self):
        s = Settings.load({"enabled": "false", "pointer_words": []})
        self.assertFalse(s.enabled)
        self.assertEqual(s.pointer_words, ())

    def test_schema_defaults_agree(self):
        schema = json.loads(
            (Path(__file__).parents[1] / "_conf_schema.json").read_text("utf-8")
        )
        self.assertEqual(
            Settings.load({}),
            Settings.load({key: item["default"] for key, item in schema.items()}),
        )


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.s = Settings(max_rounds=3)
        self.store = Store(self.s)
        self.chat = self.store.get("group")
        self.root = self.store.reply(self.chat, "force", 0)
        self.assertTrue(self.store.commit(self.root, 0))

    def test_initial_reply_counts_as_one(self):
        self.assertEqual(self.chat.rounds, 1)

    def test_limit_three_closes_after_two_continuations(self):
        for now in (10, 20):
            reply = self.store.reply(self.chat, "auto", now)
            self.assertTrue(self.store.commit(reply, now))
        self.assertEqual(self.chat.rounds, 3)
        self.assertFalse(self.chat.active(21, 3))
        self.assertIsNone(self.store.reply(self.chat, "auto", 21))

    def test_force_bypasses_old_limit_and_expiry(self):
        self.chat.rounds = 3
        reply = self.store.reply(self.chat, "force", 1000)
        self.assertTrue(self.store.commit(reply, 1000))
        self.assertEqual(self.chat.rounds, 1)

    def test_renewal_preserves_staircase_origin(self):
        reply = self.store.reply(self.chat, "auto", 100)
        self.store.commit(reply, 100)
        self.assertEqual(self.chat.started_at, 0)
        self.assertEqual(self.s.stage(100 - self.chat.started_at).messages, 5)
        self.assertEqual(self.chat.expires_at, 280)

    def test_old_release_cannot_clear_new_lease(self):
        old = self.store.reply(self.chat, "auto", 1)
        self.chat.expires_at = 1000
        new = self.store.reply(self.chat, "auto", 302)
        self.store.release(old)
        self.assertEqual(self.chat.pending, new.token)
        self.assertFalse(self.store.commit(old, 303))

    def test_reset_invalidates_old_work(self):
        reply = self.store.reply(self.chat, "auto", 1)
        self.store.reset("group")
        self.assertFalse(self.store.commit(reply, 2))

    def test_new_root_invalidates_old_auto(self):
        old = self.store.reply(self.chat, "auto", 1)
        root = self.store.reply(self.chat, "force", 2)
        self.store.commit(root, 2)
        self.assertFalse(self.store.commit(old, 3))

    def test_hard_capacity_even_when_all_requests_pending(self):
        store = Store(replace(self.s, max_chats=1))
        for key in range(20):
            chat = store.get(str(key))
            chat.pending = key
        self.assertEqual(len(store.chats), 1)

    def test_buffer_is_bounded(self):
        for _ in range(100):
            self.chat.record("user", "长" * 10000)
        self.assertEqual(len(self.chat.history), self.s.history_size)
        self.assertTrue(all(len(text) <= 500 for _, text in self.chat.history))


class ListeningTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = Context()
        self.clock = [1000.0]
        self.plugin = self.make_plugin()

    def make_plugin(self, **overrides):
        plugin = ListeningPlugin(
            self.context,
            {
                "wake_words": ["小鲸鱼"],
                "pointer_words": ["你", "我", "他"],
                **overrides,
            },
        )
        plugin.clock = lambda: self.clock[0]
        return plugin

    async def asyncTearDown(self):
        await self.plugin.terminate()

    async def external_reply(self, event=None):
        event = event or Event("@机器人", explicit=True)
        self.plugin.observe(event)
        await self.plugin.guard_request(event, SimpleNamespace())
        await self.plugin.model_finished(event, response())
        await event.send(event.plain_result("回答"))
        return event

    async def own_reply(self, event, *, fail=False):
        requests = []
        async for request in self.plugin.listen(event):
            requests.append(request)
            self.assertIsInstance(request, ProviderRequest)
            await self.plugin.guard_request(event, request)
            self.assertFalse(event.is_stopped())
            await self.plugin.model_finished(event, response())
            event.fail_send = fail
            try:
                await event.send(event.plain_result("回答"))
            except OSError:
                if not fail:
                    raise
        return requests

    async def test_forced_name_emits_request_outside_window(self):
        event = Event("小鲸鱼帮忙")
        self.assertEqual(len(await self.own_reply(event)), 1)
        self.assertEqual(self.plugin.store.get(group_key(event)).rounds, 1)

    async def test_host_stripped_prefix_does_not_hide_original_wake_word(self):
        self.plugin = self.make_plugin(block_other_wakes=True)
        await self.external_reply()
        event = Event("小鲸鱼", explicit=True)
        event.message_str = ""
        requests = await self.own_reply(event)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].prompt, "小鲸鱼")

    async def test_force_switch_disables_outside_name(self):
        self.plugin = self.make_plugin(force_wake_enabled=False)
        self.assertEqual(await self.own_reply(Event("小鲸鱼")), [])

    async def test_force_ignores_preexisting_suppression_and_round_limit(self):
        event = Event("小鲸鱼")
        chat = self.plugin.store.get(group_key(event))
        chat.rounds = 3
        event.should_call_llm(True)
        self.assertEqual(len(await self.own_reply(event)), 1)
        self.assertEqual(chat.rounds, 1)

    async def test_force_is_not_blocked_by_pending_automatic_request(self):
        event = await self.external_reply()
        chat = self.plugin.store.get(group_key(event))
        self.plugin.store.reply(chat, "auto", self.clock[0])
        self.assertEqual(len(await self.own_reply(Event("小鲸鱼"))), 1)

    async def test_exact_three_round_chain_then_no_judging(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        self.plugin.judge.evaluate = AsyncMock(return_value=Verdict(1))
        await self.external_reply()
        self.assertEqual(len(await self.own_reply(Event("你说呢"))), 1)
        self.assertEqual(len(await self.own_reply(Event("我还有问题"))), 1)
        self.assertEqual(await self.own_reply(Event("你继续")), [])
        self.assertEqual(await self.own_reply(Event("后续讨论")), [])
        self.plugin.judge.evaluate.assert_not_awaited()

    async def test_limit_one_only_allows_explicit_name(self):
        self.plugin = self.make_plugin(max_rounds=1)
        await self.own_reply(Event("小鲸鱼"))
        self.assertEqual(await self.own_reply(Event("你继续")), [])
        self.assertEqual(len(await self.own_reply(Event("小鲸鱼"))), 1)

    async def test_any_successful_plugin_send_opens_window(self):
        event = Event("普通插件触发")
        self.plugin.observe(event)
        await event.send(event.plain_result("其他插件主动回复"))
        chat = self.plugin.store.get(group_key(event))
        self.assertTrue(chat.active(self.clock[0], 3))
        self.assertEqual(chat.rounds, 1)

    async def test_external_automatic_reply_inside_window_counts_continuation(self):
        first = await self.external_reply()
        await self.external_reply(Event("其他插件主动回复"))
        self.assertEqual(self.plugin.store.get(group_key(first)).rounds, 2)

    async def test_same_group_different_users_share_window(self):
        first = await self.external_reply(Event(explicit=True, user="u1"))
        self.assertEqual(len(await self.own_reply(Event("你继续", user="u2"))), 1)
        self.assertEqual(self.plugin.store.get(group_key(first)).rounds, 2)

    async def test_different_bots_and_groups_are_isolated(self):
        await self.external_reply()
        self.assertEqual(await self.own_reply(Event("你继续", bot="bot2")), [])
        self.assertEqual(await self.own_reply(Event("你继续", group="g2")), [])

    async def test_generated_but_unsent_response_does_not_open_window(self):
        event = Event(explicit=True)
        observation = self.plugin.observe(event)
        await self.plugin.guard_request(event, SimpleNamespace())
        await self.plugin.model_finished(event, response())
        self.assertEqual(observation.chat.rounds, 0)

    async def test_failed_send_does_not_open_window(self):
        event = Event("小鲸鱼")
        await self.own_reply(event, fail=True)
        chat = self.plugin.store.get(group_key(event))
        self.assertEqual(chat.rounds, 0)
        self.assertIsNone(chat.pending)

    async def test_split_send_counts_once(self):
        event = await self.external_reply()
        await event.send(event.plain_result("第二段"))
        self.assertEqual(self.plugin.store.get(group_key(event)).rounds, 1)

    async def test_streaming_counts_once_after_generation_and_delivery(self):
        event = Event(explicit=True)
        observation = self.plugin.observe(event)
        await self.plugin.guard_request(event, SimpleNamespace())

        async def chunks():
            yield event.plain_result("第一段")
            await self.plugin.model_finished(event, response("第一段第二段"))
            self.assertEqual(observation.chat.rounds, 0)
            yield event.plain_result("第二段")

        await event.send_streaming(chunks())
        self.assertEqual(observation.chat.rounds, 1)

    async def test_block_switch_guards_downstream_standard_requests(self):
        self.plugin = self.make_plugin(block_other_wakes=True)
        await self.external_reply()
        event = Event("普通讨论", explicit=True)
        self.assertEqual(await self.own_reply(event), [])
        event.should_call_llm(False)
        await self.plugin.enforce(event)
        self.assertTrue(event.call_llm)
        await self.plugin.guard_request(event, SimpleNamespace())
        self.assertTrue(event.is_stopped())

    async def test_block_switch_does_not_block_own_pointer_request(self):
        self.plugin = self.make_plugin(block_other_wakes=True)
        await self.external_reply()
        self.assertEqual(len(await self.own_reply(Event("你继续"))), 1)

    async def test_block_switch_off_preserves_explicit_external_wake(self):
        await self.external_reply()
        event = Event("你继续", explicit=True)
        self.assertEqual(await self.own_reply(event), [])
        await self.plugin.guard_request(event, SimpleNamespace())
        self.assertFalse(event.is_stopped())

    async def test_block_ends_when_cap_is_reached(self):
        self.plugin = self.make_plugin(block_other_wakes=True, max_rounds=1)
        await self.external_reply()
        event = Event("其他唤醒", explicit=True)
        await self.plugin.guard_request(event, SimpleNamespace())
        self.assertFalse(event.is_stopped())

    async def test_disabled_filter_rejects_before_waking(self):
        self.plugin = self.make_plugin(enabled=False)
        event = Event("小鲸鱼")
        self.assertFalse(EnabledGroups().filter(event, {}))
        self.assertIsNone(event.get_extra(EXTRA))

    async def test_model_positive_reply_and_negative_no_reply(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        self.plugin.judge.evaluate = AsyncMock(return_value=Verdict(0.9))
        await self.external_reply()
        self.assertEqual(len(await self.own_reply(Event("方案怎么样"))), 1)
        self.plugin.judge.evaluate.return_value = Verdict(0)
        self.assertEqual(await self.own_reply(Event("另一个方案")), [])

    async def test_staircase_count_and_time_both_required(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        self.plugin.judge.evaluate = AsyncMock(return_value=Verdict(0))
        await self.external_reply()
        self.clock[0] += 35
        for _ in range(2):
            await self.own_reply(Event("讨论内容"))
        self.plugin.judge.evaluate.assert_not_awaited()
        await self.own_reply(Event("第三句讨论"))
        self.assertEqual(self.plugin.judge.evaluate.await_count, 1)
        for _ in range(3):
            await self.own_reply(Event("继续讨论"))
        self.assertEqual(self.plugin.judge.evaluate.await_count, 1)
        self.clock[0] += 10
        await self.own_reply(Event("达到时间"))
        self.assertEqual(self.plugin.judge.evaluate.await_count, 2)

    async def test_expired_verdict_cannot_trigger_request(self):
        self.plugin = self.make_plugin(
            judge_provider_id="judge", listen_window_seconds=2
        )
        await self.external_reply()

        async def slow(payload):
            self.clock[0] += 3
            return Verdict(1)

        self.plugin.judge.evaluate = slow
        self.assertEqual(await self.own_reply(Event("讨论内容")), [])

    async def test_reset_during_judge_invalidates_old_result(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        await self.external_reply()
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(payload):
            started.set()
            await release.wait()
            return Verdict(1)

        self.plugin.judge.evaluate = slow
        event = Event("讨论内容")
        pending = asyncio.create_task(self.own_reply(event))
        await started.wait()
        async for _ in self.plugin.reset(Event("listen_reset")):
            pass
        release.set()
        self.assertEqual(await pending, [])
        self.assertNotIn(group_key(event), self.plugin.store.chats)

    async def test_reset_blocks_late_generation_and_send(self):
        event = Event("小鲸鱼")
        generator = self.plugin.listen(event)
        request = await anext(generator)
        await self.plugin.guard_request(event, request)
        self.plugin.store.reset(group_key(event))
        await self.plugin.model_finished(event, response())
        await event.send(event.plain_result("迟到回复"))
        self.assertNotIn(group_key(event), self.plugin.store.chats)
        await generator.aclose()

    async def test_pointer_invalidates_pending_judge_without_duplicate_request(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        await self.external_reply()
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(payload):
            started.set()
            await release.wait()
            return Verdict(1)

        self.plugin.judge.evaluate = slow
        pending = asyncio.create_task(self.own_reply(Event("讨论内容")))
        await started.wait()
        self.assertEqual(len(await self.own_reply(Event("你继续"))), 1)
        release.set()
        self.assertEqual(await pending, [])

    async def test_judge_not_called_while_automatic_request_is_pending(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        self.plugin.judge.evaluate = AsyncMock(return_value=Verdict(1))
        event = await self.external_reply()
        chat = self.plugin.store.get(group_key(event))
        self.plugin.store.reply(chat, "auto", self.clock[0])
        self.assertEqual(await self.own_reply(Event("讨论内容")), [])
        self.plugin.judge.evaluate.assert_not_awaited()

    async def test_terminate_cancels_owned_judge(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        await self.external_reply()
        started = asyncio.Event()

        async def slow(payload):
            started.set()
            await asyncio.Event().wait()

        self.plugin.judge.evaluate = slow
        pending = asyncio.create_task(self.own_reply(Event("讨论内容")))
        await started.wait()
        await self.plugin.terminate()
        self.assertEqual(await pending, [])
        self.assertEqual(self.plugin.judges, set())


class JudgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_plain_llm_uses_chat_provider(self):
        context = Context()
        judge = Judge(context, Settings(judge_provider_id="chat"))
        result = await judge.evaluate({"current": "hello"})
        self.assertEqual(result.probability, 0.9)
        context.decision.ask.assert_not_awaited()
        self.assertEqual(
            context.llm_generate.call_args.kwargs["chat_provider_id"], "chat"
        )

    async def test_jev_uses_real_decision_service_contract(self):
        context = Context()
        context.provider = Mock(spec=DecisionProvider)
        context.provider.ask = AsyncMock(
            return_value={"reply": DecisionBooleanAnswer(0.87)}
        )
        context.decision = DecisionService(
            SimpleNamespace(get_provider_by_id=AsyncMock(return_value=context.provider))
        )
        result = await Judge(context, Settings(judge_provider_id="jev")).evaluate({})
        self.assertEqual(result.probability, 0.87)
        context.llm_generate.assert_not_awaited()

    async def test_explicit_wrong_backend_fails_closed(self):
        result = await Judge(
            Context(), Settings(judge_provider_id="chat", judge_backend="jev")
        ).evaluate({})
        self.assertTrue(result.error)
        self.assertEqual(result.probability, 0)

    async def test_invalid_jev_probability_is_rejected(self):
        context = Context()
        context.provider = Mock(spec=DecisionProvider)
        context.decision.ask.return_value = {
            "reply": DecisionBooleanAnswer(float("nan"))
        }
        result = await Judge(context, Settings(judge_provider_id="jev")).evaluate({})
        self.assertTrue(result.error)

    async def test_invalid_llm_confidence_does_not_default_to_one(self):
        context = Context()
        context.llm_generate.return_value = response('{"reply": true}')
        result = await Judge(context, Settings(judge_provider_id="chat")).evaluate({})
        self.assertTrue(result.error)
        self.assertEqual(result.probability, 0)

    async def test_timeout_includes_semaphore_wait(self):
        context = Context()
        judge = Judge(context, Settings(judge_provider_id="chat", judge_timeout=0.02))
        for _ in range(4):
            await judge.semaphore.acquire()
        result = await judge.evaluate({})
        self.assertEqual(result.error, "timeout")
        context.llm_generate.assert_not_awaited()

    async def test_cancellation_is_not_swallowed(self):
        context = Context()
        context.llm_generate.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await Judge(context, Settings(judge_provider_id="chat")).evaluate({})

    async def test_llm_parser_tolerates_fence_but_requires_contract(self):
        self.assertEqual(parse('```json\n{"reply":true,"confidence":0.8}\n```'), 0.8)
        self.assertEqual(parse('{"reply":false,"confidence":1}'), 0)
        for content in (
            "随便聊天",
            '{"reply":"true","confidence":1}',
            '{"reply":true,"confidence":true}',
            '{"reply":true,"confidence":Infinity}',
        ):
            with self.assertRaises((ValueError, TypeError)):
                parse(content)


if __name__ == "__main__":
    unittest.main()
