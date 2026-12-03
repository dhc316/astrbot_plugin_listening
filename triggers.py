"""Mark only model requests yielded by an excluded plugin on this event."""

from contextlib import aclosing
from copy import copy
from functools import wraps
from inspect import isasyncgen

from astrbot.api.provider import ProviderRequest

from .config import normalize

EXCLUDED_REQUEST = "_listening_excluded_request"


def mark_requests(handler):
    @wraps(handler)
    async def wrapped(event, *args, **kwargs):
        def mark(output):
            if isinstance(output, ProviderRequest):
                event.set_extra(EXCLUDED_REQUEST, output)
            return output

        result = handler(event, *args, **kwargs)
        if isasyncgen(result):
            async with aclosing(result):
                async for output in result:
                    yield mark(output)
        else:
            yield mark(await result)

    return wrapped


def watch_excluded(event, context, blacklist):
    """The host sets activated_handlers after evaluating event filters."""
    if not blacklist or event.get_extra("_listening_watches_requests"):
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
                        plugin.plugin_id,
                    )
                    if alias
                )
            }
            value = list(value)
            for index, handler in enumerate(value):
                if handler.handler_module_path in excluded:
                    local = copy(handler)
                    local.handler = mark_requests(handler.handler)
                    value[index] = local
        return original(key, value)

    event.set_extra = set_extra
