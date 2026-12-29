"""Bounded group state with independently owned automatic requests."""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from itertools import count

from .config import Settings, Stage

MESSAGE_CHARS = 500
LEASE_SECONDS = 300


@dataclass(slots=True)
class Chat:
    key: str
    version: int
    chain: int = 0
    parent_chain: int = -1
    capped_until: float = 0
    started_at: float = 0
    expires_at: float = 0
    rounds: int = 0
    pending: int | None = None
    pending_until: float = 0
    judging: int | None = None
    last_judge: float | None = None
    since_judge: int = 0
    last_bot: str = ""
    last_reason: str = ""
    history: deque = field(default_factory=deque)

    def active(self, now: float, limit: int) -> bool:
        return self.expires_at > now and self.rounds < limit

    def capped(self, now: float) -> bool:
        return self.capped_until > now

    def available(self, now: float, limit: int) -> bool:
        if self.pending is not None and self.pending_until <= now:
            self.pending = None
        return self.active(now, limit) and self.pending is None

    def record(self, sender: str, text: str) -> None:
        self.history.append((sender[:60], text[:MESSAGE_CHARS]))

    def due(self, now: float, stage: Stage) -> bool:
        return self.since_judge >= stage.messages and (
            self.last_judge is None or now - self.last_judge >= stage.seconds
        )


@dataclass(slots=True)
class Reply:
    chat: Chat
    kind: str
    token: int
    chain: int
    sent: bool = False
    model_ok: bool = False
    reason: str = ""
    committed: bool = False
    text: str = ""
    allow_silence: bool = False
    silent: bool = False


class Store:
    """Keep a hard LRU limit; evicted work loses permission to commit."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.chats: OrderedDict[str, Chat] = OrderedDict()
        self.tokens = count(1)

    def get(self, key: str) -> Chat:
        chat = self.chats.pop(key, None)
        if chat is None:
            while len(self.chats) >= self.settings.max_chats:
                self.chats.popitem(last=False)
            chat = Chat(key, next(self.tokens))
            chat.history = deque(maxlen=self.settings.history_size)
        self.chats[key] = chat
        return chat

    def current(self, chat: Chat) -> bool:
        return self.chats.get(chat.key) is chat

    def reply(self, chat: Chat, kind: str, now: float) -> Reply | None:
        """Reserve auto requests atomically; force requests bypass auto limits."""
        if not self.current(chat):
            return None
        token = next(self.tokens)
        if kind == "auto":
            if not chat.available(now, self.settings.max_rounds):
                return None
            chat.judging = None
            chat.pending = token
            chat.pending_until = now + LEASE_SECONDS
        return Reply(chat, kind, token, chat.chain)

    def valid(self, reply: Reply, now: float) -> bool:
        if not self.current(reply.chat):
            return False
        if reply.kind in {"auto", "continuation"} and (
            reply.chat.chain != reply.chain
            or reply.chat.rounds >= self.settings.max_rounds
        ):
            return False
        return reply.kind != "auto" or (
            reply.chat.pending == reply.token and reply.chat.pending_until > now
        )

    def can_submit(self, reply: Reply, now: float) -> bool:
        return self.valid(reply, now) and reply.chat.active(
            now, self.settings.max_rounds
        )

    def release(self, reply: Reply) -> None:
        """Release only a lease still owned by this exact request."""
        if self.current(reply.chat) and reply.chat.pending == reply.token:
            reply.chat.pending = None

    def commit(self, reply: Reply, now: float) -> bool:
        """Update a delivered answer, counting only this plugin's replies."""
        if reply.committed or reply.silent:
            return False
        chat = reply.chat
        if reply.kind in {"force", "external"} and reply.chain != chat.chain:
            # Two genuine requests arrived before the first answer opened a window.
            if reply.chain != chat.parent_chain or not chat.active(
                now, self.settings.max_rounds
            ):
                return False
            if reply.kind == "force":
                reply.kind = "continuation"
            reply.chain = chat.chain
        if not self.valid(reply, now):
            return False
        if reply.kind == "external" and chat.capped(now):
            return False
        if reply.kind in {"auto", "continuation"}:
            chat.rounds += 1
            self.release(reply)
        elif reply.kind != "external" or not chat.active(now, self.settings.max_rounds):
            chat.parent_chain = chat.chain
            chat.chain = next(self.tokens)
            chat.started_at = now
            chat.rounds = 1 if reply.kind == "force" else 0
            chat.pending = None
        chat.judging = None
        chat.last_judge = now
        chat.since_judge = 0
        chat.last_reason = reply.reason
        chat.last_bot = reply.text[:MESSAGE_CHARS]
        chat.expires_at = (
            now + self.settings.window_seconds
            if chat.rounds < self.settings.max_rounds
            else 0
        )
        chat.capped_until = 0 if chat.expires_at else now + self.settings.window_seconds
        reply.committed = True
        return True

    def reset(self, key: str) -> None:
        self.chats.pop(key, None)

    def clear(self) -> None:
        self.chats.clear()
