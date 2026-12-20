"""Which crew questions an agent seat may decide.

A question carries a `kind`, set by the asking agent. The asker's word is only a claim: this module is an allow
list. Only `how`, `what` and `why` may go to an agent seat. Every other value, a missing one included, stays with
the human. The owner-reserved kinds are a code constant: no config, rule or payload changes them.
"""

from dataclasses import dataclass

AGENT_KINDS = frozenset({"how", "what", "why"})

_RESERVED_REASONS = {
    "outward": "It is an outward step: only the owner may send or publish outside the project.",
    "budget_limits": "It changes a budget or a limit: only the owner may raise one.",
    "goal_change": "It changes the goal: only the owner sets the goal.",
    "security_exception": "It asks for a security exception: only the owner may allow one.",
    "legal": "It is a legal matter: only the owner may decide it.",
    "irreversible": "It cannot be undone: only the owner may decide it.",
}
OWNER_RESERVED = frozenset(_RESERVED_REASONS)

NOT_CLASSIFIED = "not classified"


@dataclass(frozen=True)
class Route:
    to_human: bool
    reason: str | None  # why the human must answer; None when an agent seat may


def classify(kind: object) -> Route:
    """The route for a kind. Anything that is not exactly one of the known kinds goes to the human."""
    if isinstance(kind, str):
        if kind in AGENT_KINDS:
            return Route(False, None)
        if kind in OWNER_RESERVED:
            return Route(True, _RESERVED_REASONS[kind])
    return Route(True, NOT_CLASSIFIED)


def human_reason(kind: object) -> str | None:
    """Why this question needs the human, or None when an agent seat may answer it."""
    return classify(kind).reason
