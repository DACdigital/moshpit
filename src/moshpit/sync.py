"""Sync a loaded .moshpit/ definition into the database cache."""

import sqlite3
from pathlib import Path

from moshpit import audit
from moshpit.db import dumps, new_uid, now
from moshpit.flow.gitio import REPO_LOCK, git
from moshpit.loader import Definition, load_definition
from moshpit.safe_read import ReadError, read_text_safe
from moshpit.template import head_commit


class ProjectExists(Exception):
    pass


GATES_FILE = ".moshpit/gates.yaml"
UNCOMMITTED_NOTE = "gates.yaml has uncommitted changes; they are not used."


def committed_gates(repo: Path, main_branch: str) -> str | None:
    """gates.yaml as committed at the head of main, or None if main has no commit of it. The lead and the phase
    roles work in this checkout, so the working tree is not trusted. Read-only; REPO_LOCK keeps it clear of a
    commit or merge in progress. No database lock is held here."""
    try:
        with REPO_LOCK:
            r = git(repo, "show", f"{main_branch}:{GATES_FILE}", check=False)
    except UnicodeDecodeError:
        return None
    return r.stdout if r.returncode == 0 else None


def _working_gates(repo: Path) -> str | None:
    try:
        return read_text_safe(repo / GATES_FILE)
    except ReadError:
        return None


def sync_project(conn: sqlite3.Connection, repo_path: Path | str, actor_id: str = "local",
                 definition: Definition | None = None) -> str:
    """Create or refresh the project rows from files. Raises LoadError and changes nothing on bad files.

    Runtime state (phase status, agent runtime columns, project counters) is kept.
    """
    repo = Path(repo_path).resolve()
    committed: list[str | None] = []  # the git read happens here, before this connection writes anything

    def gates_source(main_branch: str) -> str | None:
        committed.append(committed_gates(repo, main_branch))
        return committed[-1]

    d = definition or load_definition(repo, gates_source)
    p = d.project
    ts = now()
    commit = head_commit(repo)
    uncommitted = bool(committed and committed[0] is not None and _working_gates(repo) != committed[0])
    row = conn.execute("SELECT repo_path, gates_uncommitted FROM project WHERE id = ?", (p.id,)).fetchone()
    created = row is None
    if row and Path(row["repo_path"]) != repo:
        raise ProjectExists(f"project '{p.id}' already exists for {row['repo_path']}")
    cap = d.gates.gates["budget"].cap if "budget" in d.gates.gates else None
    values = (p.name, str(repo), p.main_branch, p.worktree_dir, p.setup_command, p.test_command, d.gates.default,
              p.limits.max_parallel_agents, p.limits.queue_at, p.limits.share, d.gates.autonomy, d.gates.lead_role,
              dumps(cap) if cap else None, None if p.sandbox_hosts is None else dumps(p.sandbox_hosts), commit)
    if created:
        conn.execute(
            "INSERT INTO project (name, repo_path, main_branch, worktree_dir, setup_command, test_command,"
            " default_gate_mode, max_parallel_agents, queue_at, share, autonomy, lead_role, budget_cap,"
            " sandbox_hosts, synced_commit, id, uid, created_at, current_phase)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*values, p.id, new_uid(), ts, p.current_phase or p.phases[0].id),
        )
    else:
        conn.execute(
            "UPDATE project SET name=?, repo_path=?, main_branch=?, worktree_dir=?, setup_command=?, test_command=?,"
            " default_gate_mode=?, max_parallel_agents=?, queue_at=?, share=?, autonomy=?, lead_role=?,"
            " budget_cap=?, sandbox_hosts=?, synced_commit=? WHERE id=?",
            (*values, p.id),
        )
    _sync_phases(conn, d, ts, created)
    conn.execute("INSERT INTO discovery (project_id, project_type, updated_at) VALUES (?,?,?) "
                 "ON CONFLICT(project_id) DO UPDATE SET project_type = excluded.project_type",
                 (p.id, p.discovery.type if p.discovery else "generic", ts))
    _sync_roles(conn, d, ts)
    conn.execute("DELETE FROM rule_set WHERE project_id = ?", (p.id,))
    for rid, body in d.rule_sets.items():
        conn.execute("INSERT INTO rule_set (project_id, id, uid, body, created_at) VALUES (?,?,?,?,?)",
                     (p.id, rid, new_uid(), body, ts))
    conn.execute("DELETE FROM gate_rule WHERE project_id = ?", (p.id,))
    for g in d.gate_rules:
        conn.execute(
            "INSERT INTO gate_rule (project_id, uid, gate, role_id, action_pattern, mode, reviewer_role,"
            " level, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (p.id, new_uid(), g["gate"], g["role_id"], g["action_pattern"], g["mode"],
             g["reviewer_role"], g["level"], ts),
        )
    _sync_agents(conn, d, ts)
    if uncommitted != bool(row and row["gates_uncommitted"]):  # one audit row per change of state
        conn.execute("UPDATE project SET gates_uncommitted = ? WHERE id = ?", (int(uncommitted), p.id))
        if uncommitted:
            audit.record(conn, p.id, "gates uncommitted", "project", p.id,
                         {"file": GATES_FILE, "note": UNCOMMITTED_NOTE}, actor_id=actor_id)
    audit.record(conn, p.id, "created project" if created else "synced project definition",
                 "project", p.id, {"commit": commit}, actor_id=actor_id)
    conn.commit()
    return p.id


