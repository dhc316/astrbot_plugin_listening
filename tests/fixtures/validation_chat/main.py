"""Send allowed replies independently of functional-plugin listeners."""

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Star


class Chat(Star):
    @filter.command("utility_allowed")
    async def allowed(self, event: AstrMessageEvent):
        yield event.plain_result("正常聊天回复")

    @filter.regex(r"utility_mixed", priority=-10)
    async def mixed(self, event: AstrMessageEvent):
        yield event.plain_result("正常聊天回复：mixed")
