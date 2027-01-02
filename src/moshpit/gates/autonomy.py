"""Autonomy switch: supervised or autonomous, audited, written to gates.yaml and committed."""

import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

from moshpit import audit, db
from moshpit.gates import approvals
from moshpit.flow.gitio import REPO_LOCK, identity_args
from moshpit.gates.errors import GateError
from moshpit.gitsafe import host_env, no_programs
from moshpit.loader import LoadError
from moshpit.sync import committed_gates

MODES = ("supervised", "autonomous")


def _run(repo: Path, *args: str, env: dict | None = None, stdin: str | None = None) -> str:
    return subprocess.run(["git", "-C", str(repo), *no_programs(repo), *args], check=True, capture_output=True, text=True,
                          input=stdin, env=env or host_env(repo)).stdout.strip()


MAX_GATES_BYTES = 1 << 20


def _follow_in_working_tree(repo: Path, rel: str, old_blob: str, new: str) -> None:
    """Write `new` over the checkout's gates.yaml, only when the file there is byte-equal to the old committed
    blob (nobody edited it). The file is opened without following a symlink and must be a regular file under the
    size cap. The write is a temp file in the same directory and a rename, so it is whole or absent. Any other
    state, or any error, leaves the file as it is: sync then reports it honestly."""
    path = Path(rel)
    tmp_name = f".{path.name}.{os.getpid()}.tmp"
    dir_fd = None
    try:
        r = subprocess.run(["git", "-C", str(repo), *no_programs(repo), "cat-file", "blob", old_blob], capture_output=True,
                           env=host_env(repo))
        if r.returncode != 0:
            return
        dir_fd = os.open(repo / path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_GATES_BYTES:
                return
            with os.fdopen(fd, "rb", closefd=False) as f:
                current = f.read(MAX_GATES_BYTES + 1)
        finally:
            os.close(fd)
        if current != r.stdout:
            return
        out = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, stat.S_IMODE(st.st_mode),
                      dir_fd=dir_fd)
        try:
            with os.fdopen(out, "wb") as f:
                f.write(new.encode())
            os.rename(tmp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
    except OSError:
        return
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


def _commit_gates_file(repo: Path, main_branch: str, autonomy: str) -> str | None:
    """Commit a gates.yaml that differs from the one on main in the `autonomy:` line only. Returns the new
    commit, or None when it could not be made.

    The new text is built from the file committed on main, or from an empty file when main has none. The working
    tree is never a source of the new text: the agent writes there, and what it wrote must not become a rule
    because the human flipped autonomy. The commit is made with a temporary index (blob, tree, commit, then a guarded ref update),
    so no edit or staged file of the agent can enter it. When HEAD is main, the checkout follows the flip: its index
    entry moves to the new blob only when it still matched main, and the working-tree file is rewritten only when it
    is byte-equal to the old committed blob (see _follow_in_working_tree). An edited, staged, symlinked or unreadable
    file stays as it is: sync reports it as uncommitted and does not use it."""
    rel = ".moshpit/gates.yaml"
    ref = f"refs/heads/{main_branch}"
    try:
        with REPO_LOCK:
            if not main_branch or main_branch.startswith("-"):
                return None
            parent = _run(repo, "show-ref", "--verify", "--hash", ref)
            text = committed_gates(repo, main_branch) or ""
            new, n = re.subn(r"^autonomy:.*$", f"autonomy: {autonomy}", text, count=1, flags=re.M)
            if not n:
                new = f"autonomy: {autonomy}\n{text}"
            blob = _run(repo, "hash-object", "-w", "--stdin", stdin=new)
            with tempfile.TemporaryDirectory() as tmp:
                env = host_env(repo) | {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
                _run(repo, "read-tree", parent, env=env)
                _run(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{rel}", env=env)
                tree = _run(repo, "write-tree", env=env)
            commit = _run(repo, *identity_args(repo), "commit-tree", tree, "-p", parent,
                          "-m", f"moshpit: set autonomy to {autonomy}")
            _run(repo, "update-ref", ref, commit, parent)  # fails if main moved meanwhile
            try:
                on_main = _run(repo, "symbolic-ref", "-q", "HEAD") == ref
            except subprocess.CalledProcessError:
                on_main = False
            if on_main:
                old = subprocess.run(["git", "-C", str(repo), *no_programs(repo), "rev-parse", "-q", "--verify", f"{parent}:{rel}"],
                                     capture_output=True, text=True, env=host_env(repo)).stdout.strip()
                staged = _run(repo, "ls-files", "-s", "--", rel).split()
                if (staged[1] if staged else "") == old:  # not staged by anyone else
                    _run(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{rel}")
                if old:
                    _follow_in_working_tree(repo, rel, old, new)
            return commit
    except (OSError, LoadError, subprocess.CalledProcessError):
        return None


def _gate_payload(conn, project_id: str, aid: str) -> tuple[str, dict]:
    a = approvals.get(conn, project_id, aid)
    return a["gate"], a["payload"]


def set_autonomy(conn, bus, project_id: str, autonomy: str, *, actor_id: str) -> dict:
    if autonomy not in MODES:
        raise GateError(422, "UNKNOWN_AUTONOMY", f"autonomy must be one of {', '.join(MODES)}")
    p = conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()
    if not p:
        raise GateError(404, "PROJECT_NOT_FOUND", f"project '{project_id}' not found")
    previous = p["autonomy"]
    if previous == autonomy:
        return {"autonomy": autonomy, "changed": False, "committed": False, "returned_to_human": [],
                "moved_to_lead": []}
    commit = _commit_gates_file(Path(p["repo_path"]), p["main_branch"], autonomy)
    conn.execute("UPDATE project SET autonomy = ?, synced_commit = COALESCE(?, synced_commit) WHERE id = ?",
                 (autonomy, commit, project_id))
    returned: list[str] = []
    if autonomy == "supervised":
        # Open decisions that only went to the lead because of autonomy go back to the human inbox.
        rows = conn.execute("SELECT id, gate, configured_mode, payload FROM approval WHERE project_id = ? AND status ="
                            " 'open' AND mode = 'lead'", (project_id,)).fetchall()
        keys = ("lead_may", *approvals.LEAD_WHEN_AUTONOMOUS)  # a merge with one of these is the lead's by autonomy only
        returned = [r["id"] for r in rows if r["configured_mode"] != "lead" or r["gate"] == "merge"
                    and any(json.loads(r["payload"] or "{}").get(k) for k in keys)]
        for aid in returned:
            conn.execute("UPDATE approval SET mode = 'human' WHERE project_id = ? AND id = ?", (project_id, aid))
            audit.record(conn, project_id, "returned approval to human", "approval", aid,
                         {"reason": "autonomy set to supervised"}, actor_type="moshpit", actor_id="moshpit")
    moved: list[str] = []
    if autonomy == "autonomous":
        # Nothing waits for a human now: open human decisions go to the lead, except the lead's own
        # requests (it cannot approve itself). Those stay with the human.
        lead_role = p["lead_role"]
        rows = conn.execute(
            "SELECT a.id FROM approval a LEFT JOIN agent g ON g.project_id = a.project_id AND g.id = a.agent_id"
            " WHERE a.project_id = ? AND a.status = 'open' AND a.mode = 'human'"
            " AND (g.role_id IS NULL OR g.role_id != ?) AND NOT (a.gate = 'merge' AND EXISTS (SELECT 1 FROM task t"
            " WHERE t.project_id = a.project_id AND t.id = a.task_id AND t.role_id = ?))",
            (project_id, lead_role, lead_role)).fetchall()
        moved = [r["id"] for r in rows
                 if not approvals.human_only(*_gate_payload(conn, project_id, r["id"]), autonomous=True)]
        for aid in moved:
            # The wait for the lead's answer starts now, the row is not escalated already, and the reason the human was
            # needed is dropped: a question that went to the human and comes back to the lead is the lead's again, it can
            # be escalated again, and no screen may tell the human the lead missed a timeout it has not missed yet.
            payload = dict(approvals.get(conn, project_id, aid)["payload"])
            payload.pop("human_reason", None)
            payload.pop("plain", None)  # and the lead writes the question for the person again if it passes it on
            conn.execute("UPDATE approval SET mode = 'lead', lead_at = ?, escalated = 0, payload = ?"
                         " WHERE project_id = ? AND id = ?", (db.now(), db.dumps(payload), project_id, aid))
            audit.record(conn, project_id, "moved approval to lead", "approval", aid,
                         {"reason": "autonomy set to autonomous"}, actor_type="moshpit", actor_id="moshpit")
    audit.record(conn, project_id, "changed autonomy", "project", project_id,
                 {"from": previous, "to": autonomy, "commit": commit, "returned_to_human": returned,
                  "moved_to_lead": moved}, actor_id=actor_id)
    conn.commit()
    if bus:
        bus.publish({"project_id": project_id, "run_id": None, "kind": "project", "autonomy": autonomy})
        for aid in moved:  # the lead agent listens for these
            approvals._publish(bus, "moved", approvals.get(conn, project_id, aid))
    return {"autonomy": autonomy, "changed": True, "committed": commit is not None,
            "returned_to_human": returned, "moved_to_lead": moved}


def set_mcp_can_decide(conn, project_id: str, allowed: bool, *, actor_id: str) -> dict:
    """Let outside agents (the control MCP) decide approvals of this project. Off by default.
    Only the REST API and the UI call this; there is no MCP tool for it."""
    if not conn.execute("SELECT 1 FROM project WHERE id = ?", (project_id,)).fetchone():
        raise GateError(404, "PROJECT_NOT_FOUND", f"project '{project_id}' not found")
    conn.execute("UPDATE project SET mcp_can_decide = ? WHERE id = ?", (int(allowed), project_id))
    audit.record(conn, project_id, "changed mcp_can_decide", "project", project_id,
                 {"mcp_can_decide": allowed}, actor_id=actor_id)
    conn.commit()
    return {"mcp_can_decide": allowed}
