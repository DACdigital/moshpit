"""The four project seats (label, po, tech_lead, delivery) read from `seats` in integrations.yaml.

Not to be mixed with seat.py, the Claude seat (who pays for model usage). A project seat is who decides.
The section lives outside the project repo on purpose, like `auth`: agents can change repo files through merged
work. It is read at use time and fails closed: a bad section raises ConfigError, the project shows
`config_error` and starts no runs."""

import os
import sqlite3
from collections.abc import Collection
from pathlib import Path

from moshpit.integrations import config
from moshpit.integrations.config import ConfigError
from moshpit.privacy import NEUTRAL, neutral_actor

SEATS = ("label", "po", "tech_lead", "delivery")
ALLOWED = {
    "label": ("human", "external"),
    "po": ("human",),
    "tech_lead": ("agent", "human"),
    "delivery": ("moshpit",),
}
DEFAULT_TECH_LEAD_ROLE = "lead"  # fixed: never read from the repo's gates.yaml
MAX_NAME = 80
_FIELDS = {"human": ("name",), "external": ("name",), "agent": ("role",), "moshpit": ()}


def holder(kind: str | None = None, name: str | None = None, role: str | None = None, source: str = "default") -> dict:
    return {"kind": kind, "name": name, "role": role, "source": source}


def defaults(actor: str | None = None) -> dict:
    """The four seats with no configuration. `actor` is the human running moshpit (MOSHPIT_ACTOR)."""
    who = actor if actor is not None else neutral_actor(os.environ.get("MOSHPIT_ACTOR"))
    return {"label": holder(), "po": holder("human", who or NEUTRAL),
            "tech_lead": holder("agent", role=DEFAULT_TECH_LEAD_ROLE), "delivery": holder("moshpit")}


def _parse(where: str, seat: str, raw: object, roles: Collection[str]) -> dict:
    at = f"{where}.{seat}"
    if not isinstance(raw, dict):
        raise ConfigError(f"{at} must be a mapping such as {{kind: human, name: ...}}, not {type(raw).__name__}")
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _FIELDS:
        raise ConfigError(f"{at}.kind must be one of {', '.join(_FIELDS)}")
    if kind not in ALLOWED[seat]:
        raise ConfigError(f"{at}.kind '{kind}' is not allowed for this seat (allowed: {', '.join(ALLOWED[seat])})")
    unknown = sorted(str(k) for k in raw if k != "kind" and k not in _FIELDS[kind])
    if unknown:
        raise ConfigError(f"{at} has unknown keys for kind '{kind}': {', '.join(unknown)}")
    if kind == "moshpit":
        return holder("moshpit", source="configured")
    if kind == "agent":
        role = raw.get("role")
        if not isinstance(role, str) or not role:
            raise ConfigError(f"{at}.role must name a role of the project")
        if role not in roles:
            raise ConfigError(f"{at}.role names a role that does not exist in the project")
        return holder("agent", role=role, source="configured")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(f"{at}.name must be a non-empty text")
    if len(name.strip()) > MAX_NAME:
        raise ConfigError(f"{at}.name must be at most {MAX_NAME} characters")
    return holder(kind, name.strip(), source="configured")


def project_owner(data_dir: Path | str | None, project_id: str) -> str | None:
    """The name in the `label` seat, None when none is set. Needs no roles, so it also answers for a project that
    is not in the database yet. Raises ConfigError for a bad section."""
    proj = config.project_strict(data_dir, project_id)
    raw = proj.get("seats") if proj else None
    where = f"{config.FILE}: {project_id}.seats"
    if raw is not None and not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a mapping of seats, not {type(raw).__name__}")
    if not raw or raw.get("label") is None:
        return None
    return _parse(where, "label", raw["label"], ())["name"]


def resolve(data_dir: Path | str | None, project_id: str, roles: Collection[str], lead_role: str | None,
            actor: str | None = None) -> dict:
    """The four seats of the project: configured holders, defaults for the rest. Raises ConfigError for a bad
    section or when the agent holding tech_lead differs from `lead_role`. Messages never echo a value."""
    proj = config.project_strict(data_dir, project_id)
    raw = proj.get("seats") if proj else None
    where = f"{config.FILE}: {project_id}.seats"
    if raw is not None and not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a mapping of seats, not {type(raw).__name__}")
    raw = raw or {}
    unknown = sorted(str(k) for k in raw if k not in SEATS)
    if unknown:
        raise ConfigError(f"{where} has unknown seats: {', '.join(unknown)} (allowed: {', '.join(SEATS)})")
    out = defaults(actor)
    for seat in SEATS:
        if raw.get(seat) is not None:
            out[seat] = _parse(where, seat, raw[seat], roles)
    lead = out["tech_lead"]
    if lead["kind"] == "agent" and lead_role is not None and lead["role"] != lead_role:
        raise ConfigError("tech_lead seat and lead_role disagree: set seats.tech_lead in integrations.yaml")
    return out


def for_project(conn: sqlite3.Connection, data_dir: Path | str | None, project_id: str, actor: str | None = None) -> dict:
    """`resolve` for a project in the database. An unknown project gives the defaults."""
    row = conn.execute("SELECT lead_role FROM project WHERE id = ?", (project_id,)).fetchone()
    if row is None:
        return defaults(actor)
    roles = {r[0] for r in conn.execute("SELECT id FROM role WHERE project_id = ?", (project_id,))}
    return resolve(data_dir, project_id, roles, row[0], actor)


def view(conn: sqlite3.Connection, data_dir: Path | str | None, project_id: str) -> dict:
    """The seats for the API: always the four keys. `data_dir` is the run manager's, so the display and the start
    check read the same file. A broken section shows the defaults here; the problem itself is the project's
    `config_error`, and no run starts while it stands."""
    try:
        return for_project(conn, data_dir, project_id)
    except ConfigError:
        return defaults()
