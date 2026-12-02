"""Attribute replies using event-local handlers, without patching the registry."""

from __future__ import annotations

import inspect
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from functools import wraps
from weakref import ref

from .config import normalize


@dataclass(frozen=True, slots=True)
class Origin:
    event: ref
    aliases: frozenset[str]


_current: ContextVar[Origin | None] = ContextVar("listening_reply_origin", default=None)


class TriggerTracker:
    """Keep execution attribution separate from delivery after a handler yields."""

    def __init__(self, event, context, blacklist):
        self.event = ref(event)
        self.context = context
        self.blacklist = blacklist
        self.delivery: Origin | None = None
        self.failed: Origin | None = None
        self.plugins: dict[str, frozenset[str]] | None = None

    def aliases(self, module):
        if self.plugins is None:
            self.plugins = {}
            for plugin in self.context.get_all_stars():
                if not plugin.module_path or plugin.name == "astrbot_plugin_listening":
                    continue
                root = plugin.module_path.removesuffix(".main")
                self.plugins[root] = frozenset(
                    normalize(value)
                    for value in (
                        plugin.name,
                        plugin.display_name,
                        plugin.root_dir_name,
                        plugin.plugin_id,
                    )
                    if value
                )
        while module:
            if module in self.plugins:
                return self.plugins[module]
            module = module.rpartition(".")[0]
        return None

    def caller(self):
        """Recognize direct sends from hooks outside adapter-message handlers."""
        frame = inspect.currentframe()
        try:
            for _ in range(48):
                if frame is None:
                    break
                if (
                    aliases := self.aliases(frame.f_globals.get("__name__", ""))
                ) is not None:
                    return aliases
                frame = frame.f_back
        finally:
            del frame
        return None

    def blocked(self) -> bool:
        if not (blacklist := self.blacklist()):
            return False
        if (aliases := self.caller()) is not None:
            return not aliases.isdisjoint(blacklist)
        origin = _current.get()
        if origin is None or origin.event() is not self.event():
            origin = self.delivery or self.failed
        return origin is not None and not origin.aliases.isdisjoint(blacklist)

    def handlers(self, handlers):
        """Clone only this event's handlers; registered plugin methods stay intact."""
        if not self.blacklist() or not isinstance(handlers, list):
            return handlers
        result = []
        for handler in handlers:
            if getattr(handler.handler, "_listening_tracker", None) is self:
                result.append(handler)
                continue
            aliases = self.aliases(handler.handler_module_path)
            # Unknown handlers retain their normal behavior and may open windows.
            if aliases is None:
                result.append(handler)
                continue
            local = copy(handler)
            local.handler = self.wrap(handler.handler, Origin(self.event, aliases))
            result.append(local)
        return result

    def wrap(self, handler, origin):
        """Reset execution context before yielding; delivery uses event-local state."""

        @wraps(handler)
        async def scoped(event, *args, **kwargs):
            self.failed = None
            try:
                token = _current.set(origin)
                try:
                    pending = handler(event, *args, **kwargs)
                    if inspect.isawaitable(pending):
                        pending = await pending
                finally:
                    _current.reset(token)
                if not inspect.isasyncgen(pending):
                    previous, self.delivery = self.delivery, origin
                    try:
                        yield pending
                    finally:
                        self.delivery = previous
                    return
                try:
                    while True:
                        token = _current.set(origin)
                        try:
                            output = await anext(pending)
                        except StopAsyncIteration:
                            break
                        finally:
                            _current.reset(token)
                        previous, self.delivery = self.delivery, origin
                        try:
                            yield output
                        finally:
                            self.delivery = previous
                finally:
                    token = _current.set(origin)
                    try:
                        await pending.aclose()
                    finally:
                        _current.reset(token)
            except Exception:
                self.failed = origin
                raise

        scoped._listening_tracker = self
        return scoped
