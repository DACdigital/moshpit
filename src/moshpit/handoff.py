"""Lead handoff: when to restart the lead in a fresh session, and the file the fresh session starts from.

Everything here is a plain function of its inputs. The file is built from the database, not written by the
model; only an optional notes section comes from the lead, cut to NOTES_WORDS. See docs/m5/lead-handoff.md."""

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from moshpit import audit, db, models
from moshpit.gates import routing
from moshpit.integrations.config import FILE, ConfigError, parse
from moshpit.privacy import scrub_paths
from moshpit.safe_read import ReadError, read_text_safe

KEY = "lead_handoff"
NOTES_WORDS = 200
TASK_LIMIT = 30
WORKER_LIMIT = 15
APPROVAL_LIMIT = 10
STEP_LIMIT = 15
DECISION_LIMIT = 5
LINE_CHARS = 200
TEXT_CHARS = 12_000
MIN_AGE_FLOOR_S = 300  # a restart can never loop faster than this, whatever the setting says
MAX_PER_HOUR = 3
FAIL_BACKOFF_S = 600.0
SEAT_MODELS = ("haiku", "sonnet", "opus")
OPEN_AGENT = ("starting", "running", "waiting", "paused", "stuck")
KNOWN = {"enabled", "model", "merged_tasks", "context_tokens", "min_age_s"}


@dataclass(frozen=True)
class HandoffConfig:
    enabled: bool = True
    model: str = "sonnet"
    merged_tasks: int = 3
    context_tokens: int = 100_000
    min_age_s: int = MIN_AGE_FLOOR_S
    min_age_set: int | None = None  # the configured value when it was below the floor and got raised


def read_config(data_dir: Path | str | None, project_id: str) -> HandoffConfig:
    """The `lead_handoff` section of <data dir>/integrations.yaml for the project. A missing file, project or
    section gives the defaults. An unreadable file or a bad value raises ConfigError: the caller skips the handoff."""
    if not data_dir or not (path := Path(data_dir) / FILE).exists():
        return HandoffConfig()
    try:
        text = read_text_safe(path)
    except ReadError as e:
        raise ConfigError(str(e)) from None
    except Exception as e:
        raise ConfigError(f"{FILE} cannot be read: {type(e).__name__}") from e
    doc = parse(text)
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
        raise ConfigError(f"{where}.enabled must be true or false")
    if not isinstance(model, str) or not model.strip():
        raise ConfigError(f"{where}.model must be a model name such as sonnet")
    nums = {}
    for k, low in (("merged_tasks", 1), ("context_tokens", 1), ("min_age_s", 0)):
        n = val.get(k, getattr(d, k))
        if isinstance(n, bool) or not isinstance(n, int) or n < low:
            raise ConfigError(f"{where}.{k} must be a whole number of at least {low}")
        nums[k] = n
    set_age = nums["min_age_s"]
    nums["min_age_s"] = max(set_age, MIN_AGE_FLOOR_S)
    return HandoffConfig(enabled, model.strip(), **nums, min_age_set=set_age if set_age < MIN_AGE_FLOOR_S else None)


