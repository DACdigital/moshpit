"""Which crew questions an agent seat may decide.

A question carries a `kind`, set by the asking agent. The asker's word is only a claim: this module is an allow
list. Only `how`, `what` and `why` may go to an agent seat. Every other value, a missing one included, stays with
the human. The owner-reserved kinds are a code constant: no config, rule or payload changes them.
"""

from dataclasses import dataclass

AGENT_KINDS = frozenset({"how", "what", "why"})

_RESERVED_REASONS = {
    "outward": "it is an outward step: only the owner may send or publish outside the project",
    "budget_limits": "it changes a budget or a limit: only the owner may raise one",
    "goal_change": "it changes the goal: only the owner sets the goal",
    "security_exception": "it asks for a security exception: only the owner may allow one",
    "legal": "it is a legal matter: only the owner may decide it",
    "irreversible": "it cannot be undone: only the owner may decide it",
}
OWNER_RESERVED = frozenset(_RESERVED_REASONS)

NOT_CLASSIFIED = "the agent did not say what kind of question this is"

# what an agent is told each kind means; one text for the tool descriptions and the refusal
KINDS_TEXT = ("how (a technical choice), what (what to build) or why (its purpose), which the lead can answer; or "
              "outward (sending or publishing outside the project), budget_limits (a budget or a limit), goal_change "
              "(changing the goal), security_exception (an exception to a security rule), legal (a legal matter) or "
              "irreversible (a step that cannot be undone), which only the owner may decide")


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


def known_kind(kind: object) -> str | None:
    """The kind as it is stored: one of the known kinds, or None. Other input is never kept."""
    return kind if isinstance(kind, str) and (kind in AGENT_KINDS or kind in OWNER_RESERVED) else None


def is_crew_question(gate: str, payload: dict) -> bool:
    """A question gate, or a stuck gate that asks a question (moshpit_ask has a `question`, AskUserQuestion has
    a non-empty `questions` list, as the UI reads it). A stuck gate with neither is an agent that gave up, not a
    question."""
    qs = payload.get("questions")
    return gate == "question" or (gate == "stuck" and bool(payload.get("question") or (isinstance(qs, list) and qs)))


def asks_a_question(gate: str, payload: dict) -> bool:
    """Whether this approval is one question a person has to read and answer: a PO question, or a stuck gate that
    carries the agent's own `question`. AskUserQuestion (a non-empty `questions` list) is another shape with its own
    texts, and a stuck gate with neither is an agent that gave up: neither takes the plain fields."""
    return gate == "question" or (gate == "stuck" and bool(payload.get("question")))


def lead_tool(gate: str, payload: dict) -> str:
    """The tool the lead settles this approval with. Every text to the lead takes the name from here."""
    return "moshpit_answer" if is_crew_question(gate, payload) else "moshpit_decide"


SUPERVISED_REASON = "the project is supervised, so the human answers every question"
LEAD_ASKED_REASON = "the lead asked it, so no agent seat can answer it"
NO_LEAD_REASON = "no lead agent is available to answer it"
RULE_REASON = "a gate rule keeps this question with the human"


def _has_lead_seat(conn, project_id: str, lead_role: str | None) -> bool:
    """Whether an active agent holds lead_role in this project."""
    return conn.execute("SELECT 1 FROM agent WHERE project_id = ? AND role_id = ? AND def_status = 'active' LIMIT 1",
                        (project_id, lead_role)).fetchone() is not None


def goes_to_person(conn, project_id: str, *, kind: object, role: str | None, lead_role: str | None,
                   autonomy: str) -> bool:
    """Whether a question goes straight to a person, and must therefore say why it matters and what each option does.

    Crowd control (a project that is not autonomous) decides every question. So does an autonomous one when the kind is
    one only the owner may decide, when the kind is missing or unknown, when the lead asks about its own question, or
    when no agent holds the lead seat. Everything else waits for an agent seat, and those two fields stay optional."""
    if autonomy != "autonomous":
        return True
    if classify(kind).to_human:
        return True
    if lead_role is not None and role == lead_role:
        return True
    return not _has_lead_seat(conn, project_id, lead_role)


def settle_proposal(conn, project_id: str, decision, *, role: str | None, lead_role: str | None, autonomy: str):
    """Who decides an advisor proposal. Returns (decision, human_reason). No gate rule changes it: a supervised
    project asks the human, an autonomous one the lead first. Whether the lead may accept it is checked when it
    decides (gates.proposals)."""
    from moshpit.gates.engine import Decision

    def to(mode: str) -> Decision:
        return Decision("human", mode, decision.level, decision.reviewer_role)

    if autonomy != "autonomous":
        return to("human"), None
    if role is not None and role == lead_role:
        return to("human"), "the lead made it, so no agent seat can decide it"
    return (to("lead"), None) if _has_lead_seat(conn, project_id, lead_role) else (to("human"), NO_LEAD_REASON)


def settle_prompt(decision, *, leads_own: bool, by_lead: bool, has_lead: bool):
    """Who decides about a prompt text an agent proposed. `decision` is what the gate rules and the autonomy mode gave.

    Nobody approves a change to their own prompt or their own proposal. An agent that is not the lead proposes only for
    its own prompt, so `auto` sends it to the lead. A proposal for the lead's own prompt (`leads_own`), and one by the
    lead that would wait for the lead, goes to the human."""
    from moshpit.gates.engine import Decision

    mode = "lead" if decision.mode == "auto" and not by_lead else decision.mode
    if leads_own or (by_lead and mode != "auto") or (mode == "lead" and not has_lead):
        mode = "human"
    return Decision(decision.configured_mode, mode, decision.level, decision.reviewer_role)


def settle_question(conn, project_id: str, decision, *, kind: object, role: str | None, lead_role: str | None,
                    autonomy: str):
    """Fix the route of a crew question that carries a `kind` key. Returns (decision, human_reason).

    `decision` is what the gate rules and the autonomy mode gave. A reserved or unclassified kind is the human's (the
    caller has already made it human-only). A how, what or why question goes to the lead seat when the project is
    autonomous and an agent holds lead_role; otherwise it goes to the human, with the reason. A question is never
    denied or answered silently here: only a gate rule `auto` or `deny` that the operator wrote is left alone."""
    from moshpit.gates.engine import Decision

    def human(reason: str):
        return Decision(decision.configured_mode, "human", decision.level, decision.reviewer_role, False, reason), reason

    route = classify(kind)
    if route.to_human:
        return human(route.reason or NOT_CLASSIFIED)
    if decision.mode == "deny" and not decision.refused:
        return decision, None  # the operator's own deny rule
    if decision.mode == "auto":
        return decision, None  # the operator's own auto rule
    if decision.mode == "lead":
        return (decision, None) if _has_lead_seat(conn, project_id, lead_role) else human(NO_LEAD_REASON)
    if lead_role is not None and role == lead_role:  # a refusal of the self-approval guard, or the lead's own rule
        return human(LEAD_ASKED_REASON)
    return human(SUPERVISED_REASON if autonomy != "autonomous" else RULE_REASON)
