"""claude.ai connectors for the source fetcher: read tools only.

Connector tools are named mcp__claude_ai_<Server_Name>__<tool>. The server name is the user's own
(for example "Team Discord"), so a rule matches a word in the server name plus a tool name. Rules come
from the project's source kinds (.moshpit/discovery/sources.yaml, see flow/sources.py). The list is deny
by default: read-only annotations are missing on some connectors, so they are not used. Tool names that
look like writes are refused when the rules are built, so an edited kinds file cannot open a write tool.
"""

from dataclasses import dataclass

PREFIX = "mcp__claude_ai_"
WRITE_WORDS = frozenset({
    "send", "post", "reply", "forward", "create", "update", "edit", "write", "delete", "trash", "untrash",
    "remove", "add", "share", "label", "unlabel", "mark", "unmark", "set", "copy", "move", "rename", "login",
    "draft", "apply", "bulk", "upload", "insert", "append", "clear", "archive", "invite", "assign", "comment",
    "react", "reaction", "publish", "submit", "approve", "reject", "respond", "request", "follow", "batch",
})


class ConnectorRuleError(ValueError):
    pass


@dataclass(frozen=True)
class Rule:
    kind: str
    server: str            # a word in the server name, lower case
    tools: frozenset[str]


def looks_like_write(tool: str) -> bool:
    return bool(set(tool.lower().split("_")) & WRITE_WORDS)


def rule(kind: str, server: str | None, tools) -> Rule:
    server = (server or "").strip().lower()
    names = frozenset(str(t).strip() for t in tools or [] if str(t).strip())
    if not server or not names:
        raise ConnectorRuleError(f"source kind '{kind}': give server and read_tools")
    bad = sorted(t for t in names if looks_like_write(t))
    if bad:
        raise ConnectorRuleError(f"source kind '{kind}': {', '.join(bad)} look like write tools; only read tools are allowed")
    return Rule(kind, server, names)


def split(tool: str) -> tuple[str, str] | None:
    """(server part, tool name) of a connector tool, or None for any other tool."""
    if not tool.startswith(PREFIX):
        return None
    server, sep, name = tool[len(PREFIX):].rpartition("__")
    return (server, name) if sep and server and name else None


def is_connector(tool: str) -> bool:
    return split(tool) is not None


def kind_of(tool: str, rules) -> str | None:
    """The source kind a connector tool belongs to, if a rule allows it."""
    parts = split(tool)
    if not parts:
        return None
    server, name = parts
    words = set(server.lower().split("_"))
    for r in rules or ():
        if r.server in words and name in r.tools and not looks_like_write(name):
            return r.kind
    return None


def allowed(tool: str, rules) -> bool:
    """True only for a listed read tool on a matching connector. Writes and unknown tools are False."""
    return kind_of(tool, rules) is not None


def describe(rules) -> str:
    """The read tools per source kind, for the fetcher prompt."""
    return "\n".join(f"- {r.kind} (connector with '{r.server}' in its name): {', '.join(sorted(r.tools))}" for r in rules)
