"""Can an SDK session on the seat use the claude.ai connectors (Discord, EstiMate, Drive, Gmail)?

Run: uv run python tools/connectors.py [list|status|read|both]

Run 1 lists the connector servers and their status. Run 2 makes one read-only call per connector.
Only read-only tools are allowed. The script prints tool names, error flags and result sizes,
never the content, so no real data ends up in logs.
"""

import argparse
import asyncio

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, PermissionResultAllow,
                              PermissionResultDeny, ResultMessage, SystemMessage, ToolResultBlock, ToolUseBlock,
                              UserMessage)

try:
    from tools._env import wipe_env
except ModuleNotFoundError as e:  # run directly as a script, tools/ is on sys.path
    if e.name not in ("tools", "tools._env"):
        raise  # a real error inside _env.py, not the package layout
    from _env import wipe_env  # type: ignore[no-redef]

def use_seat_login() -> None:
    """Make the SDK use the seat login in ~/.claude, not an API key or an outer Claude Code session."""
    wipe_env()


WANTED = ("discord", "estimate", "drive", "gmail")
READ_ONLY = {  # one harmless read per connector: (server keyword, tool)
    ("estimate", "list_currencies"),
    ("discord", "list_guilds"),
    ("drive", "list_recent_files"),
    ("gmail", "list_labels"),
}


def allowed(name: str) -> bool:
    server, _, tool = name.removeprefix("mcp__").rpartition("__")
    return any(k in server.lower() and tool == t for k, t in READ_ONLY)


async def gate(name, _input, _ctx):
    if allowed(name) or name == "ToolSearch":
        return PermissionResultAllow()
    print(f"  denied {name}")
    return PermissionResultDeny(message="Only the four listed read-only tools are allowed.")


async def list_servers() -> None:
    opts = ClaudeAgentOptions(model="haiku", setting_sources=[], max_turns=1)
    async with ClaudeSDKClient(opts) as c:
        await c.query("Reply with the single word ok.")
        async for m in c.receive_response():
            if isinstance(m, SystemMessage) and m.subtype == "init":
                servers = m.data.get("mcp_servers", [])
                print(f"  {len(servers)} MCP servers")
                for s in servers:
                    print(f"  server {s['name']}: {s.get('status')}")
                tools = [t for t in m.data.get("tools", []) if any(w in t.lower() for w in WANTED)]
                print(f"  {len(tools)} connector tools in init")
            if isinstance(m, ResultMessage):
                print(f"  cost ${m.total_cost_usd or 0:.4f}")


async def status(wait_s: float = 8.0) -> None:
    """No model call: open a session, let MCP connect, ask the CLI for its MCP status."""
    opts = ClaudeAgentOptions(model="haiku", setting_sources=[])
    async with ClaudeSDKClient(opts) as c:
        for _ in range(3):
            await asyncio.sleep(wait_s)
            st = await c.get_mcp_status()
            servers = st.get("mcpServers", st.get("servers", [])) if isinstance(st, dict) else st
            print(f"  {len(servers)} servers after {wait_s:.0f}s more")
        for s in servers:
            cfg = s.get("config", {}) or {}
            n = len(s.get("tools", []) or [])
            print(f"  server {s.get('name')}: {s.get('status')} type={cfg.get('type')} scope={s.get('scope')} tools={n}")
            if s.get("status") == "connected" and any(w in s.get("name", "").lower() for w in WANTED):
                for t in s.get("tools", []):
                    ann = t.get("annotations") or {}
                    print(f"    {t.get('name')} readOnly={ann.get('readOnly', ann.get('readOnlyHint'))}"
                          f" destructive={ann.get('destructive', ann.get('destructiveHint'))}")


async def read_calls() -> None:
    opts = ClaudeAgentOptions(model="haiku", setting_sources=[], max_turns=12, can_use_tool=gate)
    prompt = ("Call each of these tools once, with minimal arguments (page size 1 where there is one): "
              + ", ".join(f"{t} on the {k} connector" for k, t in sorted(READ_ONLY))
              + ". Load them with ToolSearch first if needed. "
              "Do not repeat any result. When done, reply with the single word done.")
    async with ClaudeSDKClient(opts) as c:
        await c.query(prompt)
        names = {}
        async for m in c.receive_response():
            if isinstance(m, AssistantMessage):
                for b in m.content:
                    if isinstance(b, ToolUseBlock):
                        names[b.id] = b.name
            if isinstance(m, UserMessage) and isinstance(m.content, list):
                for b in m.content:
                    if isinstance(b, ToolResultBlock) and names.get(b.tool_use_id) != "ToolSearch":
                        size = len(str(b.content or ""))
                        print(f"  {names.get(b.tool_use_id)}: error={bool(b.is_error)} chars={size}")
            if isinstance(m, ResultMessage):
                print(f"  cost ${m.total_cost_usd or 0:.4f}")


STEPS = ("list", "status", "read", "both")


def parse_step(argv: list[str] | None = None) -> str:
    ap = argparse.ArgumentParser(description="Check which claude.ai connectors a seat session can use.")
    ap.add_argument("step", nargs="?", default="both", choices=STEPS,
                    help="list: servers with a model call; status: servers, no model call; read: one read-only call "
                         "per connector; both: list and read (default)")
    return ap.parse_args(argv).step


async def main(step: str) -> None:
    use_seat_login()
    if step in ("list", "both"):
        print("run 1: connector servers")
        await list_servers()
    if step == "status":
        print("status: MCP servers without a model call")
        await status()
    if step in ("read", "both"):
        print("run 2: one read-only call per connector")
        await read_calls()


if __name__ == "__main__":
    asyncio.run(main(parse_step()))
