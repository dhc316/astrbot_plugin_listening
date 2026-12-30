"""Attribute model requests and skip blocked plugin requests on this event."""

from contextlib import aclosing
from copy import copy
from functools import wraps
from inspect import isasyncgen

from astrbot.api.provider import ProviderRequest

from .config import normalize

EXCLUDED_REQUEST = "_listening_excluded_request"
PLUGIN_REQUEST = "_listening_plugin_request"


def mark_requests(handler, excluded, blocked):
    @wraps(handler)
    async def wrapped(event, *args, **kwargs):
        def admitted(output):
            if isinstance(output, ProviderRequest):
                if blocked():
                    return False
                event.set_extra(PLUGIN_REQUEST, output)
                if excluded:
                    event.set_extra(EXCLUDED_REQUEST, output)
            return True

        result = handler(event, *args, **kwargs)
        if isasyncgen(result):
            async with aclosing(result):
                async for output in result:
                    if admitted(output):
                        yield output
        else:
            output = await result
            if admitted(output):
                yield output

    return wrapped


def watch_requests(event, context, blacklist, blocked):
    """The host sets activated_handlers after evaluating event filters."""
    if event.get_extra("_listening_watches_requests"):
        return
    event.set_extra("_listening_watches_requests", True)
    original = event.set_extra

    def set_extra(key, value):
        if key == "activated_handlers" and value:
            excluded = {
                plugin.module_path
                for plugin in context.get_all_stars()
                if plugin.name != "astrbot_plugin_listening"
                and any(
                    normalize(alias) in blacklist
                    for alias in (
                        plugin.name,
                        plugin.display_name,
                        plugin.root_dir_name,
                        getattr(plugin, "plugin_id", None)
                        or f"{plugin.author}/{plugin.name}",
                    )
                    if alias
                )
            }
            value = list(value)
            for index, handler in enumerate(value):
                if handler.handler_module_path == f"{__package__}.main":
                    continue
                local = copy(handler)
                local.handler = mark_requests(
                    handler.handler, handler.handler_module_path in excluded, blocked
                )
                value[index] = local
        return original(key, value)

    event.set_extra = set_extra
