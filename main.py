"""Listening: unconditional name wake plus bounded, staircase-paced follow-ups."""

from __future__ import annotations

import asyncio
import time
from contextvars import ContextVar
from dataclasses import dataclass

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, ResultContentType, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star
from astrbot.core.platform import astr_message_event

from .config import Settings, normalize
from .judge import DECISION_PROVIDER, Judge
from .silence import MARKER, add_silence_rule, is_marker, visible_chunks
from .state import MESSAGE_CHARS, Chat, Reply, Store
from .triggers import EXCLUDED_REQUEST, PLUGIN_REQUEST, watch_requests

EXTRA = "_listening"
NATIVE_WAKE = "_listening_native_wake"
FIRST = 1_000_000
LAST = -1_000_000
_active = None
_stream_event = getattr(astr_message_event, "streaming_response_event", None)
_transport_stream: ContextVar[tuple | None] = ContextVar(
    "listening_stream", default=None
)


def group_key(event) -> str:
    """Share one window across group members, separated by bot instance."""
    return f"{event.get_platform_id()}:{event.get_group_id()}"


def original_text(event):
    """Only the sender's own text can match a keyword, never a quoted message."""
    parts = getattr(event.message_obj, "message", ())
    if not parts:
        return (event.message_str or "").strip()
    return "".join(part.text for part in parts if isinstance(part, Plain)).strip()


def has_content(message) -> bool:
    """Ignore empty chains and pure mention/quote envelopes."""
    return any(
        bool(str(getattr(part, "text", "")).strip())
        or type(part).__name__ not in {"Plain", "At", "AtAll", "Reply"}
        for part in getattr(message, "chain", ())
    )


@dataclass(slots=True)
class Observation:
    chat: Chat
    watching: bool = False
    explicit: bool = False
    initial_chain: int = 0
    initially_active: bool = False
    reply: Reply | None = None
    own_request: object | None = None
    recent: tuple = ()
    last_bot: str = ""
    nickname: str = ""
    handled: bool = False
    block: bool = False
    ignore: bool = False


class EnabledGroups(filter.CustomFilter):
    """Reject disabled listeners before the framework marks an event awake."""

    def filter(self, event: AstrMessageEvent, cfg) -> bool:
        plugin = _active
        if plugin is None or not plugin.eligible(event):
            return False
        if event.get_extra(NATIVE_WAKE) is None:
            event.set_extra(NATIVE_WAKE, bool(event.is_at_or_wake_command))
        if (
            plugin.settings.block_other_wakes
            or plugin.settings.trigger_plugin_blacklist
        ):
            watch_requests(
                event,
                plugin.context,
                plugin.settings.trigger_plugin_blacklist,
                lambda: plugin.blocks_plugins(event),
            )
        chat = plugin.store.chats.get(group_key(event))
        if chat is not None and chat.active(plugin.clock(), plugin.settings.max_rounds):
            plugin.observe(event)
            return True
        # Other plugins and the host can wake independently. Their LLM request
        # hook will establish an observation if a real conversation begins.
        if not plugin.settings.force_wake_enabled or not plugin.settings.wake_words:
            return False
        if plugin.settings.nickname(normalize(original_text(event))):
            plugin.observe(event)
            return True
        return False


class AllowedGroups(filter.CustomFilter):
    """Apply access rules to admin commands even when listening is disabled."""

    def filter(self, event: AstrMessageEvent, cfg) -> bool:
        return _active is not None and _active.access_allowed(event)


def group_filter(rule, **options):
    """Register our standalone filters even on hosts with broken filter unions."""
    try:
        return filter.custom_filter(rule, **options)
    except TypeError as exc:
        # 4.13.2 evaluates CustomFilterAnd | CustomFilterOr as a constructor.
        if "CustomFilterAnd.__init__" not in str(exc):
            raise
        from astrbot.core.star.register.star_handler import get_handler_or_create
        from astrbot.core.star.star_handler import EventType

        def register(handler):
            metadata = get_handler_or_create(
                handler, EventType.AdapterMessageEvent, **options
            )
            metadata.event_filters.append(rule())
            return handler

        return register


