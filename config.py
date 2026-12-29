"""Validated settings and normalized keyword matching."""

from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass
from typing import Any


def normalize(text: str) -> str:
    """Normalize width, case, invisible characters, and whitespace."""
    text = unicodedata.normalize("NFKC", str(text)).casefold()
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    return " ".join(text.split())


def number(value: Any, default: float, low: float, high: float) -> float:
    """Return a finite, bounded configuration number."""
    try:
        result = float(value)
        return max(low, min(high, result)) if math.isfinite(result) else default
    except (ValueError, TypeError, OverflowError):
        return default


def flag(value: Any, default: bool) -> bool:
    """Read booleans without interpreting the string 'false' as true."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        if value.strip().lower() in {"true", "1", "yes", "on"}:
            return True
        if value.strip().lower() in {"false", "0", "no", "off"}:
            return False
    return default


def words(value: Any) -> tuple[str, ...]:
    """Deduplicate normalized nonempty keywords."""
    if isinstance(value, str):
        value = value.replace("，", ",").split(",")
    if not isinstance(value, (list, tuple)):
        return ()
    normalized = (normalize(v)[:100] for v in value if isinstance(v, str))
    return tuple(dict.fromkeys(word for word in normalized if word))


def identifiers(value: Any) -> frozenset[str]:
    """Keep opaque platform IDs intact, including case and leading zeroes."""
    if isinstance(value, str):
        value = value.replace("，", ",").replace("\n", ",").split(",")
    elif isinstance(value, int) and not isinstance(value, bool):
        value = [value]
    if not isinstance(value, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(
        str(item).strip()
        for item in value
        if isinstance(item, (str, int))
        and not isinstance(item, bool)
        and str(item).strip()
    )


@dataclass(frozen=True, slots=True)
class AccessRule:
    mode: str = "off"
    whitelist: frozenset[str] = frozenset()
    blacklist: frozenset[str] = frozenset()

    @classmethod
    def load(cls, config: Any, scope: str) -> AccessRule:
        mode = str(config.get(f"{scope}_access_mode", "off")).strip().lower()
        # A malformed restriction must not silently enable unrestricted access.
        if mode not in {"off", "whitelist", "blacklist"}:
            return cls("whitelist")
        return cls(
            mode,
            identifiers(config.get(f"{scope}_whitelist")),
            identifiers(config.get(f"{scope}_blacklist")),
        )

    def allows(self, identifier: str, bot: str) -> bool:
        if self.mode == "off":
            return True
        aliases = {str(identifier), f"{bot}:{identifier}"}
        if not aliases.isdisjoint(self.blacklist):
            return False
        return self.mode == "blacklist" or not aliases.isdisjoint(self.whitelist)


@dataclass(frozen=True, slots=True)
class Stage:
    after: float = 0
    messages: int = 1
    seconds: float = 0


DEFAULT_STAGES = (Stage(), Stage(30, 3, 10), Stage(90, 5, 30))


def stages(value: Any) -> tuple[Stage, ...]:
    """Read an ordered staircase, using AND between count and time limits."""
    if not isinstance(value, list) or not value:
        return DEFAULT_STAGES
    parsed = {}
    for item in value[:32]:
        if not isinstance(item, dict):
            continue
        stage = Stage(
            number(item.get("after_seconds"), 0, 0, 86400),
            int(number(item.get("every_messages"), 1, 0, 10000)),
            number(item.get("every_seconds"), 0, 0, 3600),
        )
        parsed[stage.after] = stage
    if not parsed:
        return DEFAULT_STAGES
    parsed.setdefault(0, Stage())
    return tuple(parsed[key] for key in sorted(parsed))


@dataclass(frozen=True, slots=True)
class Settings:
    enabled: bool = True
    group_access: AccessRule = AccessRule()
    user_access: AccessRule = AccessRule()
    trigger_plugin_blacklist: frozenset[str] = frozenset()
    force_wake_enabled: bool = True
    allow_silent_reply: bool = True
    wake_words: tuple[str, ...] = ()
    pointer_words: tuple[str, ...] = ("你", "我", "他", "她", "它", "bot", "机器人")
    window_seconds: float = 180
    max_rounds: int = 3
    block_other_wakes: bool = False
    judge_enabled: bool = True
    judge_backend: str = "auto"
    judge_provider_id: str = ""
    judge_threshold: float = 0.65
    judge_timeout: float = 8
    judge_concurrency: int = 4
    history_size: int = 12
    max_chats: int = 256
    schedule: tuple[Stage, ...] = DEFAULT_STAGES

    @classmethod
    def load(cls, config: Any) -> Settings:
        """Build a single settings snapshot from the WebUI schema."""
        c = config if hasattr(config, "get") else {}
        backend = str(c.get("judge_backend", "auto")).strip().lower()
        return cls(
            enabled=flag(c.get("enabled"), True),
            group_access=AccessRule.load(c, "group"),
            user_access=AccessRule.load(c, "user"),
            trigger_plugin_blacklist=frozenset(
                normalize(value)
                for value in identifiers(c.get("window_trigger_plugin_blacklist"))
            ),
            force_wake_enabled=flag(c.get("force_wake_enabled"), True),
            allow_silent_reply=flag(c.get("allow_silent_reply"), True),
            wake_words=words(c.get("wake_words", [])),
            pointer_words=words(c.get("pointer_words", list(cls().pointer_words))),
            window_seconds=number(c.get("listen_window_seconds"), 180, 1, 3600),
            max_rounds=int(number(c.get("max_rounds"), 3, 1, 100)),
            block_other_wakes=flag(c.get("block_other_wakes"), False),
            judge_enabled=flag(c.get("judge_enabled"), True),
            judge_backend=backend if backend in {"auto", "jev", "llm"} else "auto",
            judge_provider_id=str(c.get("judge_provider_id") or "").strip(),
            judge_threshold=number(c.get("judge_threshold"), 0.65, 0, 1),
            judge_timeout=number(c.get("judge_timeout_seconds"), 8, 0.1, 60),
            judge_concurrency=int(number(c.get("judge_concurrency"), 4, 1, 16)),
            history_size=int(number(c.get("history_size"), 12, 2, 30)),
            max_chats=int(number(c.get("max_tracked_chats"), 256, 1, 4096)),
            schedule=stages(c.get("judge_schedule")),
        )

    def stage(self, age: float) -> Stage:
        """Select a stage relative to the start of the complete reply chain."""
        return next(s for s in reversed(self.schedule) if age >= s.after)

    def nickname(self, normalized: str) -> str:
        return next((word for word in self.wake_words if word in normalized), "")

    def pointed(self, normalized: str) -> bool:
        return any(w in normalized for w in self.pointer_words)
