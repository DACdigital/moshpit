"""Live check: which MCP servers does a worker get with the isolation settings moshpit uses?

Run: uv run python tools/mcp_isolation.py
Starts two one-turn Haiku sessions on the seat (strict_mcp_config, and ENABLE_CLAUDEAI_MCP_SERVERS=false)
and prints how many MCP servers each one sees. The unit tests check the options; this checks the effect.
"""

import asyncio

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, SystemMessage

try:
    from tools._env import wipe_env
except ModuleNotFoundError as e:  # run directly as a script, tools/ is on sys.path
    if e.name not in ("tools", "tools._env"):
        raise  # a real error inside _env.py, not the package layout
    from _env import wipe_env  # type: ignore[no-redef]


async def probe(label: str, **kw) -> None:
    opts = ClaudeAgentOptions(model="haiku", setting_sources=[], max_turns=1, **kw)
    async with ClaudeSDKClient(opts) as c:
        await c.query("Reply with the single word ok.")
        async for m in c.receive_response():
            if isinstance(m, SystemMessage) and m.subtype == "init":
                names = [s["name"] for s in m.data.get("mcp_servers", [])]
                print(f"{label}: {len(names)} servers {names[:3]}")


async def main() -> None:
    wipe_env()
    await probe("strict_mcp_config", strict_mcp_config=True)
    await probe("ENABLE_CLAUDEAI_MCP_SERVERS=false", env={"ENABLE_CLAUDEAI_MCP_SERVERS": "false"})


if __name__ == "__main__":
    asyncio.run(main())
