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
from unittest.mock import AsyncMock, Mock, patch

package_root = Path(__file__).resolve().parents[1]
test_output = package_root / "_validation"
test_output.mkdir(exist_ok=True)
os.environ["ASTRBOT_ROOT"] = tempfile.mkdtemp(prefix="listening_test_", dir=test_output)
sys.path.insert(0, str(package_root.parent))
package_spec = importlib.util.spec_from_file_location(
    "astrbot_plugin_listening",
    package_root / "__init__.py",
    submodule_search_locations=[str(package_root)],
)
package = importlib.util.module_from_spec(package_spec)
sys.modules["astrbot_plugin_listening"] = package
package_spec.loader.exec_module(package)

from astrbot.api.event import AstrMessageEvent, ResultContentType  # noqa: E402
from astrbot.api.message_components import Image, Plain  # noqa: E402
from astrbot.api.message_components import Reply as Quote  # noqa: E402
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
from astrbot.core.pipeline.context_utils import call_handler  # noqa: E402
from astrbot.core.platform.astr_message_event import (  # noqa: E402
    streaming_response_event,
)
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (  # noqa: E402
    AiocqhttpMessageEvent,
)
from astrbot.core.provider.decision import DecisionService  # noqa: E402
from astrbot.core.star.star import StarMetadata  # noqa: E402
from astrbot_plugin_listening.config import (  # noqa: E402
    AccessRule,
    Settings,
    identifiers,
    normalize,
)
from astrbot_plugin_listening.judge import Judge, Verdict, parse  # noqa: E402
from astrbot_plugin_listening.main import (  # noqa: E402
    EXTRA,
    AllowedGroups,
    EnabledGroups,
    ListeningPlugin,
    group_key,
)
from astrbot_plugin_listening.state import Store  # noqa: E402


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
        self.get_all_stars = Mock(return_value=[])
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


async def deliver_model(plugin, event, text="回答"):
    result = event.plain_result(text).set_result_content_type(
        ResultContentType.LLM_RESULT
    )
    event.set_result(result)
    await plugin.tag_delivery(event)
    await event.send(result.derive(result.chain))
    event.clear_result()