class ListeningPlugin(Star):
    def __init__(self, context: Context, config):
        super().__init__(context)
        global _active
        self.settings = Settings.load(config)
        self.store = Store(self.settings)
        self.judge = Judge(context, self.settings)
        if (
            self.settings.judge_enabled
            and self.settings.judge_backend == "jev"
            and not DECISION_PROVIDER
        ):
            logger.warning(
                "当前 AstrBot 没有 Jev 接口，请在聆听中选择 llm 并填写聊天模型 ID。"
            )
        self.clock = time.monotonic
        self.closed = False
        self.judges: set[asyncio.Task] = set()
        self.stats = {
            "forced": 0,
            "automatic": 0,
            "judged": 0,
            "judge_errors": 0,
            "silent": 0,
        }
        _active = self

    def eligible(self, event) -> bool:
        """Only incoming group events participate in listening."""
        return self.settings.enabled and self.access_allowed(event)

    def access_allowed(self, event) -> bool:
        """Require both group and sender admission before observing any data."""
        return (
            not self.closed
            and not event.is_private_chat()
            and bool(event.get_group_id())
            and str(event.get_sender_id()) != str(event.get_self_id())
            and self.settings.group_access.allows(
                event.get_group_id(), event.get_platform_id()
            )
            and self.settings.user_access.allows(
                event.get_sender_id(), event.get_platform_id()
            )
        )

    def observe(self, event) -> Observation:
        """Capture the chain at arrival so a late answer cannot start it over."""
        existing = event.get_extra(EXTRA)
        if isinstance(existing, Observation):
            return existing
        chat = self.store.get(group_key(event))
        observation = Observation(
            chat,
            explicit=bool(event.get_extra(NATIVE_WAKE, event.is_at_or_wake_command)),
            initial_chain=chat.chain,
            initially_active=chat.active(self.clock(), self.settings.max_rounds),
        )
        event.set_extra(EXTRA, observation)
        return observation

    def can_deliver(self, event, observation, reply):
        """Only automatic follow-ups can lose their slot while awaiting output."""
        if reply is None:
            return True
        if reply.silent:
            return False
        if reply.kind != "auto":
            return True
        return (
            reply is observation.reply
            and self.eligible(event)
            and self.store.current(reply.chat)
            and (reply.committed or self.store.valid(reply, self.clock()))
        )

    def watch_delivery(self, event, observation):
        if observation.watching:
            return
        observation.watching = True
        send = event.send

        async def observed_send(message, *args, **kwargs):
            reply = getattr(message, "_listening_delivery", None)
            if reply is None:
                # Older hosts rewrap the original components in a new MessageChain.
                result = event.get_result()
                parts = getattr(result, "_listening_parts", ())
                if parts and any(id(part) in parts for part in message.chain):
                    reply = result._listening_delivery
            # Some adapters buffer stream chunks, then call event.send themselves.
            owner = reply
            transport = _transport_stream.get()
            if (
                owner is None
                and transport
                and transport[0] is event
                and (_stream_event is None or _stream_event.get() is event)
            ):
                owner = transport[1]
            if not self.can_deliver(event, observation, owner):
                return None
            result = await send(message, *args, **kwargs)
            if (
                reply is not None
                and reply is observation.reply
                and has_content(message)
            ):
                self.delivered(event, reply)
            return result

        event.send = observed_send
        streaming = event.send_streaming

        async def observed_streaming(generator, *args, **kwargs):
            reply = observation.reply
            result = event.get_result()
            if getattr(
                result, "result_content_type", None
            ) != ResultContentType.STREAMING_RESULT or (
                _stream_event.get() is not event
                if _stream_event is not None
                else generator is not result.async_stream
            ):
                return await streaming(generator, *args, **kwargs)
            seen = complete = False
            chunks = generator
            if reply is not None and reply.allow_silence:
                # Don't open a platform stream (some adapters send placeholders)
                # until we know that the reply is not a silence marker.
                visible = visible_chunks(generator, reply)
                first = await anext(visible, None)
                if first is None:
                    return None

                async def with_first():
                    yield first
                    async for chunk in visible:
                        yield chunk

                chunks = with_first()

            async def tracked():
                nonlocal seen, complete, reply
                async for chunk in chunks:
                    if reply is None:
                        # A lazy runner can enter the request hook on first read.
                        reply = observation.reply
                    if not self.can_deliver(event, observation, reply):
                        # Drain the host generator so model finalizers still run.
                        continue
                    if getattr(chunk, "type", None) not in {
                        "reasoning",
                        "break",
                        "tool_call",
                        "tool_call_result",
                        "agent_stats",
                        "tool_direct_result",
                    } and has_content(chunk):
                        seen = True
                    yield chunk
                complete = True

            token = _transport_stream.set((event, reply))
            try:
                sent = await streaming(tracked(), *args, **kwargs)
            finally:
                _transport_stream.reset(token)
            if seen and complete and reply is not None and reply is observation.reply:
                self.delivered(event, reply)
            return sent

        event.send_streaming = observed_streaming

    @filter.on_waiting_llm_request(priority=FIRST)
    async def prepare_delivery(self, event: AstrMessageEvent):
        """Lazy runners can start streaming before the request hook fires."""
        if self.eligible(event):
            self.watch_delivery(event, self.observe(event))

    @filter.on_decorating_result(priority=LAST)
    async def tag_delivery(self, event: AstrMessageEvent):
        """The host derives one outgoing chain per segment, even for TTS."""
        observation = event.get_extra(EXTRA)
        result = event.get_result()
        if not isinstance(observation, Observation) or result is None:
            return
        reply = observation.reply
        if reply is None or getattr(result, "_listening_delivery", None) is reply:
            return
        if (
            reply.allow_silence
            and (
                result.is_llm_result()
                or result.result_content_type == ResultContentType.STREAMING_FINISH
            )
            and (reply.silent or is_marker(result))
        ):
            reply.silent = True
            event.clear_result()
            return
        # External runners in 4.29.4 signal final success on the result itself.
        if event.get_extra("_third_party_runner_error") is False and (
            result.is_llm_result()
            or result.result_content_type == ResultContentType.STREAMING_FINISH
        ):
            reply.model_ok = has_content(result)
            reply.text = result.get_plain_text()[:MESSAGE_CHARS]
            if reply.sent and reply.model_ok and self.eligible(event):
                self.store.commit(reply, self.clock())
        if not result.is_llm_result():
            return
        if not self.can_deliver(event, observation, reply):
            # A different answer took the final round while this model was running.
            event.clear_result()
            return
        result._listening_delivery = reply
        derive = getattr(result, "derive", None)
        if derive is None:
            result._listening_parts = {id(part) for part in result.chain}
            return

        def derive_segment(*args, **kwargs):
            segment = derive(*args, **kwargs)
            segment._listening_delivery = reply
            return segment

        result.derive = derive_segment

    def delivered(self, event, reply):
        if self.eligible(event):
            reply.sent = True
            if reply.model_ok:
                self.store.commit(reply, self.clock())

    def blocks_plugins(self, event) -> bool:
        if not self.eligible(event) or not self.settings.block_other_wakes:
            return False
        observation = event.get_extra(EXTRA)
        chat = self.store.chats.get(group_key(event))
        return bool(
            (isinstance(observation, Observation) and observation.block)
            or (
                chat is not None and chat.active(self.clock(), self.settings.max_rounds)
            )
        )

    def external_reply(self, observation: Observation, native=False) -> Reply | None:
        reply = self.store.reply(
            observation.chat, "native" if native else "external", self.clock()
        )
        if reply is not None:
            reply.chain = observation.initial_chain
            reply.reason = "AstrBot 原版强唤醒" if native else "其他插件模型回复"
            if not native and observation.chat.capped(self.clock()):
                return None
        return reply

    @group_filter(EnabledGroups, priority=FIRST)
    async def listen(self, event: AstrMessageEvent):
        """Select one own request, or leave other wake sources to the host."""
        if not self.eligible(event):
            return
        observation = self.observe(event)
        chat = observation.chat
        text = (event.message_str or "").strip()
        original = original_text(event)
        normalized = normalize(original)
        text = text or original
        if event.get_extra("handlers_parsed_params", {}) and normalize(text) in {
            "listen",
            "listen_reset",
            "聆听",
            "聆听重置",
        }:
            observation.ignore = True
            return
        # Snapshot before recording this message and before awaiting the judge.
        if (
            self.settings.allow_silent_reply
            and not observation.explicit
            and observation.initially_active
        ):
            observation.recent = tuple(chat.history)[-4:]
            observation.last_bot = chat.last_bot
        if text:
            chat.record(str(event.get_sender_name()), text)
        now = self.clock()
        observation.block = self.settings.block_other_wakes and chat.active(
            now, self.settings.max_rounds
        )
        if observation.explicit:
            return
        observation.nickname = self.settings.nickname(normalized)
        forced = bool(self.settings.force_wake_enabled and observation.nickname)
        if forced:
            reply = self.store.reply(
                chat, "continuation" if observation.initially_active else "force", now
            )
            if reply is not None:
                reply.chain = observation.initial_chain
        else:
            if observation.block:
                event.should_call_llm(True)
            if not chat.available(now, self.settings.max_rounds):
                return
            if event.get_extra("handlers_parsed_params", {}):
                return
            if event.is_at_or_wake_command and not observation.block:
                return
            if observation.nickname or self.settings.pointed(normalized):
                reply = self.store.reply(chat, "auto", now)
            else:
                reply = await self.consider(event, observation, text, now)
        if reply is None:
            return

        if forced:
            reply.reason = "唤醒词"
        elif not reply.reason:
            reply.reason = "指向词"
        observation.reply = reply
        observation.handled = True
        event.is_at_or_wake_command = True
        event.should_call_llm(False)
        self.stats["forced" if forced else "automatic"] += 1
        try:
            manager = self.context.conversation_manager
            umo = event.unified_msg_origin
            cid = await manager.get_curr_conversation_id(umo)
            if not cid:
                cid = await manager.new_conversation(umo)
            conversation = await manager.get_conversation(umo, cid)
            if (
                conversation is None
                or not self.eligible(event)
                or not self.store.current(chat)
                or (
                    reply.kind == "auto"
                    and not self.store.can_submit(reply, self.clock())
                )
            ):
                return
            # The host reloads this conversation after taking its session lock.
            observation.own_request = event.request_llm(
                prompt=text, conversation=conversation
            )
            reply.allow_silence = self.settings.allow_silent_reply
            yield observation.own_request
        finally:
            observation.own_request = None
            if reply.silent:
                self.stats["silent"] += 1
            self.store.release(reply)
            event.should_call_llm(True)

    async def consider(self, event, observation, text: str, now: float) -> Reply | None:
        """Check budget before judging and revalidate every asynchronous result."""
        s = self.settings
        chat = observation.chat
        if not text or not s.judge_enabled or not s.judge_provider_id:
            return None
        if s.judge_backend == "jev" and not DECISION_PROVIDER:
            return None
        chat.since_judge += 1
        if chat.judging is not None or not chat.due(
            now, s.stage(now - chat.started_at)
        ):
            return None
        token, chain = next(self.store.tokens), chat.chain
        chat.judging = token
        chat.last_judge, chat.since_judge = now, 0
        history = list(chat.history)[:-1]
        while sum(len(content) for _, content in history) > 6000:
            history.pop(0)
        payload = {
            "history": [
                {"sender": sender, "text": content} for sender, content in history
            ],
            "last_bot_reply": chat.last_bot,
            "current": text[:MESSAGE_CHARS],
            "round": chat.rounds,
            "chain_age_seconds": int(now - chat.started_at),
        }
        task = asyncio.create_task(self.judge.evaluate(payload))
        self.judges.add(task)
        self.stats["judged"] += 1
        try:
            verdict = await task
        except asyncio.CancelledError:
            if self.store.current(chat) and chat.judging == token:
                chat.judging = None
            if self.closed:
                return None
            raise
        finally:
            self.judges.discard(task)
        if (
            self.closed
            or not self.store.current(chat)
            or chat.chain != chain
            or chat.judging != token
        ):
            return None
        chat.judging = None
        if not self.eligible(event):
            return None
        if verdict.error:
            self.stats["judge_errors"] += 1
            logger.debug("Listening judge failed: %s", verdict.error)
            return None
        if verdict.probability <= 0 or verdict.probability < s.judge_threshold:
            return None
        reply = self.store.reply(chat, "auto", self.clock())
        if reply is not None:
            reply.reason = "小模型同意接话"
        return reply

    @group_filter(EnabledGroups, priority=LAST)
    async def enforce(self, event: AstrMessageEvent) -> None:
        """Reassert the default-pipeline policy after normal plugin handlers."""
        if not self.eligible(event):
            return
        observation = event.get_extra(EXTRA)
        if (
            isinstance(observation, Observation)
            and observation.explicit
            and self.blocks_plugins(event)
        ):
            event.should_call_llm(False)
            return
        if isinstance(observation, Observation) and (
            observation.handled or (observation.block and not observation.explicit)
        ):
            event.should_call_llm(True)

    @filter.on_llm_request(priority=FIRST)
    async def guard_request(self, event: AstrMessageEvent, request) -> None:
        """Guard standard plugin requests as well as the default LLM route."""
        if not self.eligible(event):
            observation = event.get_extra(EXTRA)
            if isinstance(observation, Observation) and observation.handled:
                event.should_call_llm(True)
                event.stop_event()
            return
        observation = self.observe(event)
        if not self.store.current(observation.chat):
            event.stop_event()
            return
        reply = observation.reply
        if (
            observation.own_request is not None
            and reply is not None
            and (
                request is observation.own_request
                or event.get_extra("provider_request") is observation.own_request
            )
        ):
            observation.own_request = None
            if reply.kind in {"force", "continuation"} or self.store.can_submit(
                reply, self.clock()
            ):
                if reply.allow_silence:
                    # Apply to the actual request, even if the runner rebuilt it.
                    add_silence_rule(
                        request,
                        event,
                        observation.recent,
                        observation.last_bot,
                        observation.nickname,
                    )
                self.watch_delivery(event, observation)
                return
            event.stop_event()
            return
        source = event.get_extra(PLUGIN_REQUEST)
        plugin_request = source is not None and (
            source is request or source is event.get_extra("provider_request")
        )
        if self.blocks_plugins(event) and (plugin_request or not observation.explicit):
            event.should_call_llm(True)
            event.stop_event()
            return
        excluded = event.get_extra(EXCLUDED_REQUEST)
        if observation.ignore or (
            excluded is not None
            and (excluded is request or excluded is event.get_extra("provider_request"))
        ):
            observation.reply = None
            return
        observation.reply = self.external_reply(
            observation, native=observation.explicit
        )
        if observation.reply is not None:
            self.watch_delivery(event, observation)

    @filter.on_llm_response(priority=LAST)
    async def model_finished(self, event: AstrMessageEvent, response) -> None:
        """Stage a model result; generating text alone does not open a window."""
        if not self.eligible(event):
            return
        observation = event.get_extra(EXTRA)
        if not isinstance(observation, Observation) or observation.reply is None:
            return
        reply = observation.reply
        text = str(getattr(response, "completion_text", "") or "").strip()
        chain = getattr(response, "result_chain", None)
        if (
            reply.allow_silence
            and getattr(response, "role", "") == "assistant"
            and not getattr(response, "is_chunk", False)
            and (is_marker(chain) if chain and chain.chain else text == MARKER)
        ):
            reply.silent = True
            # The 4.29.4 runner skips saving empty final answers to history.
            response.result_chain = None
            response.completion_text = ""
            event.set_extra("_llm_reasoning_content", "")
            return
        reply.model_ok = (
            response is not None
            and getattr(response, "role", "") == "assistant"
            and bool(text or has_content(getattr(response, "result_chain", None)))
        )
        reply.text = text[:MESSAGE_CHARS]
        if reply.sent and reply.model_ok:
            self.store.commit(reply, self.clock())

    @filter.permission_type(filter.PermissionType.ADMIN)
    @group_filter(AllowedGroups)
    @filter.command("listen", alias={"聆听"})
    async def status(self, event: AstrMessageEvent):
        """Show current listening rounds, expiry, stage, and model counters."""
        if not self.access_allowed(event):
            return
        observation = event.get_extra(EXTRA)
        if isinstance(observation, Observation):
            observation.ignore = True
        chat = self.store.get(group_key(event))
        now = self.clock()
        stage = self.settings.stage(max(0, now - chat.started_at))
        state = "开启" if chat.active(now, self.settings.max_rounds) else "关闭"
        modes = {"off": "不限制", "whitelist": "白名单", "blacklist": "黑名单"}
        blocked = "、".join(sorted(self.settings.trigger_plugin_blacklist)) or "无"
        yield event.plain_result(
            f"聆听·自动连续对话｜{'启用' if self.settings.enabled else '关闭'}\n"
            f"群 ID：{event.get_group_id()}；用户 ID：{event.get_sender_id()}\n"
            f"机器人实例 ID：{event.get_platform_id()}\n"
            f"群聊范围：{modes[self.settings.group_access.mode]}；"
            f"用户范围：{modes[self.settings.user_access.mode]}\n"
            f"禁止开窗的插件：{blocked}\n"
            f"本插件回复次数：{chat.rounds}/{self.settings.max_rounds}\n"
            f"最近一次窗口更新：{chat.last_reason or '暂无'}\n"
            f"监听：{state}，"
            f"剩余 {max(0, int(chat.expires_at - now))} 秒\n"
            f"当前检测：累计 {stage.messages} 条且间隔 {stage.seconds:g} 秒\n"
            f"强制唤醒：{self.settings.force_wake_enabled}；"
            f"窗口内屏蔽其他插件唤醒：{self.settings.block_other_wakes}\n"
            f"判断后端：{self.settings.judge_backend}；"
            f"模型：{self.settings.judge_provider_id or '未设置'}\n"
            f"误唤醒静默：{'开启' if self.settings.allow_silent_reply else '关闭'}\n"
            f"本次加载以来（所有群）：昵称触发 {self.stats['forced']}，"
            f"自动触发 {self.stats['automatic']}，静默 {self.stats['silent']}，"
            f"小模型判断 {self.stats['judged']}（失败 {self.stats['judge_errors']}）"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @group_filter(AllowedGroups)
    @filter.command("listen_reset", alias={"聆听重置"})
    async def reset(self, event: AstrMessageEvent):
        """Invalidate old requests and close the current group window."""
        if not self.access_allowed(event):
            return
        observation = event.get_extra(EXTRA)
        if isinstance(observation, Observation):
            observation.ignore = True
        self.store.reset(group_key(event))
        yield event.plain_result("已关闭本群监听窗口，旧判断和旧回复不能再续期开窗。")

    async def terminate(self) -> None:
        """Cancel owned judge tasks and detach the active admission filter."""
        global _active
        self.closed = True
        if _active is self:
            _active = None
        pending = tuple(self.judges)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self.judges.clear()
        self.store.clear()
