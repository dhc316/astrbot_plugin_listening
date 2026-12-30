"""Verify real AstrBot loading, pipeline, history and Jev HTTP contracts offline."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import shutil
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "_validation"
OUTPUT.mkdir(exist_ok=True)
RUNTIME = Path(tempfile.mkdtemp(prefix="host_", dir=OUTPUT))
os.environ["ASTRBOT_ROOT"] = str(RUNTIME)
os.chdir(RUNTIME)  # Older bundled plugins also write to relative data/ paths.
sys.path.insert(0, str(RUNTIME))
PLUGIN = RUNTIME / "data/plugins/astrbot_plugin_listening"
PLUGIN.mkdir(parents=True)
for name in (
    "__init__.py",
    "main.py",
    "config.py",
    "state.py",
    "judge.py",
    "triggers.py",
    "silence.py",
    "metadata.yaml",
    "_conf_schema.json",
    "requirements.txt",
    "logo.png",
):
    shutil.copy2(ROOT / name, PLUGIN / name)
for fixture in (ROOT / "tests/fixtures").iterdir():
    if fixture.is_dir() and fixture.name.startswith("validation_"):
        shutil.copytree(fixture, RUNTIME / "data/plugins" / fixture.name)
config_dir = RUNTIME / "data/config"
config_dir.mkdir()
(config_dir / "astrbot_plugin_listening_config.json").write_text(
    json.dumps({"wake_words": ["小鲸鱼"], "judge_provider_id": "validation-jev"}),
    encoding="utf-8",
)

import httpx  # noqa: E402
from astrbot.api import provider as sdk  # noqa: E402
from astrbot.api.event import AstrMessageEvent  # noqa: E402
from astrbot.api.message_components import At, Plain, Reply  # noqa: E402
from astrbot.api.platform import (  # noqa: E402
    AstrBotMessage,
    MessageMember,
    MessageType,
    PlatformMetadata,
)
from astrbot.api.provider import LLMResponse, Provider  # noqa: E402
from astrbot.core import LogBroker, astrbot_config, db_helper  # noqa: E402
from astrbot.core.agent.message import TextPart  # noqa: E402
from astrbot.core.config.default import VERSION  # noqa: E402
from astrbot.core.core_lifecycle import AstrBotCoreLifecycle  # noqa: E402
from astrbot.core.provider.entities import ProviderMeta, ProviderType  # noqa: E402
from astrbot.core.star.star_handler import (  # noqa: E402
    EventType,
    star_handlers_registry,
)


class Event(AstrMessageEvent):
    def __init__(self, text, user="u1", mention=False, session="group1"):
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE
        message.self_id = "bot1"
        message.session_id = session
        message.message_id = "validation"
        message.group_id = "group1"
        message.sender = MessageMember(user, user)
        message.message = ([At(qq="bot1")] if mention else []) + [Plain(text)]
        message.message_str = text
        message.raw_message = {}
        super().__init__(
            text, message, PlatformMetadata("test", "test", "bot1"), session
        )
        self.delivered = []

    async def send(self, message):
        self.delivered.append(message)
        self._has_send_oper = True

    async def send_streaming(self, generator, use_fallback=False):
        async for message in generator:
            await self.send(message)


class ChatProvider(Provider):
    def __init__(self, provider_id="validation-chat", judging=False):
        super().__init__(
            {"id": provider_id, "type": "openai_chat_completion", "key": ["test"]}, {}
        )
        self.set_model("validation-model")
        self.calls = []
        self.streams = 0
        self.judging = judging
        self.answer = "这是验证回复。"

    def meta(self):
        return ProviderMeta(
            id=self.provider_config["id"],
            model=self.get_model(),
            type="validation",
            provider_type=ProviderType.CHAT_COMPLETION,
        )

    def get_current_key(self):
        return "test"

    def set_key(self, key):
        pass

    async def get_models(self):
        return [self.get_model()]

    async def text_chat(self, prompt=None, **kwargs):
        self.calls.append({"prompt": prompt, **kwargs})
        text = '{"reply":true,"confidence":0.91}' if self.judging else self.answer
        return LLMResponse(role="assistant", completion_text=text)

    async def text_chat_stream(self, prompt=None, **kwargs):
        self.streams += 1
        words = ("NO", "NE") if self.answer == "NONE" else ("这是", "流式回复")
        for word in words:
            yield LLMResponse(role="assistant", completion_text=word, is_chunk=True)
        yield LLMResponse(role="assistant", completion_text="".join(words))


async def main():
    print(f"AstrBot {VERSION}", flush=True)
    astrbot_config["dashboard"]["enable"] = False
    astrbot_config["platform"] = []
    astrbot_config["provider"] = []
    astrbot_config["provider_sources"] = []
    # Earlier hosts interpret zero as "block every message", not "disabled".
    astrbot_config["platform_settings"]["rate_limit"]["count"] = 1000
    astrbot_config["provider_settings"]["enable"] = True
    astrbot_config["provider_settings"]["streaming_response"] = False
    astrbot_config.save_config()
    core = AstrBotCoreLifecycle(LogBroker(), db_helper)
    await core.initialize()
    try:
        metadata = next(
            item
            for item in core.star_context.get_all_stars()
            if item.name == "astrbot_plugin_listening"
        )
        plugin = metadata.star_cls
        assert plugin.settings.wake_words == ("小鲸鱼",)
        pm = core.provider_manager
        chat = ChatProvider()
        pm.inst_map["validation-chat"] = chat
        pm.provider_insts.append(chat)
        pm.curr_provider_inst = chat
        wire = []

        def transport(request):
            body = json.loads(request.content)
            wire.append(body)
            assert request.url.path == "/systemone"
            assert body["model"] == "jev-latest"
            assert body["questions"]["reply"]["type"] == "noul"
            return httpx.Response(200, json={"answers": {"reply": {"noul": 0.95}}})

        has_jev = hasattr(sdk, "DecisionProvider")
        if has_jev:
            from astrbot.core.provider.sources.system_one_decision_source import (
                SystemOneDecisionProvider,
            )

            jev = SystemOneDecisionProvider(
                {
                    "id": "validation-jev",
                    "type": "system_one_decision",
                    "api_base": "https://validation.invalid",
                    "key": "test",
                },
                {},
                transport=httpx.MockTransport(transport),
            )
            pm.inst_map["validation-jev"] = jev
            pm.decision_provider_insts.append(jev)
        else:
            # Exercise auto selection with a real Provider on pre-Decision hosts.
            fallback = ChatProvider("validation-jev", judging=True)
            pm.inst_map["validation-jev"] = fallback
        scheduler = next(iter(core.pipeline_scheduler_mapping.values()))
        module = importlib.import_module(type(plugin).__module__)

        async def process(text, user="u1", mention=False):
            event = Event(text, user, mention)
            await scheduler.execute(event)
            return event

        first = await process("小鲸鱼")
        assert len(chat.calls) == 1 and first.delivered
        assert any(
            "这是验证回复。" in str(getattr(part, "text", ""))
            for message in first.delivered
            for part in message.chain
        ), "The real pipeline must deliver the model answer, not an error message"
        await process("你继续", "u2")
        await process("我还有问题", "u3")
        state = plugin.store.get(module.group_key(first))
        assert state.rounds == 3 and state.expires_at == 0
        await process("你还要继续吗")
        await process("普通讨论")
        assert len(chat.calls) == 3 and not wire

        await process("小鲸鱼再来")
        assert state.rounds == 1 and len(chat.calls) == 4
        await process("方案怎么安排")
        assert len(wire if has_jev else fallback.calls) == 1
        assert len(chat.calls) == 5 and state.rounds == 2

        judge_chat = ChatProvider("validation-judge-chat", judging=True)
        pm.inst_map["validation-judge-chat"] = judge_chat
        plugin.judge.settings = replace(
            plugin.judge.settings,
            judge_backend="llm",
            judge_provider_id="validation-judge-chat",
        )
        await process("下一步怎么安排")
        assert len(judge_chat.calls) == 1 and len(chat.calls) == 6
        assert state.rounds == 3

        await process("小鲸鱼")
        plugin.settings = replace(
            plugin.settings, block_other_wakes=True, judge_enabled=False
        )
        before = len(chat.calls)
        await process("普通讨论", mention=True)
        assert len(chat.calls) == before + 1 and state.rounds == 0
        await process("/原版前缀唤醒")
        assert len(chat.calls) == before + 2 and state.rounds == 0
        await process("你继续")
        assert len(chat.calls) == before + 3 and state.rounds == 1

        for blocking in (False, True):
            plugin.settings = replace(plugin.settings, block_other_wakes=blocking)
            await process("普通讨论", mention=True)
            assert state.rounds == 0
            before = len(chat.calls)
            other = await process("普通proactive")
            assert len(chat.calls) == before + int(not blocking)
            assert bool(other.delivered) is (not blocking)
            assert state.rounds == 0
            before = len(chat.calls)
            own = await process("你继续proactive")
            assert own.delivered and state.rounds == 1
            assert len(chat.calls) == before + (1 if blocking else 2)
            before = len(chat.calls)
            native = await process("普通proactive", mention=True)
            assert native.delivered and len(chat.calls) == before + 1
            assert state.rounds == 0 and state.expires_at > 0
        # Leave an active window for access-rule tests.
        await process("你继续")

        config_module = importlib.import_module(
            type(plugin).__module__.rsplit(".", 1)[0] + ".config"
        )
        rule = config_module.AccessRule
        ids = config_module.identifiers
        plugin.settings = replace(
            plugin.settings,
            group_access=rule("whitelist", ids(["group1"])),
            user_access=rule("whitelist", ids(["u1", "u2"]), ids(["u2"])),
        )
        before = len(chat.calls)
        denied = await process("小鲸鱼", "u2")
        assert len(chat.calls) == before and not denied.delivered
        assert denied.get_extra(module.EXTRA) is None
        denied = await process("你继续", "u3")
        assert len(chat.calls) == before and not denied.delivered
        await process("小鲸鱼", "u1")
        assert len(chat.calls) == before + 1
        plugin.settings = replace(
            plugin.settings,
            group_access=rule("whitelist", ids(["group1"]), ids(["group1"])),
        )
        denied = await process("小鲸鱼", "u1")
        assert len(chat.calls) == before + 1 and not denied.delivered
        # Access denial only affects this plugin, including its wake-block switch.
        external = await process("普通讨论", "u1", mention=True)
        assert len(chat.calls) == before + 2 and external.delivered
        assert state.rounds == 2
        plugin.settings = replace(plugin.settings, group_access=rule("whitelist"))
        denied = await process("小鲸鱼", "u1")
        assert len(chat.calls) == before + 2 and not denied.delivered

        plugin.settings = replace(
            plugin.settings,
            group_access=rule(),
            user_access=rule(),
            block_other_wakes=False,
            judge_enabled=False,
            trigger_plugin_blacklist=frozenset({"validation_utility"}),
        )
        plugin.store.reset(module.group_key(first))
        state = plugin.store.get(module.group_key(first))
        registered = [
            (handler, handler.handler)
            for handler in star_handlers_registry.get_handlers_by_event_type(
                EventType.AdapterMessageEvent
            )
        ]
        before = len(chat.calls)
        for command in (
            "utility_yield",
            "utility_return",
            "utility_direct",
            "utility_stream",
            "utility_model",
            "utility_manual_model",
            "utility_high",
        ):
            event = await process("/" + command)
            assert event.delivered, f"Blacklisting must not disable {command}"
            assert state.rounds == 0 and state.expires_at == 0, command
        assert len(chat.calls) == before + 2
        await process("/utility_allowed")
        assert state.rounds == 0
        await process("小鲸鱼")
        assert state.rounds == 1
        snapshot = (state.rounds, state.chain, state.expires_at, state.last_bot)
        await process("/utility_direct")
        assert snapshot == (state.rounds, state.chain, state.expires_at, state.last_bot)

        plugin.store.reset(module.group_key(first))
        mixed = await process("/utility_mixed")
        state = plugin.store.get(module.group_key(first))
        assert len(mixed.delivered) == 2
        assert state.rounds == 0 and not state.last_bot
        plugin.store.reset(module.group_key(first))
        before = len(chat.calls)
        normal = await process("listener_only", mention=True)
        state = plugin.store.get(module.group_key(first))
        assert normal.delivered and len(chat.calls) == before + 1
        assert state.rounds == 0
        await process("小鲸鱼")
        assert state.rounds == 1 and len(chat.calls) == before + 2
        await process("你继续")
        assert state.rounds == 2
        assert all(handler.handler is original for handler, original in registered)

        chain = state.chain
        await process("小鲸鱼再说一句")
        assert state.rounds == 3 and state.chain == chain and state.expires_at == 0
        before = len(chat.calls)
        await asyncio.gather(*(process("你继续", str(i)) for i in range(12)))
        assert len(chat.calls) == before
        await process("小鲸鱼")
        assert state.rounds == 1 and state.chain != chain
        await process("你继续")
        before = len(chat.calls)
        await asyncio.gather(*(process("你说呢", str(i)) for i in range(12)))
        assert len(chat.calls) == before + 1 and state.rounds == 3
        assert state.expires_at == 0

        stream_event = Event("小鲸鱼")
        stream_event.set_extra("enable_streaming", True)
        await scheduler.execute(stream_event)
        assert chat.streams == 1 and stream_event.delivered
        assert state.rounds == 1 and state.last_bot == "这是流式回复"

        # Independent member sessions exercise both final-slot and native-reset races.
        original_stream = chat.text_chat_stream
        for native_winner in (False, True):
            plugin.store.reset(module.group_key(first))
            state = plugin.store.get(module.group_key(first))
            await process("小鲸鱼")
            await process("你继续")
            assert state.rounds == 2
            started, release = asyncio.Event(), asyncio.Event()

            async def slow_stream(*args, signal=started, gate=release, **kwargs):
                signal.set()
                await gate.wait()
                async for chunk in original_stream(*args, **kwargs):
                    yield chunk

            chat.text_chat_stream = slow_stream
            late = Event("你继续", user="u2", session="group1:u2")
            late.set_extra("enable_streaming", True)
            async with asyncio.timeout(12):
                task = asyncio.create_task(scheduler.execute(late))
                try:
                    await started.wait()
                    winner = Event(
                        "原版强唤醒" if native_winner else "小鲸鱼",
                        user="u3",
                        mention=native_winner,
                        session="group1:u3",
                    )
                    await scheduler.execute(winner)
                    assert winner.delivered
                    assert state.rounds == (0 if native_winner else 3)
                finally:
                    release.set()
                    await task
                    chat.text_chat_stream = original_stream
            assert late.delivered == [], "stale automatic stream was sent"
            assert state.rounds == (0 if native_winner else 3)
            assert bool(state.expires_at) is native_winner

        cid = await core.conversation_manager.get_curr_conversation_id(
            first.unified_msg_origin
        )
        conversation = await core.conversation_manager.get_conversation(
            first.unified_msg_origin, cid
        )
        history = json.loads(conversation.history)
        assert len(history) >= 2
        assert "群聊参考：" not in str(history)
        assert "只输出大写 NONE" not in str(history)
        chat.answer = "NONE"
        before = len(chat.calls)
        snapshot = (state.chain, state.rounds, state.expires_at, state.last_bot)
        silent = await process("小鲸鱼只是个昵称")
        assert not silent.delivered, "marker leaked to the group"
        assert len(chat.calls) == before + 1
        contexts = chat.calls[-1]["contexts"]
        assert "只输出大写 NONE" in str(contexts[0])
        temp_parts = hasattr(TextPart, "mark_as_temp")
        assert ("群聊参考：" in str(contexts)) == temp_parts
        assert ("本条消息中出现的你的昵称" in str(contexts)) == temp_parts
        silent_stream = Event("你们俩先走")
        silent_stream.set_extra("enable_streaming", True)
        await scheduler.execute(silent_stream)
        assert not silent_stream.delivered and chat.streams == 4
        assert plugin.stats["silent"] == 2
        assert snapshot == (state.chain, state.rounds, state.expires_at, state.last_bot)
        assert state.pending is None
        saved = await core.conversation_manager.get_conversation(
            first.unified_msg_origin, cid
        )
        persisted = json.loads(saved.history)
        assert persisted[: len(history)] == history
        extra = persisted[len(history) :]
        if extra:
            # 4.30's conversation journal can record input + empty assistant.
            assert VERSION.startswith("4.30.")
            assert [item["role"] for item in extra] == ["user", "assistant"] * 2
            assert all(not item["content"] for item in extra[1::2])
            assert "NONE" not in str(extra) and "群聊参考：" not in str(extra)
        literal = await process("输出原文", mention=True)
        assert literal.delivered and "NONE" in literal.delivered[0].get_plain_text()
        assert plugin.stats["silent"] == 2
        assert "只输出大写 NONE" not in str(chat.calls[-1]["contexts"])
        chat.answer = "NONE 是一个标记"
        visible = await process("你解释一下")
        assert visible.delivered and state.rounds == 1
        assert "NONE 是一个标记" in visible.delivered[0].get_plain_text()
        for sender in ("u2", "bot1"):
            quoted = Event("同意")
            quoted.message_obj.message.insert(
                0, Reply(id="quoted", sender_id=sender, text="小鲸鱼，你呢")
            )
            before = len(chat.calls)
            await scheduler.execute(quoted)
            native = sender == "bot1"
            assert len(chat.calls) == before + int(native)
            assert bool(quoted.delivered) == native
            assert state.rounds == (0 if native else 1)
        old_chain = state.chain
        chat.answer = "NONE"
        native_stream = Event("原版流式原样输出", mention=True)
        native_stream.set_extra("enable_streaming", True)
        await scheduler.execute(native_stream)
        assert "".join(m.get_plain_text() for m in native_stream.delivered) == "NONE"
        assert state.chain != old_chain and state.rounds == 0
        assert plugin.stats["silent"] == 2
        result = {
            "native_stream_reopens_at_zero": True,
            "quoted_keywords_ignored_native_quote_preserved": True,
            "silent_marker_no_send_or_history": True,
            "empty_journal_turns": len(extra) // 2,
            "silent_stream_split_marker": True,
            "native_literal_none_preserved": True,
            "host_version": VERSION,
            "loaded_plugin": metadata.name,
            "version": metadata.version,
            "real_pipeline": True,
            "three_round_limit": True,
            "last_round_concurrent_senders": 12,
            "simulated_stream_requests": chat.streams,
            "successful_streamed_model_replies": sum(
                bool(event.delivered) for event in (stream_event, native_stream)
            ),
            "stale_automatic_streams_suppressed": 2,
            "name_wake_after_limit": True,
            "cross_user_group_window": True,
            "jev_http_contract": True if has_jev else None,
            "temporary_group_context": temp_parts,
            "ordinary_llm_adapter": True,
            "native_wakes_reopen_at_zero": True,
            "native_prefix_preserved": True,
            "other_plugin_switch_both_states": True,
            "native_restart_discards_old_stream": True,
            "high_priority_proactive_deduplicated": True,
            "own_wake_while_blocked": True,
            "group_and_user_whitelist": True,
            "blacklist_priority": True,
            "empty_whitelist_denies": True,
            "denied_events_not_observed": True,
            "external_wake_preserved_for_denied_events": True,
            "plugin_trigger_blacklist": True,
            "blacklisted_plugin_delivery_preserved": True,
            "blacklisted_plugin_no_renewal": True,
            "blacklisted_plugin_llm_and_streaming": True,
            "mixed_plugin_reply_attribution": True,
            "silent_listener_does_not_block_default_chat": True,
            "high_priority_plugin_excluded": True,
            "registered_handlers_unchanged": True,
            "conversation_history_persisted": len(history),
            "simulated_chat_requests": len(chat.calls),
            "live_model_calls": 0,
            "runtime": str(RUNTIME),
        }
        (OUTPUT / f"host_result-{VERSION}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print("VERIFICATION_RESULT=" + json.dumps(result, ensure_ascii=False))
    finally:
        await core.stop()


if __name__ == "__main__":
    asyncio.run(main())
