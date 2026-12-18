"""Live check: which MCP servers does a worker get with the isolation settings moshpit uses?

Run: uv run python tools/mcp_isolation.py
Starts two one-turn Haiku sessions on the seat (strict_mcp_config, and ENABLE_CLAUDEAI_MCP_SERVERS=false)
and prints how many MCP servers each one sees. The unit tests check the options; this checks the effect.
"""

import asyncio
import os
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, SystemMessage


async def probe(label: str, **kw) -> None:
    opts = ClaudeAgentOptions(model="haiku", setting_sources=[], max_turns=1, **kw)
    async with ClaudeSDKClient(opts) as c:
        await c.query("Reply with the single word ok.")
        async for m in c.receive_response():
            if isinstance(m, SystemMessage) and m.subtype == "init":
                names = [s["name"] for s in m.data.get("mcp_servers", [])]
                print(f"{label}: {len(names)} servers {names[:3]}")


async def main() -> None:
    for k in list(os.environ):
        if k.startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE")):
            del os.environ[k]
    os.environ["CLAUDE_CONFIG_DIR"] = str(Path.home() / ".claude")
    await probe("strict_mcp_config", strict_mcp_config=True)
    await probe("ENABLE_CLAUDEAI_MCP_SERVERS=false", env={"ENABLE_CLAUDEAI_MCP_SERVERS": "false"})


if __name__ == "__main__":
    asyncio.run(main())