def _sync_phases(conn, d: Definition, ts: str, created: bool) -> None:
    pid = d.project.id
    current = d.project.current_phase or d.project.phases[0].id
    keep = [ph.id for ph in d.project.phases]
    conn.execute(f"DELETE FROM phase WHERE project_id = ? AND id NOT IN ({','.join('?' * len(keep))})",
                 (pid, *keep))
    for i, ph in enumerate(d.project.phases):
        fields = (ph.name, i, dumps(ph.roles), dumps(ph.outputs), ph.exit_gate)
        status = "active" if created and ph.id == current else "pending"
        conn.execute(
            "INSERT INTO phase (name, position, roles, outputs, exit_gate, project_id, id, uid, status,"
            " started_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(project_id, id) DO UPDATE SET name=excluded.name, position=excluded.position,"
            " roles=excluded.roles, outputs=excluded.outputs, exit_gate=excluded.exit_gate",
            (*fields, pid, ph.id, new_uid(), status, ts if status == "active" else None, ts),
        )


def _sync_roles(conn, d: Definition, ts: str) -> None:
    pid = d.project.id
    conn.execute("DELETE FROM role WHERE project_id = ?", (pid,))
    for r in d.roles.values():
        conn.execute(
            "INSERT INTO role (project_id, id, uid, name, label, band_name, status, created_by,"
            " avatar_family, worker, model, purpose, mode, tools, mcp_servers, eval_command, budget, rule_sets,"
            " context, gates, prompt, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, r.id, new_uid(), r.name, r.label, r.band_name, r.status, r.created_by,
             dumps(r.avatar_family.model_dump(exclude_none=True)), r.worker, r.model, r.purpose, r.mode,
             dumps(r.tools.model_dump()), dumps(r.mcp_servers), r.eval_command, dumps(r.budget.model_dump(exclude_none=True)),
             dumps(r.rule_sets), dumps(r.context.model_dump()),
             dumps({k: v.model_dump(exclude_none=True) for k, v in r.gates.items()}), r.prompt, ts),
        )


def _sync_agents(conn, d: Definition, ts: str) -> None:
    pid = d.project.id
    keep = list(d.agents)
    conn.execute(f"DELETE FROM agent WHERE project_id = ? AND id NOT IN ({','.join('?' * len(keep))})",
                 (pid, *keep))
    for a in d.agents.values():
        conn.execute(
            "INSERT INTO agent (project_id, id, uid, role_id, stage_name, def_status, created_by, setup,"
            " avatar, prompt_additions, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(project_id, id) DO UPDATE SET role_id=excluded.role_id,"
            " stage_name=excluded.stage_name, def_status=excluded.def_status,"
            " created_by=excluded.created_by, setup=excluded.setup, avatar=excluded.avatar,"
            " prompt_additions=excluded.prompt_additions",
            (pid, a.id, new_uid(), a.role, a.stage_name, a.status, a.created_by,
             dumps(a.setup.model_dump(exclude_none=True)), dumps(a.avatar), a.prompt_additions, ts),
        )
    n = max((int(a[2:]) for a in d.agents), default=0)
    conn.execute("INSERT INTO counter (project_id, name, value) VALUES (?, 'agent', ?) "
                 "ON CONFLICT(project_id, name) DO UPDATE SET value = MAX(value, excluded.value)", (pid, n))
