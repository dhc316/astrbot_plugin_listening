"""Exercise distinct SDK response paths for a blacklisted functional plugin."""

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Star


class Utility(Star):
    @filter.regex(r".*proactive", priority=1_000_001)
    async def proactive(self, event: AstrMessageEvent):
        event.should_call_llm(True)
        yield event.request_llm(prompt="功能插件主动模型请求")

    @filter.command("utility_yield")
    async def yielded(self, event: AstrMessageEvent):
        yield event.plain_result("功能结果：yield")

    @filter.command("utility_return")
    async def returned(self, event: AstrMessageEvent):
        return event.plain_result("功能结果：return")

    @filter.command("utility_direct")
    async def direct(self, event: AstrMessageEvent):
        await event.send(event.plain_result("功能结果：direct"))

    @filter.command("utility_stream")
    async def streaming(self, event: AstrMessageEvent):
        async def chunks():
            yield event.plain_result("功能结果：stream1")
            yield event.plain_result("功能结果：stream2")

        await event.send_streaming(chunks())

    @filter.command("utility_model")
    async def model(self, event: AstrMessageEvent):
        yield event.request_llm(prompt="功能插件发起的模型请求")

    @filter.command("utility_manual_model")
    async def manual_model(self, event: AstrMessageEvent):
        yield ProviderRequest(prompt="功能插件手动构造的模型请求")

    @filter.command("utility_mixed")
    async def mixed(self, event: AstrMessageEvent):
        yield event.plain_result("功能结果：mixed")

    @filter.command("utility_high", priority=1_000_001)
    async def high_priority(self, event: AstrMessageEvent):
        yield event.plain_result("功能结果：high")

    @filter.regex(r"listener_only")
    async def silent(self, event: AstrMessageEvent):
        return None