def model_error(model: str, role_id: str, data_dir: Path | str | None, project_id: str, *,
                chosen: bool = False) -> str | None:
    """None when `model` can start a run: a seat model name or a local model that exists and fits; else the reason.
    `chosen`: the agent's own model, which may be any seat name a run start takes."""
    if models.parse(model) or model.startswith(models.PREFIX):
        return models.check(model, role_id, models.endpoints(data_dir, project_id))
    return None if chosen or model in SEAT_MODELS else f"'{model}' is not a known model; use haiku, sonnet, opus or local:<endpoint>/<model>"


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

    def listed(rows: list, limit: int, line, what: str) -> list[str]:
        shown = [f"- {clip(line(r))}" for r in rows[:limit]]
        return shown + ([f"- {len(rows) - limit} more {what} not shown. Ask moshpit for the full list."]
                        if len(rows) > limit else [])

    agents = conn.execute(
        f"SELECT id, stage_name, status, step, task_id FROM agent WHERE project_id = ? AND task_id IS NOT NULL"
        f" AND status IN ({','.join('?' * len(OPEN_AGENT))}) ORDER BY id", (project_id, *OPEN_AGENT)).fetchall()
    out += ["", "## Workers"]
    out += listed(agents, WORKER_LIMIT, lambda a: f"{a['id']} ({a['stage_name']}) {a['status']} on {a['task_id']}"
                  + (f": {a['step']}" if a["step"] else ""), "workers") or ["- none running"]

    tasks = conn.execute(
        "SELECT id, title, status, agent_id, branch FROM task WHERE project_id = ?"
        " AND status NOT IN ('done','cancelled') ORDER BY rowid", (project_id,)).fetchall()
    last_action = {}
    for t in tasks[:TASK_LIMIT]:
        last = conn.execute("SELECT action FROM audit_event WHERE project_id = ? AND object_type = 'task'"
                            " AND object_id = ? ORDER BY id DESC LIMIT 1", (project_id, t["id"])).fetchone()
        last_action[t["id"]] = last["action"] if last else None
    out += ["", "## Open tasks"]
    out += listed(tasks, TASK_LIMIT, lambda t: f"{t['id']} [{t['status']}] {t['title']} (branch {t['branch']}"
                  + (f", agent {t['agent_id']}" if t["agent_id"] else "")
                  + (f", last: {last_action[t['id']]}" if last_action[t["id"]] else "") + ")", "open tasks") or ["- none"]

    steps = [f"Settle approval {a['id']} with {routing.lead_tool(a['gate'], json.loads(a['payload'] or '{}'))}."
             for a in conn.execute(
        "SELECT id, gate, payload FROM approval WHERE project_id = ? AND status = 'open' AND mode = 'lead' ORDER BY rowid",
        (project_id,))]
    n_approvals = len(steps)
    steps = steps[:APPROVAL_LIMIT]
    for t in tasks[:TASK_LIMIT]:
        if t["status"] == "stuck":
            steps.append(f"{t['id']} is stuck: find out why, then unblock or escalate.")
        elif t["status"] == "review":
            steps.append(f"{t['id']} is in review: check the review result, then merge or send it back.")
        elif t["status"] == "ready" and not t["agent_id"]:
            steps.append(f"{t['id']} is ready: start it when a slot is free.")
    out += ["", "## Next steps"]
    out += [f"- {clip(s)}" for s in steps[:STEP_LIMIT]] or ["- Nothing is waiting. Check the workers, then wait."]
    if n_approvals > APPROVAL_LIMIT:
        out.append(f"- {n_approvals - APPROVAL_LIMIT} more approvals waiting for you are not shown. See the digest.")
    if len(steps) > STEP_LIMIT:
        out.append(f"- {len(steps) - STEP_LIMIT} more next steps not shown.")

    decided = conn.execute(
        "SELECT id, status, decider_kind, decided_by, payload FROM approval WHERE project_id = ? AND decided_by IS NOT NULL"
        " AND decider_kind IN ('lead','human') ORDER BY rowid DESC LIMIT ?", (project_id, DECISION_LIMIT)).fetchall()
    out += ["", "## Decisions", "Product decisions: .moshpit/decisions.md in the project repo (newest first).",
            "Last approvals decided: " + (", ".join(f"{a['id']} ({a['status']}, {_decider(dict(a))})" for a in decided)
                                          or "none") + ". Details: moshpit audit log."]
    body = scrub_paths("\n".join(out))
    if len(body) > TEXT_CHARS:
        body = body[:TEXT_CHARS].rsplit("\n", 1)[0] + "\n- [cut: the file is too long. Ask moshpit for the rest.]"
    if notes and notes.strip():
        body += "\n\n## Notes from the previous session\n" + scrub_paths(cap_words(notes))
    return body + "\n"


def _decider(approval: dict) -> str:
    """A gate that a recorded decision covers is stored as the lead's; the lead never saw it."""
    kind, by = audit.decider_of(approval)
    return f"moshpit (covered by {by})" if kind == "auto" else str(kind)


def clip(line: str, limit: int = LINE_CHARS) -> str:
    line = " ".join(line.split())
    return line if len(line) <= limit else line[:limit - 1] + "…"
