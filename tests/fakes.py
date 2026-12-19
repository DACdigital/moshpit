"""Fake Claude SDK client and message builders. No Claude process, no network."""

import asyncio
import os
from typing import Any, AsyncIterator, Callable

from claude_agent_sdk import (
    AssistantMessage,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)


def init_msg(version="2.1.337"):
    return SystemMessage(subtype="init", data={"claude_code_version": version, "apiKeySource": "none"})


def text_msg(text):
    return AssistantMessage(content=[TextBlock(text=text)], model="haiku")


def tool_msg(name, tool_input, id="t1"):
    return AssistantMessage(content=[ToolUseBlock(id=id, name=name, input=tool_input)], model="haiku")


def tool_result_msg(id="t1", content="ok", is_error=False):
    return UserMessage(content=[ToolResultBlock(tool_use_id=id, content=content, is_error=is_error)])


def result_msg(cost=0.1, session="s", subtype="success", is_error=False, tokens=(10, 5)):
    return ResultMessage(subtype=subtype, duration_ms=1, duration_api_ms=1, is_error=is_error, num_turns=1,
                         session_id=session, total_cost_usd=cost,
                         usage={"input_tokens": tokens[0], "output_tokens": tokens[1],
                                "cache_read_input_tokens": 3, "cache_creation_input_tokens": 2})


def rate_limit_msg(five=0.2, seven=0.3, status="allowed", resets=2_000_000_000, window_status=None):
    ws = window_status or {}
    raw = {"status": status, "resetsAt": resets, "unifiedWindows": {
        "five_hour": {"utilization": five, "resetsAt": resets, "status": ws.get("five_hour", "allowed")},
        "seven_day": {"utilization": seven, "resetsAt": resets + 1000, "status": ws.get("seven_day", "allowed")}}}
    return RateLimitEvent(rate_limit_info=RateLimitInfo(status=status, resets_at=resets, utilization=None,
                                                        raw=raw), uuid="u", session_id="s")


class FakeClient:
    """Plays `behavior(client, text)` (an async generator of messages) for every query."""

    def __init__(self, options, behavior: Callable | None, contexts: list[dict]):
        self.options = options
        self.behavior = behavior
        self.contexts = contexts
        self.prompts: list[str] = []
        self.env_at_connect: dict[str, str] = {}
        self.connected = self.disconnected = False
        self.interrupted = 0
        self._text = ""
        self._gate = asyncio.Event()

    async def connect(self):
        # what the wrapper gets from the SDK (os.environ, then options.env); the CLI itself gets only MOSHPIT_CHILD_KEEP
        self.env_at_connect = {**{k: v for k, v in os.environ.items() if k != "CLAUDECODE"}, **self.options.env}
        self.connected = True

    async def disconnect(self):
        self.disconnected = True

    async def query(self, text):
        self.prompts.append(text)
        self._text = text

    async def receive_response(self) -> AsyncIterator[Any]:
        async for m in self.behavior(self, self._text):
            yield m

    async def interrupt(self):
        self.interrupted += 1
        self._gate.set()

    async def get_context_usage(self):
        return self.contexts.pop(0) if len(self.contexts) > 1 else self.contexts[0]

    async def call_tool_gate(self, tool, tool_input):
        """Ask the permission callback, like the CLI does."""
        return await self.options.can_use_tool(tool, tool_input, None)


class FakeSDK:
    def __init__(self, behavior=None, contexts=None):
        self.behavior = behavior or default_behavior
        self.contexts = contexts or [{"totalTokens": 1000, "maxTokens": 100000, "percentage": 1.0}]
        self.clients: list[FakeClient] = []

    def __call__(self, options):
        c = FakeClient(options, self.behavior, self.contexts)
        self.clients.append(c)
        return c


async def default_behavior(client, text):
    yield init_msg()
    yield text_msg("working")
    yield result_msg()
