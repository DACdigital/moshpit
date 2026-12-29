"""What the lead may accept of an advisor proposal. It may turn down any; it accepts only inside the agreed scope and
cost, and everything else goes to the human.

The lead says `inside_scope` with its reason. That word alone is weak, so the server also reads the kind and two
fixed fields of the advisor: `cost_change` and `touches`. A second look at the words for money, a cost, a role, the
scope or an earlier decision can only send more to the human. It cannot judge whether a plain "change" is inside the
scope: that stays on the lead's word."""

import re

_MONEY = re.compile(r"\b(budget\w*|spend\w*|price\w*|paid|licen[sc]e fees?)\b|[$€£]|(?<![a-z])(usd|eur|euros?|pln|dollars?)(?![a-z])",
                    re.I)
_MORE = re.compile(r"(?<!\bno )\b(more|extra|additional|higher|increase\w*|another|twice|doubl\w*)\b|\+\s*\d", re.I)  # read in the cost only
_ROLE = re.compile(r"\b(roles?|models?|worker types?|prompts?|claude|opus|sonnet|haiku|fable|codex|qwen|gemini|gpt)\b", re.I)
_SCOPE = re.compile(r"\b(scope|brief|decisions?|D-\d+)\b", re.I)

SAID_OUTSIDE = "the lead says it is not inside the agreed scope and cost"
NAMES_MONEY = "it names the budget or money"
COSTS_MORE = "it costs more"
NAMES_ROLE = "it names a role, a model, a worker type or a prompt"
NAMES_SCOPE = "it names the scope, the brief or an earlier decision"
COST_NOT_SAID = "it does not say whether the cost is less, the same or more"
TOUCHES_NOT_SAID = "it does not say whether it changes a role, a model, a worker type, a prompt or the brief"


def names_money(text: str) -> bool:
    return bool(_MONEY.search(text))


def why_for_the_human(payload: dict, *, inside_scope: bool) -> str | None:
    """Why the lead's acceptance is not enough, or None when it is."""
    if not inside_scope:
        return SAID_OUTSIDE
    cost, touches = payload.get("cost_change"), payload.get("touches")
    if cost not in ("less", "same"):
        return COSTS_MORE if cost == "more" else COST_NOT_SAID
    if not isinstance(touches, list):
        return TOUCHES_NOT_SAID
    if touches:
        return f"it changes: {', '.join(map(str, touches))}"
    text = " ".join(str(payload.get(k) or "") for k in ("title", "changes", "effect_cost"))
    if _MONEY.search(text):
        return NAMES_MONEY
    if _MORE.search(str(payload.get("effect_cost") or "")):
        return COSTS_MORE
    if _ROLE.search(text):
        return NAMES_ROLE
    if payload.get("kind") != "change":
        return f"a proposal to {payload.get('kind')} changes the scope"
    return NAMES_SCOPE if _SCOPE.search(text) else None
