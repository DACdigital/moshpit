"""Project types for the new-project wizard. Kept in one place; ids match the Discovery question bank.
A project has a list of types (a mobile app with an LLM inside). Their rules are combined: question groups are
united, and where two types set the same setting the stricter value wins (see STRICTER)."""

import json
from collections.abc import Sequence
from typing import Any, Callable

PROJECT_TYPES: list[dict[str, str]] = [
    {"id": "generic", "name": "General software", "description": "A normal application or service with no special risk."},
    {"id": "ai", "name": "AI or machine learning", "description": "Trained models, data pipelines, evaluation."},
    {"id": "llm", "name": "LLM application", "description": "Prompts, agents or retrieval on top of a language model."},
    {"id": "integration", "name": "Integration", "description": "Connects existing systems, APIs or data sources."},
    {"id": "mobile", "name": "Mobile app", "description": "An iOS or Android app with its backend."},
    {"id": "small", "name": "Small tool", "description": "A small script, internal tool or prototype."},
]

PROJECT_TYPE_IDS = [t["id"] for t in PROJECT_TYPES]
DEFAULT_TYPES = ["generic"]


def as_list(value: object) -> list[str]:
    """A project's types from a request or a file: one id or a list of ids. Order is kept, repeats are dropped.
    Raises ValueError for an empty value, a non-string or an id that is not a known type."""
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)) or not items:
        raise ValueError("choose at least one project type")
    out: list[str] = []
    for t in items:
        if not isinstance(t, str) or t not in PROJECT_TYPE_IDS:
            raise ValueError(f"must be one of {', '.join(PROJECT_TYPE_IDS)}")
        if t not in out:
            out.append(t)
    return out


def parse_stored(text: str | None) -> list[str]:
    """The types in the database: JSON text, or the bare id an older database holds. Empty or unreadable: generic."""
    raw = (text or "").strip()
    try:
        data = json.loads(raw) if raw.startswith("[") else raw
    except ValueError:
        return list(DEFAULT_TYPES)
    items = [data] if isinstance(data, str) else data
    known = [t for t in items if isinstance(t, str) and t in PROJECT_TYPE_IDS] if isinstance(items, list) else []
    return list(dict.fromkeys(known)) or list(DEFAULT_TYPES)


def dump_stored(types: Sequence[str]) -> str:
    return json.dumps(types)


def has_type(value: object, type_id: str) -> bool:
    """True when a project has the type. Takes a list, one id or the stored text: use this, never `== "mobile"`."""
    if isinstance(value, (list, tuple)):
        return type_id in value
    return type_id in parse_stored(value if isinstance(value, str) else None)


# Settings a type can set, and which value is stricter when two types set the same one. The one place that
# says what "stricter" means: a higher bound, a lower limit, or true for a required gate.
# Not wired in yet; used when the mobile gate lands.
STRICTER: dict[str, Callable[[Any, Any], Any]] = {
    "mobile_required": lambda a, b: bool(a) or bool(b),  # a required check or gate stays required
    "max_task_hours": min,  # a lower limit
    "overhead_pm": max,  # a higher bound
    "overhead_qa": max,
    "overhead_risk": max,
}

# What each type sets (only the settings it cares about). The question bank is not here: it is the union.
# Not wired in yet; used when the mobile gate lands.
TYPE_RULES: dict[str, dict[str, Any]] = {
    "mobile": {"mobile_required": True},
}


def combine_rules(types: list[str], rules: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """The settings of several types together: every setting any of them sets, the stricter value where two differ.
    Not wired in yet; used when the mobile gate lands."""
    table = TYPE_RULES if rules is None else rules
    out: dict[str, Any] = {}
    for t in types:
        for key, value in table.get(t, {}).items():
            out[key] = STRICTER[key](out[key], value) if key in out else value
    return out
