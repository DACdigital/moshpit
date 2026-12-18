"""Lead handoff: when to restart the lead in a fresh session, and the file the fresh session starts from.

Everything here is a plain function of its inputs. The file is built from the database, not written by the
model; only an optional notes section comes from the lead, cut to NOTES_WORDS. See docs/m5/lead-handoff.md."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

import yaml

from moshpit import db
from moshpit.integrations.config import FILE, ConfigError

KEY = "lead_handoff"
NOTES_WORDS = 200
TASK_LIMIT = 30
DECISION_LIMIT = 5
OPEN_AGENT = ("starting", "running", "waiting", "paused", "stuck")
KNOWN = {"enabled", "model", "merged_tasks", "context_tokens", "min_age_s"}


@dataclass(frozen=True)
class HandoffConfig:
    enabled: bool = True
    model: str = "sonnet"
    merged_tasks: int = 3
    context_tokens: int = 100_000
    min_age_s: int = 300


def read_config(data_dir: Path | str | None, project_id: str) -> HandoffConfig:
    """The `lead_handoff` section of <data dir>/integrations.yaml for the project. A missing file, project or
    section gives the defaults. An unreadable file or a bad value raises ConfigError: the caller skips the handoff."""
    if not data_dir or not (path := Path(data_dir) / FILE).exists():
        return HandoffConfig()
    try:
        doc = yaml.safe_load(path.read_text())
    except Exception as e:
        raise ConfigError(f"{FILE} cannot be read: {type(e).__name__}: {e}") from e
    proj = doc.get(project_id) if isinstance(doc, dict) else None
    val = proj.get(KEY) if isinstance(proj, dict) else None
    if val is None:
        return HandoffConfig()
    where = f"{FILE}: {project_id}.{KEY}"
    if not isinstance(val, dict):
        raise ConfigError(f"{where} must be a mapping, not {type(val).__name__}")
    if unknown := sorted(str(k) for k in val if k not in KNOWN):
        raise ConfigError(f"{where} has unknown keys: {', '.join(unknown)}")
    d = HandoffConfig()
    enabled, model = val.get("enabled", d.enabled), val.get("model", d.model)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{where}.enabled must be true or false, not {enabled!r}")
    if not isinstance(model, str) or not model.strip():
        raise ConfigError(f"{where}.model must be a model name such as sonnet")
    nums = {}
    for k, low in (("merged_tasks", 1), ("context_tokens", 1), ("min_age_s", 0)):
        n = val.get(k, getattr(d, k))
        if isinstance(n, bool) or not isinstance(n, int) or n < low:
            raise ConfigError(f"{where}.{k} must be a whole number of at least {low}, not {n!r}")
        nums[k] = n
    return HandoffConfig(enabled, model.strip(), **nums)


def check_trigger(cfg: HandoffConfig, *, merged: int, phase_start: str | None, phase_now: str | None,
                  context_tokens: int | None, age_s: float) -> str | None:
    """The reason to hand the lead over now, or None. Needs `min_age_s` of session age so a restart cannot loop."""
    if not cfg.enabled or age_s < cfg.min_age_s:
        return None
    if merged >= cfg.merged_tasks:
        return "merged_tasks"
    if phase_now != phase_start:
        return "phase_change"
    if context_tokens is not None and context_tokens >= cfg.context_tokens:
        return "context_size"
    return None


def cap_words(text: str, limit: int = NOTES_WORDS) -> str:
    words = text.split()
    return text.strip() if len(words) <= limit else " ".join(words[:limit]) + " [cut]"


def build_handoff(conn: sqlite3.Connection, project_id: str, *, reason: str, notes: str | None = None) -> str:
    """The handoff file for the fresh lead. The project digest (approvals, counts, recent decisions) is added by
    the lead prompt, so this file holds what the digest lacks: workers, task owners, next steps, pointers."""
    out = ["# Lead handoff", f"As of {db.now()}. Reason: {reason}.", "",
           "You are a fresh session. This file and the digest are your whole brief. Read more only when needed."]

    agents = conn.execute(
        f"SELECT id, stage_name, status, step, task_id FROM agent WHERE project_id = ? AND task_id IS NOT NULL"
        f" AND status IN ({','.join('?' * len(OPEN_AGENT))}) ORDER BY id", (project_id, *OPEN_AGENT)).fetchall()
    out += ["", "## Workers"]
    out += [f"- {a['id']} ({a['stage_name']}) {a['status']} on {a['task_id']}" + (f": {a['step']}" if a["step"] else "")
            for a in agents] or ["- none running"]

    tasks = conn.execute(
        "SELECT id, title, status, agent_id, branch FROM task WHERE project_id = ?"
        " AND status NOT IN ('done','cancelled') ORDER BY rowid LIMIT ?", (project_id, TASK_LIMIT)).fetchall()
    out += ["", "## Open tasks"]
    for t in tasks:
        last = conn.execute("SELECT action FROM audit_event WHERE project_id = ? AND object_type = 'task'"
                            " AND object_id = ? ORDER BY id DESC LIMIT 1", (project_id, t["id"])).fetchone()
        out.append(f"- {t['id']} [{t['status']}] {t['title']} (branch {t['branch']}"
                   + (f", agent {t['agent_id']}" if t["agent_id"] else "")
                   + (f", last: {last['action']}" if last else "") + ")")
    if not tasks:
        out.append("- none")

    steps = [f"Decide approval {a['id']}." for a in conn.execute(
        "SELECT id FROM approval WHERE project_id = ? AND status = 'open' AND mode = 'lead' ORDER BY rowid",
        (project_id,))]
    for t in tasks:
        if t["status"] == "stuck":
            steps.append(f"{t['id']} is stuck: find out why, then unblock or escalate.")
        elif t["status"] == "review":
            steps.append(f"{t['id']} is in review: check the review result, then merge or send it back.")
        elif t["status"] == "ready" and not t["agent_id"]:
            steps.append(f"{t['id']} is ready: start it when a slot is free.")
    out += ["", "## Next steps"] + [f"- {s}" for s in steps or ["Nothing is waiting. Check the workers, then wait."]]

    decided = conn.execute(
        "SELECT id, status, decider_kind FROM approval WHERE project_id = ? AND decided_by IS NOT NULL"
        " AND decider_kind IN ('lead','human') ORDER BY rowid DESC LIMIT ?", (project_id, DECISION_LIMIT)).fetchall()
    out += ["", "## Decisions", "Product decisions: .moshpit/decisions.md in the project repo (newest first).",
            "Last approvals decided: " + (", ".join(f"{a['id']} ({a['status']}, {a['decider_kind']})" for a in decided)
                                          or "none") + ". Details: moshpit audit log."]
    if notes and notes.strip():
        out += ["", "## Notes from the previous session", cap_words(notes)]
    return "\n".join(out) + "\n"