class SettingsTests(unittest.TestCase):
    def test_invalid_keywords_never_become_text_triggers(self):
        settings = Settings.load({"wake_words": [True, None, 12, {}, " 彩叶 ", "彩叶"]})
        self.assertEqual(settings.wake_words, ("彩叶",))

    def test_access_modes_and_blacklist_priority(self):
        for mode, white, black, expected in (
            ("off", [], ["u1"], True),
            ("whitelist", ["u1"], [], True),
            ("whitelist", ["u2"], [], False),
            ("whitelist", [], [], False),
            ("whitelist", ["u1"], ["u1"], False),
            ("blacklist", [], ["u1"], False),
            ("blacklist", [], ["u2"], True),
            ("invalid", ["u1"], [], False),
        ):
            with self.subTest(mode=mode, white=white, black=black):
                rule = AccessRule.load(
                    {
                        "user_access_mode": mode,
                        "user_whitelist": white,
                        "user_blacklist": black,
                    },
                    "user",
                )
                self.assertEqual(rule.allows("u1", "bot1"), expected)

    def test_identifiers_preserve_case_and_leading_zeroes(self):
        self.assertEqual(
            identifiers([" 00123 ", 123, "UserA", "00123", True, {}, None]),
            frozenset({"00123", "123", "UserA"}),
        )
        self.assertEqual(
            identifiers("00123，UserA\n123"), identifiers(["00123", "UserA", 123])
        )
        self.assertEqual(identifiers(123), frozenset({"123"}))
        self.assertFalse(
            AccessRule("whitelist", identifiers(["UserA"])).allows("usera", "bot1")
        )

    def test_instance_qualified_ids_match_exactly(self):
        rule = AccessRule("whitelist", identifiers(["bot1:u1"]))
        self.assertTrue(rule.allows("u1", "bot1"))
        self.assertFalse(rule.allows("u1", "bot2"))
        self.assertFalse(rule.allows("u10", "bot1"))
        rule = replace(rule, blacklist=identifiers(["u1"]))
        self.assertFalse(rule.allows("u1", "bot1"))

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

    async def start_window(self):
        event = Event("小鲸鱼")
        await self.own_reply(event)
        return event

    async def external_reply(self, event=None):
        event = event or Event("@机器人", explicit=True)
        self.plugin.observe(event)
        await self.plugin.guard_request(event, SimpleNamespace())
        await self.plugin.model_finished(event, response())
        await deliver_model(self.plugin, event)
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
                await deliver_model(self.plugin, event)
            except OSError:
                if not fail:
                    raise
        return requests

    async def test_forced_name_emits_request_outside_window(self):
        event = Event("小鲸鱼帮忙")
        self.assertEqual(len(await self.own_reply(event)), 1)
        self.assertEqual(self.plugin.store.get(group_key(event)).rounds, 1)

    async def test_quoted_keyword_does_not_wake(self):
        event = Event("同意")
        event.message_obj.message.insert(
            0, Quote(id="1", sender_id="u2", text="小鲸鱼")
        )
        self.assertFalse(EnabledGroups().filter(event, {}))
        await self.start_window()
        self.assertEqual(await self.own_reply(event), [])

    async def test_silent_answer_leaves_window_untouched(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        self.plugin.judge.evaluate = AsyncMock(return_value=Verdict(1))
        for prompt in ("小鲸鱼被提到", "你到了吗", "还有两件事"):
            with self.subTest(prompt=prompt):
                event = Event(prompt)
                chat = self.plugin.store.get(group_key(event))
                before = (chat.chain, chat.rounds, chat.expires_at, chat.last_bot)
                gen = self.plugin.listen(event)
                try:
                    req = await anext(gen)
                    await self.plugin.guard_request(event, req)
                    await self.plugin.model_finished(event, response(" \nNONE "))
                    event.set_result(
                        event.plain_result("NONE").set_result_content_type(
                            ResultContentType.LLM_RESULT
                        )
                    )
                    await self.plugin.tag_delivery(event)
                    self.assertIsNone(event.get_result())
                    self.assertIn("NONE", req.system_prompt)
                    self.assertFalse(event.is_stopped())
                finally:
                    await gen.aclose()
                self.assertIsNone(chat.pending)
                self.assertEqual(
                    (chat.chain, chat.rounds, chat.expires_at, chat.last_bot), before
                )
            if not chat.active(self.clock[0], 3):
                await self.start_window()
            self.clock[0] += 4
        self.assertEqual(self.plugin.stats["silent"], 3)
        self.assertEqual(len(await self.own_reply(Event("你觉得呢"))), 1)

    async def test_marker_with_image_is_not_silent(self):
        event = Event("小鲸鱼")
        gen = self.plugin.listen(event)
        try:
            await self.plugin.guard_request(event, await anext(gen))
            result = event.plain_result("NONE").set_result_content_type(
                ResultContentType.LLM_RESULT
            )
            result.chain.append(Image.fromURL("https://example.org/test.png"))
            answer = response("NONE")
            answer.result_chain = result
            await self.plugin.model_finished(event, answer)
            event.set_result(result)
            await self.plugin.tag_delivery(event)
            self.assertIs(event.get_result(), result)
            await event.send(result.derive(result.chain))
            self.assertEqual(len(event.delivered[0].chain), 2)
            self.assertEqual(event.get_extra(EXTRA).chat.rounds, 1)
        finally:
            await gen.aclose()

    async def test_non_marker_text_is_preserved(self):
        for text in ("none", "NONE。", "结果为 NONE", "NONE\n还有内容", "NO"):
            self.plugin.store.clear()
            event = Event("小鲸鱼")
            gen = self.plugin.listen(event)
            try:
                await self.plugin.guard_request(event, await anext(gen))
                await self.plugin.model_finished(event, response(text))
                await deliver_model(self.plugin, event, text)
                self.assertEqual(event.delivered[0].get_plain_text(), text)
                self.assertEqual(event.get_extra(EXTRA).chat.rounds, 1)
            finally:
                await gen.aclose()

    async def test_streamed_marker_and_prefixes(self):
        for parts, expected in (
            ([" N", "O", "NE", "\n"], ""),
            (["NONE", " 是个标记"], "NONE 是个标记"),
            (["N", "O"], "NO"),
            (["N", " O", "NE"], "N ONE"),
            (["正常", "回答"], "正常回答"),
        ):
            with self.subTest(parts=parts):
                self.plugin.store.clear()
                event = Event("小鲸鱼")
                gen = self.plugin.listen(event)
                await self.plugin.guard_request(event, await anext(gen))
                event.set_result(
                    event.make_result().set_result_content_type(
                        ResultContentType.STREAMING_RESULT
                    )
                )

                async def chunks(event, parts, expected=expected):
                    if not expected:
                        reason = event.plain_result("这句话不是对我说的")
                        reason.type = "reasoning"
                        yield reason
                    for part in parts:
                        yield event.plain_result(part)
                        if part == "正常":
                            self.assertTrue(event.delivered)
                    await self.plugin.model_finished(event, response("".join(parts)))

                token = streaming_response_event.set(event)
                try:
                    await event.send_streaming(chunks(event, parts))
                finally:
                    streaming_response_event.reset(token)
                    await gen.aclose()
                self.assertEqual(
                    "".join(m.get_plain_text() for m in event.delivered), expected
                )
                self.assertEqual(
                    event.get_extra(EXTRA).chat.rounds, int(bool(expected))
                )

    async def test_native_and_external_none_are_not_suppressed(self):
        for explicit in (True, False):
            event = Event("普通消息", explicit=explicit)
            req = ProviderRequest(system_prompt="原提示")
            await self.plugin.guard_request(event, req)
            self.assertEqual(req.system_prompt, "原提示")
            await self.plugin.model_finished(event, response("NONE"))
            await deliver_model(self.plugin, event, "NONE")
            self.assertEqual(event.delivered[0].get_plain_text(), "NONE")
            self.assertTrue(event.get_extra(EXTRA).chat.active(self.clock[0], 3))

    async def test_silent_option_off_preserves_literal_none(self):
        self.plugin = self.make_plugin(allow_silent_reply=False)
        event = Event("小鲸鱼")
        gen = self.plugin.listen(event)
        try:
            req = await anext(gen)
            await self.plugin.guard_request(event, req)
            self.assertNotIn("NONE", req.system_prompt)
            await self.plugin.model_finished(event, response("NONE"))
            await deliver_model(self.plugin, event, "NONE")
            self.assertEqual(event.get_extra(EXTRA).chat.rounds, 1)
            self.assertEqual(event.delivered[0].get_plain_text(), "NONE")
        finally:
            await gen.aclose()

    async def test_native_prefix_takes_priority_over_plugin_keyword(self):
        self.plugin = self.make_plugin(block_other_wakes=True)
        await self.start_window()
        event = Event("小鲸鱼", explicit=True)
        event.message_str = ""
        self.assertEqual(await self.own_reply(event), [])
        await self.external_reply(event)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)
        self.assertTrue(event.get_extra(EXTRA).chat.active(self.clock[0], 3))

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
        event = await self.start_window()
        chat = self.plugin.store.get(group_key(event))
        self.plugin.store.reply(chat, "auto", self.clock[0])
        self.assertEqual(len(await self.own_reply(Event("小鲸鱼"))), 1)

    async def test_exact_three_round_chain_then_no_judging(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        self.plugin.judge.evaluate = AsyncMock(return_value=Verdict(1))
        await self.start_window()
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

    async def test_plain_plugin_send_never_opens_window(self):
        event = Event("普通插件触发")
        self.plugin.observe(event)
        await event.send(event.plain_result("其他插件主动回复"))
        chat = self.plugin.store.get(group_key(event))
        self.assertFalse(chat.active(self.clock[0], 3))
        self.assertEqual(chat.rounds, 0)

    async def test_native_wake_reopens_window_with_full_plugin_budget(self):
        self.plugin = self.make_plugin(block_other_wakes=True)
        await self.start_window()
        await self.own_reply(Event("你继续"))
        chat = self.plugin.store.chats["bot1:g1"]
        old_chain = chat.chain
        self.clock[0] += 20
        native = Event("还有吗", explicit=True)
        self.assertEqual(await self.own_reply(native), [])
        await self.plugin.enforce(native)
        self.assertFalse(native.call_llm)
        await self.external_reply(native)
        self.assertFalse(native.is_stopped())
        self.assertEqual(chat.rounds, 0)
        self.assertNotEqual(chat.chain, old_chain)
        self.assertEqual(chat.started_at, self.clock[0])
        self.assertEqual(chat.expires_at, self.clock[0] + 180)
        for expected in (1, 2, 3):
            self.assertEqual(len(await self.own_reply(Event("你继续"))), 1)
            self.assertEqual(chat.rounds, expected)
        self.assertEqual(await self.own_reply(Event("你还说吗")), [])
        await self.external_reply(Event("再次明确唤醒", explicit=True))
        self.assertEqual(chat.rounds, 0)
        self.assertTrue(chat.active(self.clock[0], 3))

    async def test_burst_at_last_round_only_submits_one_auto_request(self):
        await self.own_reply(Event("小鲸鱼"))
        await self.own_reply(Event("你继续"))
        events = [Event("你继续", user=str(i)) for i in range(20)]
        requests = await asyncio.gather(*(self.own_reply(event) for event in events))
        self.assertEqual(sum(map(len, requests)), 1)
        self.assertEqual(self.plugin.store.chats["bot1:g1"].expires_at, 0)

    async def test_limit_one_allows_one_followup_after_native_wake(self):
        self.plugin = self.make_plugin(max_rounds=1, block_other_wakes=True)
        event = await self.external_reply()
        chat = event.get_extra(EXTRA).chat
        self.assertEqual(chat.rounds, 0)
        self.assertTrue(chat.active(self.clock[0], 1))
        self.assertEqual(len(await self.own_reply(Event("你继续"))), 1)
        self.assertEqual(chat.rounds, 1)
        self.assertEqual(await self.own_reply(Event("你再说")), [])
        await self.external_reply(Event("重新叫醒", explicit=True))
        self.assertTrue(chat.active(self.clock[0], 1))
        self.assertEqual(chat.rounds, 0)

    async def test_failed_native_send_preserves_previous_window(self):
        first = await self.start_window()
        chat = first.get_extra(EXTRA).chat
        snapshot = (chat.chain, chat.rounds, chat.started_at, chat.expires_at)
        event = Event("明确唤醒", explicit=True)
        event.fail_send = True
        with self.assertRaises(OSError):
            await self.external_reply(event)
        self.assertEqual(
            (chat.chain, chat.rounds, chat.started_at, chat.expires_at), snapshot
        )

    async def test_native_restart_discards_pending_judgement(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        await self.start_window()
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(payload):
            started.set()
            await release.wait()
            return Verdict(1)

        self.plugin.judge.evaluate = slow
        event = Event("普通讨论")
        generator = self.plugin.listen(event)
        task = asyncio.create_task(anext(generator, None))
        try:
            await started.wait()
            await self.external_reply(Event("明确唤醒", explicit=True))
        finally:
            release.set()
        self.assertIsNone(await task)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)
        await generator.aclose()

    async def test_concurrent_initial_wakes_merge_and_late_roots_cannot_reset(self):
        events = [Event("小鲸鱼") for _ in range(4)]
        gens = [self.plugin.listen(event) for event in events]
        requests = await asyncio.gather(*(anext(gen) for gen in gens))
        for event, request, gen in reversed(
            list(zip(events, requests, gens, strict=True))
        ):
            await self.plugin.guard_request(event, request)
            await self.plugin.model_finished(event, response())
            await deliver_model(self.plugin, event)
            await gen.aclose()
        chat = self.plugin.store.chats["bot1:g1"]
        self.assertEqual((chat.rounds, chat.expires_at), (3, 0))

    async def test_function_result_cannot_stand_in_for_unsent_model_answer(self):
        event = Event(explicit=True)
        await self.plugin.guard_request(event, ProviderRequest())
        await self.plugin.model_finished(event, response())
        general = event.plain_result("签到成功")
        event.set_result(general)
        await self.plugin.tag_delivery(event)
        await event.send(general)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)
        await deliver_model(self.plugin, event)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)
        self.assertTrue(event.get_extra(EXTRA).chat.active(self.clock[0], 3))

    async def test_native_reopen_discards_old_automatic_output(self):
        await self.start_window()
        await self.own_reply(Event("你继续"))
        event = Event("你继续")
        generator = self.plugin.listen(event)
        request = await anext(generator)
        await self.plugin.guard_request(event, request)
        await self.external_reply(Event("明确唤醒", explicit=True))
        await self.plugin.model_finished(event, response())
        result = event.plain_result("迟到的接话").set_result_content_type(
            ResultContentType.LLM_RESULT
        )
        event.set_result(result)
        await self.plugin.tag_delivery(event)
        self.assertIsNone(event.get_result())
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)
        await generator.aclose()

    async def test_quota_taken_after_decoration_before_send(self):
        await self.start_window()
        await self.own_reply(Event("你继续"))
        event = Event("你继续")
        generator = self.plugin.listen(event)
        try:
            await self.plugin.guard_request(event, await anext(generator))
            await self.plugin.model_finished(event, response())
            result = event.plain_result("迟到的接话").set_result_content_type(
                ResultContentType.LLM_RESULT
            )
            event.set_result(result)
            await self.plugin.tag_delivery(event)
            segment = result.derive(result.chain)
            await self.own_reply(Event("小鲸鱼"))
            await event.send(segment)
            self.assertEqual(event.delivered, [])
            self.assertEqual(event.get_extra(EXTRA).chat.rounds, 3)
        finally:
            await generator.aclose()

    async def test_counted_segmented_answer_can_finish_after_next_name_wake(self):
        await self.start_window()
        await self.own_reply(Event("你继续"))
        event = Event("你再说")
        gen = self.plugin.listen(event)
        try:
            await self.plugin.guard_request(event, await anext(gen))
            await self.plugin.model_finished(event, response("上下两段"))
            result = event.plain_result("上下两段").set_result_content_type(
                ResultContentType.LLM_RESULT
            )
            event.set_result(result)
            await self.plugin.tag_delivery(event)
            await event.send(result.derive([Plain("上段")]))
            chat = event.get_extra(EXTRA).chat
            self.assertEqual(chat.rounds, 3)
            await self.own_reply(Event("小鲸鱼"))
            await event.send(result.derive([Plain("下段")]))
            self.assertEqual(
                [part.get_plain_text() for part in event.delivered], ["上段", "下段"]
            )
            self.assertEqual(chat.rounds, 1)
        finally:
            await gen.aclose()

    async def test_onebot_stream_flush_checks_quota_in_both_modes(self):
        async def chunks(event, final_round_taken):
            yield event.plain_result("一段没有句号的回答")
            if final_round_taken:
                await self.own_reply(Event("小鲸鱼"))
            await self.plugin.model_finished(event, response("一段没有句号的回答"))

        with patch(
            "astrbot.core.platform.astr_message_event.Metric.upload",
            new_callable=AsyncMock,
        ):
            for fallback in (False, True):
                for final_round_taken in (False, True):
                    with self.subTest(
                        fallback=fallback, final_round_taken=final_round_taken
                    ):
                        self.plugin.store.clear()
                        await self.start_window()
                        await self.own_reply(Event("你继续"))
                        source = Event("你继续")
                        event = AiocqhttpMessageEvent(
                            source.message_str,
                            source.message_obj,
                            source.platform_meta,
                            source.session_id,
                            bot=Mock(),
                        )
                        event.send_message = AsyncMock()
                        gen = self.plugin.listen(event)
                        token = streaming_response_event.set(event)
                        try:
                            await self.plugin.guard_request(event, await anext(gen))
                            event.set_result(
                                event.make_result().set_result_content_type(
                                    ResultContentType.STREAMING_RESULT
                                )
                            )

                            await event.send_streaming(
                                chunks(event, final_round_taken), use_fallback=fallback
                            )
                            self.assertEqual(
                                event.send_message.await_count,
                                int(not final_round_taken),
                            )
                            self.assertEqual(event.get_extra(EXTRA).chat.rounds, 3)
                        finally:
                            streaming_response_event.reset(token)
                            await gen.aclose()

    async def test_buffered_stream_loses_final_round_before_transport_send(self):
        await self.start_window()
        await self.own_reply(Event("你继续"))
        event = Event("你继续")

        async def buffered(chunks):
            buffered_chunks = [chunk async for chunk in chunks]
            await self.own_reply(Event("小鲸鱼"))
            for chunk in buffered_chunks:
                await event.send(chunk)

        event.send_streaming = buffered
        gen = self.plugin.listen(event)
        try:
            await self.plugin.guard_request(event, await anext(gen))
            event.set_result(
                event.make_result().set_result_content_type(
                    ResultContentType.STREAMING_RESULT
                )
            )

            async def chunks():
                yield event.plain_result("已经缓冲，还没发送")

            token = streaming_response_event.set(event)
            try:
                await event.send_streaming(chunks())
            finally:
                streaming_response_event.reset(token)
            self.assertEqual(event.delivered, [])
            self.assertEqual(event.get_extra(EXTRA).chat.rounds, 3)
        finally:
            await gen.aclose()

    async def test_partial_stream_transport_failure_does_not_open_window(self):
        event = Event(explicit=True)
        await self.plugin.guard_request(event, ProviderRequest())

        async def chunks():
            yield event.plain_result("第一段")
            await self.plugin.model_finished(event, response("第一段第二段"))
            event.fail_send = True
            yield event.plain_result("第二段")

        event.set_result(
            event.make_result().set_result_content_type(
                ResultContentType.STREAMING_RESULT
            )
        )
        token = streaming_response_event.set(event)
        try:
            with self.assertRaises(OSError):
                await event.send_streaming(chunks())
        finally:
            streaming_response_event.reset(token)
        self.assertEqual(len(event.delivered), 1)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)

    async def test_window_timeout_before_and_after_request_admission(self):
        self.plugin = self.make_plugin(listen_window_seconds=5)
        for already_admitted in (False, True):
            with self.subTest(already_admitted=already_admitted):
                self.plugin.store.clear()
                await self.start_window()
                event = Event("你继续")
                gen = self.plugin.listen(event)
                try:
                    request = await anext(gen)
                    if already_admitted:
                        await self.plugin.guard_request(event, request)
                    self.clock[0] += 6
                    if already_admitted:
                        await self.plugin.model_finished(event, response())
                        await deliver_model(self.plugin, event)
                        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 2)
                        self.assertEqual(
                            event.get_extra(EXTRA).chat.expires_at, self.clock[0] + 5
                        )
                    else:
                        await self.plugin.guard_request(event, request)
                        self.assertTrue(event.is_stopped())
                        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 1)
                finally:
                    await gen.aclose()

    async def test_error_model_and_successful_function_message_cannot_open(self):
        event = Event(explicit=True)
        await self.plugin.guard_request(event, ProviderRequest())
        await self.plugin.model_finished(event, response("模型出错", role="err"))
        await deliver_model(self.plugin, event)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)

    async def test_idle_filter_does_not_wake_or_allocate_for_chatter(self):
        event = Event("今天下雨")
        self.assertFalse(EnabledGroups().filter(event, {}))
        self.assertFalse(self.plugin.store.chats)

    async def test_recognized_command_does_not_trigger_judge_or_pointer(self):
        self.plugin = self.make_plugin(
            judge_provider_id="judge", block_other_wakes=True
        )
        self.plugin.judge.evaluate = AsyncMock(return_value=Verdict(1))
        await self.start_window()
        for text in ("我的签到", "功能指令"):
            event = Event(text, explicit=True)
            event.set_extra("handlers_parsed_params", {"utility.command": {}})
            self.assertEqual(await self.own_reply(event), [])
        self.plugin.judge.evaluate.assert_not_awaited()

    async def test_external_automatic_reply_preserves_plugin_count(self):
        first = await self.start_window()
        await self.external_reply(Event("其他插件主动回复"))
        self.assertEqual(self.plugin.store.get(group_key(first)).rounds, 1)

    async def test_late_other_plugin_answer_cannot_reset_exhausted_budget(self):
        first = await self.start_window()
        chat = first.get_extra(EXTRA).chat
        other = Event("其他插件主动回复")
        await self.plugin.guard_request(other, ProviderRequest())
        await self.own_reply(Event("你继续"))
        await self.own_reply(Event("你继续"))
        await self.plugin.model_finished(other, response())
        await deliver_model(self.plugin, other)
        self.assertTrue(other.delivered)
        self.assertEqual(chat.rounds, 3)
        self.assertEqual(chat.expires_at, 0)

    async def test_same_group_different_users_share_window(self):
        first = await self.external_reply(Event(explicit=True, user="u1"))
        self.assertEqual(len(await self.own_reply(Event("你继续", user="u2"))), 1)
        self.assertEqual(self.plugin.store.get(group_key(first)).rounds, 1)

    async def test_different_bots_and_groups_are_isolated(self):
        await self.start_window()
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
        event = await self.start_window()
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

        event.set_result(
            event.make_result().set_result_content_type(
                ResultContentType.STREAMING_RESULT
            )
        )
        token = streaming_response_event.set(event)
        try:
            await event.send_streaming(chunks())
        finally:
            streaming_response_event.reset(token)
        self.assertEqual(observation.chat.rounds, 0)
        self.assertTrue(observation.chat.active(self.clock[0], 3))

    async def test_block_switch_guards_downstream_standard_requests(self):
        self.plugin = self.make_plugin(block_other_wakes=True)
        await self.start_window()
        event = Event("普通讨论")
        self.assertEqual(await self.own_reply(event), [])
        event.should_call_llm(False)
        await self.plugin.enforce(event)
        self.assertTrue(event.call_llm)
        await self.plugin.guard_request(event, SimpleNamespace())
        self.assertTrue(event.is_stopped())

    async def test_block_switch_does_not_block_own_pointer_request(self):
        self.plugin = self.make_plugin(block_other_wakes=True)
        await self.start_window()
        self.assertEqual(len(await self.own_reply(Event("你继续"))), 1)

    async def test_block_switch_off_preserves_explicit_external_wake(self):
        await self.start_window()
        event = Event("你继续", explicit=True)
        self.assertEqual(await self.own_reply(event), [])
        await self.plugin.guard_request(event, SimpleNamespace())
        self.assertFalse(event.is_stopped())

    async def test_block_ends_when_cap_is_reached(self):
        self.plugin = self.make_plugin(block_other_wakes=True, max_rounds=1)
        await self.start_window()
        event = Event("其他唤醒", explicit=True)
        await self.plugin.guard_request(event, SimpleNamespace())
        self.assertFalse(event.is_stopped())

    async def test_disabled_filter_rejects_before_waking(self):
        self.plugin = self.make_plugin(enabled=False)
        event = Event("小鲸鱼")
        self.assertFalse(EnabledGroups().filter(event, {}))
        self.assertIsNone(event.get_extra(EXTRA))

    async def test_group_and_user_access_must_both_pass(self):
        self.plugin = self.make_plugin(
            group_access_mode="whitelist",
            group_whitelist=["g1"],
            user_access_mode="whitelist",
            user_whitelist=["u1"],
        )
        for group, user, allowed in (
            ("g1", "u1", True),
            ("g1", "u2", False),
            ("g2", "u1", False),
            ("g2", "u2", False),
        ):
            with self.subTest(group=group, user=user):
                event = Event("小鲸鱼", group=group, user=user)
                self.assertEqual(self.plugin.eligible(event), allowed)
                self.assertEqual(len(await self.own_reply(event)), int(allowed))
                if not allowed:
                    self.assertIsNone(event.get_extra(EXTRA))
        self.assertEqual(set(self.plugin.store.chats), {"bot1:g1"})

    async def test_access_denial_does_not_observe_judge_or_suppress_others(self):
        self.plugin = self.make_plugin(
            user_access_mode="blacklist",
            user_blacklist=["u2"],
            block_other_wakes=True,
            judge_provider_id="judge",
        )
        first = await self.start_window()
        chat = self.plugin.store.get(group_key(first))
        self.plugin.judge.evaluate = AsyncMock(return_value=Verdict(1))
        snapshot = (chat.rounds, chat.expires_at, list(chat.history))
        for text in ("小鲸鱼", "你继续", "讨论内容"):
            event = Event(text, user="u2", explicit=True)
            original_flag = event.call_llm
            self.assertFalse(EnabledGroups().filter(event, {}))
            self.assertEqual(await self.own_reply(event), [])
            await self.plugin.enforce(event)
            await self.plugin.guard_request(event, SimpleNamespace())
            await self.plugin.model_finished(event, response())
            await event.send(event.plain_result("其他插件仍可回复"))
            self.assertEqual(event.call_llm, original_flag)
            self.assertFalse(event.is_stopped())
            self.assertIsNone(event.get_extra(EXTRA))
        self.assertEqual(snapshot, (chat.rounds, chat.expires_at, list(chat.history)))
        self.plugin.judge.evaluate.assert_not_awaited()
        self.assertEqual(len(await self.own_reply(Event("你继续", user="u3"))), 1)

    async def test_blacklist_priority_blocks_force_for_both_scopes(self):
        for scope, target in (("group", "g1"), ("user", "u1")):
            with self.subTest(scope=scope):
                settings = Settings.load(
                    {
                        f"{scope}_access_mode": "whitelist",
                        f"{scope}_whitelist": [target],
                        f"{scope}_blacklist": [target],
                    }
                )
                self.plugin.settings = replace(
                    self.plugin.settings,
                    group_access=settings.group_access,
                    user_access=settings.user_access,
                )
                self.assertEqual(await self.own_reply(Event("小鲸鱼")), [])
        self.assertFalse(self.plugin.store.chats)

    async def test_empty_whitelist_denies_without_allocating_state(self):
        for scope in ("group", "user"):
            with self.subTest(scope=scope):
                self.plugin.settings = Settings.load(
                    {f"{scope}_access_mode": "whitelist"}
                )
                self.assertFalse(EnabledGroups().filter(Event(), {}))
        self.assertFalse(self.plugin.store.chats)

    async def test_denied_messages_not_in_next_judgement_context(self):
        self.plugin = self.make_plugin(
            user_access_mode="blacklist",
            user_blacklist=["u2"],
            judge_provider_id="judge",
        )
        await self.start_window()
        self.plugin.judge.evaluate = AsyncMock(return_value=Verdict(0))
        await self.own_reply(Event("不应进入判断历史", user="u2"))
        await self.own_reply(Event("正常讨论", user="u3"))
        payload = self.plugin.judge.evaluate.call_args.args[0]
        self.assertNotIn("不应进入判断历史", json.dumps(payload, ensure_ascii=False))

    async def test_admin_commands_respect_access_even_when_disabled(self):
        first = await self.start_window()
        chat = self.plugin.store.get(group_key(first))
        self.plugin.settings = replace(
            self.plugin.settings,
            enabled=False,
            user_access=AccessRule("blacklist", blacklist=identifiers(["u2"])),
        )
        denied = Event("listen_reset", user="u2")
        self.assertFalse(AllowedGroups().filter(denied, {}))
        self.assertEqual([r async for r in self.plugin.status(denied)], [])
        self.assertEqual([r async for r in self.plugin.reset(denied)], [])
        self.assertIs(self.plugin.store.chats[group_key(first)], chat)
        allowed = Event("listen")
        self.assertTrue(AllowedGroups().filter(allowed, {}))
        result = [r async for r in self.plugin.status(allowed)]
        text = "".join(part.text for part in result[0].chain)
        self.assertIn("群 ID：g1；用户 ID：u1", text)
        self.assertIn("机器人实例 ID：bot1", text)
        self.assertIn("用户范围：黑名单", text)

    async def test_access_change_during_judge_discards_result(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        first = await self.start_window()
        chat = self.plugin.store.get(group_key(first))

        async def restrict(payload):
            self.plugin.settings = replace(
                self.plugin.settings,
                user_access=AccessRule("blacklist", blacklist=identifiers(["u1"])),
            )
            return Verdict(1)

        self.plugin.judge.evaluate = restrict
        self.assertEqual(await self.own_reply(Event("讨论内容")), [])
        self.assertIsNone(chat.judging)
        self.assertEqual(chat.rounds, 1)

    async def test_access_change_blocks_old_request_and_late_send(self):
        event = Event("小鲸鱼")
        generator = self.plugin.listen(event)
        request = await anext(generator)
        chat = self.plugin.store.get(group_key(event))
        self.plugin.settings = replace(
            self.plugin.settings,
            group_access=AccessRule("blacklist", blacklist=identifiers(["g1"])),
        )
        await self.plugin.guard_request(event, request)
        self.assertTrue(event.is_stopped())
        await self.plugin.model_finished(event, response())
        await event.send(event.plain_result("已开始发送的旧回复"))
        self.assertEqual(chat.rounds, 0)
        self.assertEqual(chat.expires_at, 0)
        await generator.aclose()

    async def test_model_positive_reply_and_negative_no_reply(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        self.plugin.judge.evaluate = AsyncMock(return_value=Verdict(0.9))
        await self.start_window()
        self.assertEqual(len(await self.own_reply(Event("方案怎么样"))), 1)
        self.plugin.judge.evaluate.return_value = Verdict(0)
        self.assertEqual(await self.own_reply(Event("另一个方案")), [])

    async def test_staircase_count_and_time_both_required(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        self.plugin.judge.evaluate = AsyncMock(return_value=Verdict(0))
        await self.start_window()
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
        await self.start_window()

        async def slow(payload):
            self.clock[0] += 3
            return Verdict(1)

        self.plugin.judge.evaluate = slow
        self.assertEqual(await self.own_reply(Event("讨论内容")), [])

    async def test_reset_during_judge_invalidates_old_result(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        await self.start_window()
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
        await self.start_window()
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
        event = await self.start_window()
        chat = self.plugin.store.get(group_key(event))
        self.plugin.store.reply(chat, "auto", self.clock[0])
        self.assertEqual(await self.own_reply(Event("讨论内容")), [])
        self.plugin.judge.evaluate.assert_not_awaited()

    async def test_terminate_cancels_owned_judge(self):
        self.plugin = self.make_plugin(judge_provider_id="judge")
        await self.start_window()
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


class PluginTriggerTests(unittest.IsolatedAsyncioTestCase):
    make_plugin = ListeningTests.make_plugin
    start_window = ListeningTests.start_window
    external_reply = ListeningTests.external_reply
    own_reply = ListeningTests.own_reply
    asyncTearDown = ListeningTests.asyncTearDown

    def setUp(self):
        self.context = Context()
        self.clock = [1000.0]
        self.plugin = self.make_plugin(window_trigger_plugin_blacklist=["utility"])
        self.utility = StarMetadata(
            name="utility",
            author="tester",
            display_name="工具插件",
            root_dir_name="astrbot_plugin_utility",
            module_path="fixture.utility",
        )
        self.allowed = StarMetadata(
            name="chat",
            author="tester",
            module_path="fixture.chat",
        )
        self.context.get_all_stars = Mock(return_value=[self.utility, self.allowed])

    async def dispatch(self, callbacks, event=None):
        event = event or Event("功能指令", explicit=True)
        self.plugin.observe(event)
        EnabledGroups().filter(event, {})
        originals = [
            SimpleNamespace(handler=callback, handler_module_path=metadata.module_path)
            for metadata, callback in callbacks
        ]
        event.set_extra("activated_handlers", originals)
        for local in event.get_extra("activated_handlers"):
            async for output in call_handler(event, local.handler):
                if isinstance(output, ProviderRequest):
                    await self.plugin.guard_request(event, output)
                    self.assertFalse(event.is_stopped())
                    await self.plugin.model_finished(event, response())
                    await deliver_model(self.plugin, event, "模型回答")
                if event.get_result() is not None:
                    await event.send(event.get_result())
                    event.clear_result()
        for original, (_, callback) in zip(originals, callbacks, strict=True):
            self.assertIs(original.handler, callback)
        return event

    async def test_blacklisted_direct_send_delivers_without_opening(self):
        async def direct(event):
            await event.send(event.plain_result("功能结果"))

        event = await self.dispatch([(self.utility, direct)])
        self.assertEqual(len(event.delivered), 1)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)

    async def test_plugin_requests_respect_switch_and_preserve_native_wake(self):
        for block in (False, True):
            for explicit in (False, True):
                with self.subTest(block=block, explicit=explicit):
                    self.plugin.settings = replace(
                        self.plugin.settings, block_other_wakes=block
                    )
                    self.plugin.store.clear()
                    await self.start_window()

                    async def proactive(event):
                        event.should_call_llm(True)
                        yield ProviderRequest(prompt="插件主动回复")

                    event = await self.dispatch(
                        [(self.allowed, proactive)],
                        Event("普通讨论", explicit=explicit),
                    )
                    self.assertFalse(event.is_stopped())
                    self.assertEqual(len(event.delivered), int(not block))
                    chat = event.get_extra(EXTRA).chat
                    if explicit:
                        await self.plugin.enforce(event)
                        if block:
                            self.assertFalse(event.call_llm)
                        await self.external_reply(event)
                        self.assertEqual(chat.rounds, 0)
                    else:
                        self.assertEqual(chat.rounds, 1)

    async def test_plugin_can_reply_after_own_followup_when_switch_off(self):
        for block in (False, True):
            with self.subTest(block=block):
                self.plugin.settings = replace(
                    self.plugin.settings, block_other_wakes=block
                )
                self.plugin.store.clear()
                await self.start_window()
                event = Event("你继续")
                EnabledGroups().filter(event, {})
                await self.own_reply(event)

                async def proactive(event):
                    yield event.request_llm(prompt="插件主动回复")

                await self.dispatch([(self.allowed, proactive)], event)
                self.assertEqual(len(event.delivered), 1 if block else 2)
                self.assertEqual(event.get_extra(EXTRA).chat.rounds, 2)

    async def test_blacklisted_yielded_result_does_not_open(self):
        async def yielded(event):
            yield event.plain_result("功能结果")

        event = await self.dispatch([(self.utility, yielded)])
        self.assertEqual(len(event.delivered), 1)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)

    async def test_blacklisted_coroutine_return_does_not_open(self):
        async def returned(event):
            return event.plain_result("功能结果")

        event = await self.dispatch([(self.utility, returned)])
        self.assertEqual(len(event.delivered), 1)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)

    async def test_blacklisted_stream_does_not_open(self):
        async def streaming(event):
            async def chunks():
                yield event.plain_result("第一段")
                yield event.plain_result("第二段")

            await event.send_streaming(chunks())

        event = await self.dispatch([(self.utility, streaming)])
        self.assertEqual(len(event.delivered), 2)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)

    async def test_blacklisted_llm_factory_request_does_not_open(self):
        async def model(event):
            yield event.request_llm(prompt="功能请求")

        event = await self.dispatch([(self.utility, model)])
        self.assertEqual(len(event.delivered), 1)
        self.assertIsNone(event.get_extra(EXTRA).reply)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)

    async def test_blacklisted_manual_llm_request_does_not_open(self):
        async def model(event):
            yield ProviderRequest(prompt="功能请求")

        event = await self.dispatch([(self.utility, model)])
        self.assertEqual(len(event.delivered), 1)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)

    async def test_blacklisted_reply_does_not_renew_or_consume_round(self):
        first = await self.start_window()
        chat = first.get_extra(EXTRA).chat
        before = (chat.rounds, chat.expires_at, chat.chain, chat.last_bot)
        self.clock[0] += 30

        async def yielded(event):
            yield event.plain_result("功能结果")

        await self.dispatch([(self.utility, yielded)], Event())
        self.assertEqual(
            before, (chat.rounds, chat.expires_at, chat.chain, chat.last_bot)
        )

    async def test_mixed_plugins_attribute_only_their_own_replies(self):
        for blocked_first in (True, False):
            with self.subTest(blocked_first=blocked_first):
                self.plugin.store.reset("bot1:g1")

                async def blocked(event):
                    yield event.plain_result("功能结果")

                async def allowed(event):
                    yield event.request_llm(prompt="正常对话")

                callbacks = [(self.utility, blocked), (self.allowed, allowed)]
                if not blocked_first:
                    callbacks.reverse()
                event = await self.dispatch(callbacks)
                self.assertEqual(len(event.delivered), 2)
                chat = event.get_extra(EXTRA).chat
                self.assertEqual(chat.rounds, 0)
                self.assertEqual(chat.last_bot, "回答")

    async def test_silent_blacklisted_listener_does_not_block_default_model(self):
        async def silent(event):
            return None

        event = await self.dispatch([(self.utility, silent)])
        await self.plugin.guard_request(event, ProviderRequest(prompt="正常请求"))
        await self.plugin.model_finished(event, response())
        await deliver_model(self.plugin, event, "正常回答")
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)
        self.assertTrue(event.get_extra(EXTRA).chat.active(self.clock[0], 3))

    async def test_all_documented_plugin_names_are_exact_matches(self):
        async def yielded(event):
            yield ProviderRequest(prompt="功能请求")

        for alias in (
            "UTILITY",
            "工具插件",
            "astrbot_plugin_utility",
            "tester/utility",
        ):
            with self.subTest(alias=alias):
                self.plugin.settings = replace(
                    self.plugin.settings,
                    trigger_plugin_blacklist=Settings.load(
                        {"window_trigger_plugin_blacklist": [alias]}
                    ).trigger_plugin_blacklist,
                )
                event = await self.dispatch([(self.utility, yielded)])
                self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)
        self.plugin.settings = replace(
            self.plugin.settings, trigger_plugin_blacklist=frozenset({"util"})
        )
        event = await self.dispatch([(self.utility, yielded)])
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)

    async def test_background_send_retains_its_plugin_origin(self):
        release = asyncio.Event()
        tasks = []

        async def background(event):
            async def later():
                await release.wait()
                await event.send(event.plain_result("延迟功能结果"))

            tasks.append(asyncio.create_task(later()))

        event = await self.dispatch([(self.utility, background)])
        release.set()
        await asyncio.gather(*tasks)
        self.assertEqual(len(event.delivered), 1)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)
        other = await self.external_reply(Event(group="g2", explicit=True))
        self.assertEqual(other.get_extra(EXTRA).chat.rounds, 0)
        self.assertTrue(other.get_extra(EXTRA).chat.active(self.clock[0], 3))

    async def test_cancellation_cleans_attribution_without_changing_registry(self):
        started = asyncio.Event()

        async def waiting(event):
            started.set()
            await asyncio.Event().wait()

        event = Event()
        task = asyncio.create_task(self.dispatch([(self.utility, waiting)], event))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(event.get_extra(EXTRA).reply)
        other = await self.start_window()
        self.assertEqual(other.get_extra(EXTRA).chat.rounds, 1)

    async def test_plugin_error_reply_does_not_open_window(self):
        async def failing(event):
            raise ValueError("功能失败")

        event = Event(explicit=True)
        with self.assertRaises(ValueError):
            await self.dispatch([(self.utility, failing)], event)
        await event.send(event.plain_result("功能插件错误提示"))
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)

    async def test_no_blacklist_or_block_leaves_handlers_unwrapped(self):
        self.plugin.settings = replace(
            self.plugin.settings, trigger_plugin_blacklist=frozenset()
        )

        async def yielded(event):
            yield event.plain_result("功能结果")

        event = await self.dispatch([(self.utility, yielded)])
        self.assertIs(event.get_extra("activated_handlers")[0].handler, yielded)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)

    async def test_hook_direct_send_uses_actual_plugin_module(self):
        namespace = {"__name__": "fixture.utility.hooks"}
        exec(
            "async def hook(event):\n"
            "    await event.send(event.plain_result('hook output'))\n",
            namespace,
        )
        event = Event()
        self.plugin.observe(event)
        await namespace["hook"](event)
        self.assertEqual(len(event.delivered), 1)
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)

    async def test_plain_hook_reply_is_not_a_model_answer(self):
        namespace = {"__name__": "fixture.chat.hooks"}
        exec(
            "async def hook(event):\n"
            "    await event.send(event.plain_result('allowed hook'))\n",
            namespace,
        )

        async def blocked(event):
            await namespace["hook"](event)

        event = await self.dispatch([(self.utility, blocked)])
        self.assertEqual(event.get_extra(EXTRA).chat.rounds, 0)


class JudgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_auto_uses_chat_without_decision_service(self):
        context = Context()
        del context.decision
        with patch("astrbot_plugin_listening.judge.DECISION_PROVIDER", ()):
            result = await Judge(context, Settings(judge_provider_id="chat")).evaluate(
                {}
            )
            self.assertEqual(result.probability, 0.9)
            context.llm_generate.assert_awaited_once()

    async def test_legacy_explicit_jev_never_calls_a_different_backend(self):
        context = Context()
        with patch("astrbot_plugin_listening.judge.DECISION_PROVIDER", ()):
            result = await Judge(
                context, Settings(judge_provider_id="chat", judge_backend="jev")
            ).evaluate({})
        self.assertTrue(result.error)
        context.llm_generate.assert_not_awaited()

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

    async def test_llm_parser_rejects_examples_and_conflicting_verdicts(self):
        for output in (
            '{"example":{"reply":true,"confidence":1}}',
            '{"reply":true,"confidence":1}\n{"reply":false,"confidence":1}',
            '示例 {"reply":true,"confidence":1} 结论：无需回复',
        ):
            with self.subTest(output=output), self.assertRaises(ValueError):
                parse(output)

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
