"""Listening: unconditional name wake plus bounded, staircase-paced follow-ups."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

from .config import Settings, normalize
from .judge import Judge
from .state import MESSAGE_CHARS, Chat, Reply, Store
from .triggers import TriggerTracker

EXTRA = "_listening"
FIRST = 1_000_000
LAST = -1_000_000
_active = None


def group_key(event) -> str:
    """Share one window across group members, separated by bot instance."""
    return f"{event.get_platform_id()}:{event.get_group_id()}"


def chain_text(message) -> str:
    """Extract a bounded textual outline without retaining media payloads."""
    return "".join(
        str(getattr(part, "text", ""))[:MESSAGE_CHARS]
        for part in getattr(message, "chain", ())
    )[:MESSAGE_CHARS]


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
    triggers: TriggerTracker
    explicit: bool = False
    initial_chain: int = 0
    initially_active: bool = False
    reply: Reply | None = None
    permit: bool = False
    handled: bool = False
    block: bool = False
    ignore: bool = False
    stream_depth: int = 0


class EnabledGroups(filter.CustomFilter):
    """Reject disabled listeners before the framework marks an event awake."""

    def filter(self, event: AstrMessageEvent, cfg) -> bool:
        plugin = _active
        if plugin is None or not plugin.eligible(event):
            return False
        plugin.observe(event)
        return True


class AllowedGroups(filter.CustomFilter):
    """Apply access rules to admin commands even when listening is disabled."""

    def filter(self, event: AstrMessageEvent, cfg) -> bool:
        return _active is not None and _active.access_allowed(event)


class ListeningPlugin(Star):
    def __init__(self, context: Context, config):
        super().__init__(context)
        global _active
        self.settings = Settings.load(config)
        self.store = Store(self.settings)
        self.judge = Judge(context, self.settings)
        self.clock = time.monotonic
        self.closed = False
        self.judges: set[asyncio.Task] = set()
        self.stats = {"forced": 0, "automatic": 0, "judged": 0, "judge_errors": 0}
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
        """Observe successful sends on this event without replacing global SDKs.

        Args:
            event: Incoming group event whose replies should open a window.

        Returns:
            The event-local observation, installed once.
        """
        existing = event.get_extra(EXTRA)
        if isinstance(existing, Observation):
            return existing
        chat = self.store.get(group_key(event))
        observation = Observation(
            chat,
            TriggerTracker(
                event, self.context, lambda: self.settings.trigger_plugin_blacklist
            ),
            explicit=bool(event.is_at_or_wake_command),
            initial_chain=chat.chain,
            initially_active=chat.active(self.clock(), self.settings.max_rounds),
        )
        event.set_extra(EXTRA, observation)
        set_extra = event.set_extra

        def observed_extra(key, value):
            if key == "activated_handlers":
                value = observation.triggers.handlers(value)
            return set_extra(key, value)

        event.set_extra = observed_extra
        # Also support observation installed after the waking stage.
        handlers = event.get_extra("activated_handlers")
        if handlers is not None:
            event.set_extra("activated_handlers", handlers)
        send = event.send

        async def observed_send(message, *args, **kwargs):
            blocked = observation.triggers.blocked()
            result = await send(message, *args, **kwargs)
            if not blocked and self.eligible(event) and has_content(message):
                self.sent(observation, chain_text(message))
            return result

        event.send = observed_send
        if hasattr(event, "send_streaming"):
            streaming = event.send_streaming

            async def observed_streaming(generator, *args, **kwargs):
                blocked = observation.triggers.blocked()
                seen = False
                parts = []

                async def tracked():
                    nonlocal seen
                    async for message in generator:
                        if has_content(message):
                            seen = True
                            if sum(map(len, parts)) < MESSAGE_CHARS:
                                parts.append(chain_text(message))
                        yield message

                observation.stream_depth += 1
                try:
                    result = await streaming(tracked(), *args, **kwargs)
                except BaseException:
                    if observation.reply is not None:
                        observation.reply.sent = False
                    raise
                finally:
                    observation.stream_depth -= 1
                if seen and not blocked and self.eligible(event):
                    self.sent(observation, "".join(parts)[:MESSAGE_CHARS])
                return result

            event.send_streaming = observed_streaming
        return observation

    def sent(self, observation: Observation, text: str) -> None:
        """Register delivery only after the original send returns successfully."""
        if (
            self.closed
            or observation.ignore
            or observation.triggers.blocked()
            or not self.store.current(observation.chat)
        ):
            return
        reply = observation.reply
        if reply is None:
            reply = self.external_reply(observation)
            if reply is None:
                return
            observation.reply = reply
            reply.model_done = reply.model_ok = True
        reply.sent = True
        if not reply.model_done or not reply.text:
            reply.text = (reply.text + text)[:MESSAGE_CHARS]
        self.commit(observation)

    def external_reply(self, observation: Observation) -> Reply | None:
        """Count non-explicit external replies inside a window as continuations."""
        kind = (
            "external_auto"
            if observation.initially_active and not observation.explicit
            else "external"
        )
        reply = self.store.reply(observation.chat, kind, self.clock())
        if reply is not None and kind == "external_auto":
            reply.chain = observation.initial_chain
        return reply

    def commit(self, observation: Observation) -> None:
        """Commit once, after both successful generation and delivery."""
        reply = observation.reply
        if (
            reply is None
            or observation.stream_depth
            or not reply.sent
            or not reply.model_done
            or not reply.model_ok
            or self.closed
        ):
            return
        if self.store.commit(reply, self.clock()):
            self.logger.debug(
                "Listening chain %s: round %s/%s",
                reply.chat.key,
                reply.chat.rounds,
                self.settings.max_rounds,
            )

    @filter.custom_filter(EnabledGroups, priority=FIRST)
    async def listen(self, event: AstrMessageEvent):
        """Select one own request, or leave other wake sources to the host."""
        if not self.eligible(event):
            return
        observation = self.observe(event)
        chat = observation.chat
        text = (event.message_str or "").strip()
        original = "".join(
            str(getattr(part, "text", ""))
            for part in getattr(event.message_obj, "message", ())
        ).strip()
        normalized = normalize(original or text)
        text = text or original
        if event.get_extra("handlers_parsed_params", {}) and normalize(text) in {
            "listen",
            "listen_reset",
            "聆听",
            "聆听重置",
        }:
            observation.ignore = True
            return
        if text:
            chat.record(str(event.get_sender_name()), text)
        now = self.clock()
        forced = bool(text and self.settings.forced(normalized))
        observation.block = self.settings.block_other_wakes and chat.active(
            now, self.settings.max_rounds
        )
        if forced:
            reply = self.store.reply(chat, "force", now)
        else:
            if observation.block:
                event.should_call_llm(True)
            if not chat.available(now, self.settings.max_rounds):
                return
            if event.is_at_or_wake_command and not observation.block:
                return
            if text and self.settings.pointed(normalized):
                reply = self.store.reply(chat, "auto", now)
            else:
                reply = await self.consider(event, observation, text, now)
        if reply is None:
            return

        observation.reply = reply
        observation.permit = True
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
                or not self.store.valid(reply, self.clock())
            ):
                return
            # The host reloads this conversation after taking its session lock.
            yield event.request_llm(prompt=text, conversation=conversation)
        finally:
            observation.permit = False
            self.store.release(reply)
            event.should_call_llm(True)

    async def consider(self, event, observation, text: str, now: float) -> Reply | None:
        """Check budget before judging and revalidate every asynchronous result."""
        s = self.settings
        chat = observation.chat
        if not text or not s.judge_enabled or not s.judge_provider_id:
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
            self.logger.debug("Listening judge failed: %s", verdict.error)
            return None
        if verdict.probability <= 0 or verdict.probability < s.judge_threshold:
            return None
        return self.store.reply(chat, "auto", self.clock())

    @filter.custom_filter(EnabledGroups, priority=LAST)
    async def enforce(self, event: AstrMessageEvent) -> None:
        """Reassert the default-pipeline policy after normal plugin handlers."""
        if not self.eligible(event):
            return
        observation = event.get_extra(EXTRA)
        if isinstance(observation, Observation) and (
            observation.block or observation.handled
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
        if observation.permit and reply is not None:
            observation.permit = False
            if self.store.valid(reply, self.clock()):
                return
            event.stop_event()
            return
        if observation.handled or (
            self.settings.block_other_wakes
            and (
                observation.block
                or observation.chat.active(self.clock(), self.settings.max_rounds)
            )
        ):
            event.should_call_llm(True)
            event.stop_event()
            return
        if observation.triggers.blocked():
            return
        observation.reply = self.external_reply(observation)

    @filter.on_llm_response(priority=LAST)
    async def model_finished(self, event: AstrMessageEvent, response) -> None:
        """Stage a model result; generating text alone does not open a window."""
        if not self.eligible(event):
            return
        observation = self.observe(event)
        if observation.triggers.blocked():
            return
        reply = observation.reply
        if reply is None:
            reply = self.external_reply(observation)
            if reply is None:
                return
            observation.reply = reply
        reply.model_done = True
        text = str(getattr(response, "completion_text", "") or "").strip()
        reply.model_ok = (
            response is not None
            and getattr(response, "role", "") != "err"
            and bool(text or has_content(getattr(response, "result_chain", None)))
        )
        reply.text = text[:MESSAGE_CHARS]
        self.commit(observation)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.custom_filter(AllowedGroups)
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
            f"轮次：{chat.rounds}/{self.settings.max_rounds}（含首次回复）\n"
            f"监听：{state}，"
            f"剩余 {max(0, int(chat.expires_at - now))} 秒\n"
            f"当前检测：累计 {stage.messages} 条且间隔 {stage.seconds:g} 秒\n"
            f"强制唤醒：{self.settings.force_wake_enabled}；"
            f"窗口内禁用其他唤醒：{self.settings.block_other_wakes}\n"
            f"判断后端：{self.settings.judge_backend}；"
            f"模型：{self.settings.judge_provider_id or '未设置'}\n"
            f"统计：{self.stats}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.custom_filter(AllowedGroups)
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
