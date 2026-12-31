"""Sync a loaded .moshpit/ definition into the database cache."""

import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

from moshpit import audit, commands, db
from moshpit.db import dumps, new_uid, now
from moshpit.flow.gitio import REPO_LOCK, branch_sha, git, git_bytes
from moshpit.loader import (AgentDef, Definition, LoadError, ProjectDef, RoleDef, load_definition, project_from_text,
                            role_from_text)
from moshpit.project_types import dump_stored
from moshpit.safe_read import ReadError, read_text_safe
from moshpit.template import head_commit
from moshpit.worktree import check_worktree_dir

log = logging.getLogger(__name__)


class ProjectExists(Exception):
    pass


GATES_FILE = ".moshpit/gates.yaml"
PROJECT_FILE = ".moshpit/project.yaml"
UNCOMMITTED_NOTE = "gates.yaml has uncommitted changes; they are not used."
NOT_COMMITTED_NOTE = "gates.yaml is not committed on main; the default rules apply. Commit it to make it active."
STATE_NOT_COMMITTED = 2  # project.gates_uncommitted: 0 clean, 1 edited after the commit, 2 main has no commit of it


def not_committed_note(applied: list[str]) -> str:
    """The note for the never-committed state: when the working-tree gates.yaml carried rules that make gates
    stricter, the note names what was applied on top of the defaults, as gate names and counts; otherwise the plain note stands."""
    if not applied:
        return NOT_COMMITTED_NOTE
    return (f"gates.yaml is not committed on main; the default rules apply and only the stricter uncommitted "
            f"rules are taken: {'; '.join(applied)}. Commit the file to make the rest active.")


def gates_note(conn: sqlite3.Connection, pid: str, state: int) -> str | None:
    """The note shown for a project's gates_uncommitted state. State 2 reads the note back from the newest
    `gates not committed` audit row, which lists the stricter uncommitted rules the last sync took; the plain
    note is the fallback."""
    if state == 1:
        return UNCOMMITTED_NOTE
    if state != 2:
        return None
    row = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = 'gates not committed'"
                       " ORDER BY rowid DESC LIMIT 1", (pid,)).fetchone()
    note = None
    try:
        note = json.loads(row["detail"] or "{}").get("note") if row else None
    except ValueError:
        pass
    return note or NOT_COMMITTED_NOTE


def _text(raw: str) -> str:
    return raw.replace("\r\n", "\n").replace("\r", "\n")


def committed_gates(repo: Path, main_branch: str) -> str | None:
    """gates.yaml as committed at the head of main. None only when main has never had the file: the loader then
    applies the default rules plus the stricter rules of the uncommitted working-tree copy and notes that the
    file is not committed. The working tree is never read here. Raises
    LoadError when main cannot be read: the branch does not resolve, the file was deleted on main, or it is not
    text. The lead and the phase roles work in this checkout, so the working tree is never the fallback for those.
    `main_branch` is the one stored in the database. `show-ref --verify` resolves exactly refs/heads/<name> (no tag,
    no option), and the file is read by commit id. Read only;
    REPO_LOCK keeps it clear of a commit or merge in progress. A sync holds the database write lock (the lock order)."""
    try:
        with REPO_LOCK:
            sha = None
            if main_branch and not main_branch.startswith("-"):
                r = git(repo, "show-ref", "--verify", "--hash", f"refs/heads/{main_branch}", check=False)
                sha = r.stdout.strip() if r.returncode == 0 else None
                if sha and git(repo, "rev-parse", "--verify", f"{sha}^{{commit}}", check=False).stdout.strip() != sha:
                    sha = None  # the ref holds a tag or a tree, not a commit
            if sha is None:
                if git(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False).returncode != 0:
                    return None  # no commit at all: main has never had the file
                raise LoadError([f"gates.yaml: the main branch '{main_branch[:60]}' is not a branch of this repository"])
            r = git(repo, "show", f"{sha}:{GATES_FILE}", check=False)
            if r.returncode == 0:
                return _text(r.stdout)
            if git(repo, "log", "-1", "--format=%H", sha, "--", GATES_FILE, check=False).stdout.strip():
                raise LoadError(["gates.yaml: main had the file and no longer has it; restore it on main"])
            return None
    except UnicodeDecodeError:
        raise LoadError(["gates.yaml: the committed file is not valid UTF-8 text"]) from None


def _working_gates(repo: Path) -> str | None:
    try:
        return read_text_safe(repo / GATES_FILE)
    except ReadError:
        return None


def _role_file(role_id: str) -> str:
    return f".moshpit/roles/{role_id}.md"


def _as_committed(repo: Path, commit: str | None, d: Definition) -> set[str]:
    """The command files whose loaded text is what `commit` holds: only a proposal from one of these may name it."""
    same = set()
    for path in [PROJECT_FILE] + [_role_file(r.id) for r in d.roles.values() if r.eval_command]:
        try:  # a file the commit lacks shows as empty text
            if git(repo, "show", f"{commit}:{path}", check=False).stdout == d.source_texts.get(path):
                same.add(path)
        except UnicodeDecodeError:  # the committed file is not text, so it is not what was loaded
            pass
    return same


def sync_project(conn: sqlite3.Connection, repo_path: Path | str, actor_id: str = "local",
                 definition: Definition | None = None, check: Callable[[Path, str], None] | None = None,
                 then: Callable[[sqlite3.Connection, str], None] | None = None) -> str:
    """Create or refresh the project rows from files. Raises LoadError and changes nothing on bad files.

    Runtime state (phase status, agent runtime columns, project counters) is kept.
    The database write lock is held from before the files are read, so a prompt edit (which commits a file and then its
    row under the same lock) is never undone by files that were read before it.
    `check` gets the repo and the main branch that would be stored, and raises to refuse: nothing is written then.
    `then` gets the connection and the project id and writes more in the same transaction.
    """
    own = not conn.in_transaction
    if own:
        db.begin_write(conn)
    try:
        return _sync(conn, repo_path, actor_id, definition, check, then)
    except BaseException:
        if own:
            conn.rollback()
        raise


def check_id_free(conn: sqlite3.Connection, project_id: str, repo: Path) -> None:
    """Raise ProjectExists when the id belongs to a project of another repository."""
    row = conn.execute("SELECT repo_path FROM project WHERE id = ?", (project_id,)).fetchone()
    if row and Path(row["repo_path"]) != repo:
        raise ProjectExists(f"project '{project_id}' already exists for {row['repo_path']}")


def _sync(conn: sqlite3.Connection, repo_path: Path | str, actor_id: str, definition: Definition | None,
          check: Callable[[Path, str], None] | None,
          then: Callable[[sqlite3.Connection, str], None] | None) -> str:
    repo = Path(repo_path).resolve()
    committed: list[str | None] = []  # what main holds; one entry once it was read
    known = conn.execute("SELECT main_branch FROM project WHERE repo_path = ?", (str(repo),)).fetchone()
    pinned = known["main_branch"] if known else None  # the stored value; project.yaml in the checkout cannot move it

    def gates_source(main_branch: str) -> str | None:
        committed.append(committed_gates(repo, pinned or main_branch))  # main_branch: a new project, no stored value
        return committed[-1]

    d = definition or load_definition(repo, gates_source)
    p = d.project
    if why := check_worktree_dir(repo, p.worktree_dir):  # also for a definition that came in without the loader
        raise LoadError([f"project.yaml: worktree_dir: {why}"])
    main_branch = pinned or p.main_branch
    if check:
        check(repo, main_branch)
    ts = now()
    commit = head_commit(repo)
    committed_files = _as_committed(repo, commit, d)
    uncommitted = bool(committed and committed[0] is not None and _working_gates(repo) != committed[0])
    check_id_free(conn, p.id, repo)
    row = conn.execute("SELECT gates_uncommitted FROM project WHERE id = ?", (p.id,)).fetchone()
    created = row is None
    cap = d.gates.gates["budget"].cap if "budget" in d.gates.gates else None
    values = (p.name, str(repo), main_branch, p.worktree_dir, d.gates.default,
              p.limits.max_parallel_agents, p.limits.queue_at, p.limits.share, d.gates.autonomy, d.gates.lead_role,
              dumps(cap) if cap else None, commit)
    if created:
        conn.execute(
            "INSERT INTO project (name, repo_path, main_branch, worktree_dir,"
            " default_gate_mode, max_parallel_agents, queue_at, share, autonomy, lead_role, budget_cap,"
            " synced_commit, id, uid, created_at, current_phase)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*values, p.id, new_uid(), ts, p.current_phase or p.phases[0].id),
        )
    else:
        conn.execute(
            "UPDATE project SET name=?, repo_path=?, main_branch=?, worktree_dir=?,"
            " default_gate_mode=?, max_parallel_agents=?, queue_at=?, share=?, autonomy=?, lead_role=?,"
            " budget_cap=?, synced_commit=? WHERE id=?",
            (*values, p.id),
        )
    _sync_phases(conn, d, ts, created)
    conn.execute("INSERT INTO discovery (project_id, project_type, updated_at) VALUES (?,?,?) "
                 "ON CONFLICT(project_id) DO UPDATE SET project_type = excluded.project_type",
                 (p.id, dump_stored(p.discovery.type if p.discovery else ["generic"]), ts))
    _sync_roles(conn, d, ts)
    _propose_commands(conn, d, commit, committed_files, repo, main_branch)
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
    never_committed = bool(committed and committed[0] is None)
    state = STATE_NOT_COMMITTED if never_committed else int(uncommitted)
    if state != int((row["gates_uncommitted"] if row else 0) or 0):  # one audit row per change of state
        conn.execute("UPDATE project SET gates_uncommitted = ? WHERE id = ?", (state, p.id))
        if state == 1:
            audit.record(conn, p.id, "gates uncommitted", "project", p.id,
                         {"file": GATES_FILE, "note": UNCOMMITTED_NOTE}, actor_id=actor_id)
    if never_committed:  # one audit row each time the file text or the set of applied rules changes
        # Both come from the loader's own read: the note can never describe text or rules it did not use.
        digest, note = d.uncommitted_sha256 or "absent", not_committed_note(d.applied_uncommitted)
        last = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = 'gates not committed'"
                            " ORDER BY rowid DESC LIMIT 1", (p.id,)).fetchone()
        seen = json.loads(last["detail"] or "{}") if last else {}
        if not last or (seen.get("sha256"), seen.get("note")) != (digest, note):
            audit.record(conn, p.id, "gates not committed", "project", p.id,
                         {"file": GATES_FILE, "sha256": digest, "note": note}, actor_id=actor_id)
    audit.record(conn, p.id, "created project" if created else "synced project definition",
                 "project", p.id, {"commit": commit}, actor_id=actor_id)
    if then:
        then(conn, p.id)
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
        add_role_row(conn, pid, r, ts)


def add_role_row(conn: sqlite3.Connection, pid: str, r: RoleDef, ts: str) -> None:
    conn.execute(
        "INSERT INTO role (project_id, id, uid, name, label, band_name, status, created_by,"
        " avatar_family, worker, model, purpose, mode, tools, mcp_servers, budget, rule_sets,"
        " context, gates, prompt, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (pid, r.id, new_uid(), r.name, r.label, r.band_name, r.status, r.created_by,
         dumps(r.avatar_family.model_dump(exclude_none=True)), r.worker, r.model, r.purpose, r.mode,
         dumps(r.tools.model_dump()), dumps(r.mcp_servers), dumps(r.budget.model_dump(exclude_none=True)),
         dumps(r.rule_sets), dumps(r.context.model_dump()),
         dumps({k: v.model_dump(exclude_none=True) for k, v in r.gates.items()}), r.prompt, ts),
    )


def _commands_of(project: ProjectDef, roles: list[RoleDef]) -> dict[str, tuple[str, str]]:
    """Name -> (text, file) of every command and policy setting the files offer."""
    hosts, owner = project.sandbox_hosts, (project.seat_owner or "").strip()
    found = {"setup": (project.setup_command, PROJECT_FILE), "test": (project.test_command, PROJECT_FILE),
             "acceptance": (project.acceptance_command, PROJECT_FILE),
             "sandbox_hosts": (None if hosts is None else json.dumps(hosts), PROJECT_FILE),
             "seat_owner": (json.dumps(owner) if owner else None, PROJECT_FILE),
             "mobile_start": (project.mobile_check and project.mobile_check.start_command, PROJECT_FILE),
             **{f"eval:{r.id}": (r.eval_command, _role_file(r.id)) for r in roles}}
    return {name: (text, source) for name, (text, source) in found.items() if text and text.strip()}


def _suggest_setup(conn: sqlite3.Connection, pid: str, found: dict[str, tuple[str, str]], repo: Path | str,
                   ref: str) -> None:
    """Add the setup line of the lock files at the root of `ref` to what the repository offers, when its files name no
    setup command and the person has not set another one."""
    if "setup" in found:
        return
    # bytes: a file name need not be UTF-8
    listed = git_bytes(repo, "ls-tree", "-z", "--name-only", ref).stdout.decode("utf-8", "replace").split("\0")
    locks = [name for name in commands.LOCK_FILES if name in listed]
    if not locks:
        return
    line = " && ".join(commands.LOCK_FILES[name] for name in locks)
    accepted = commands.get(conn, pid, "setup")
    # an accepted suggestion stays offered, not dropped, and changes with the lock files
    if accepted is None or accepted in [commands.offer(s)[1] for s in commands.suggestions()]:
        found["setup"] = (line, locks[0])


def _propose_commands(conn: sqlite3.Connection, d: Definition, commit: str | None, committed_files: set[str],
                      repo: Path, main_branch: str) -> None:
    """Offer the repository's commands and policy settings to the operator."""
    pid = d.project.id
    wanted = _commands_of(d.project, list(d.roles.values()))
    _suggest_setup(conn, pid, wanted, repo, f"refs/heads/{main_branch}")
    for p in commands.pending(conn, pid):
        if p["name"] not in wanted and p["reason"] not in (commands.ARCHITECT, commands.FOUND):
            # those wait for a file to hold the text, or for the person to accept the found command
            commands.withdraw(conn, pid, p["name"])
    conn.execute("DELETE FROM repo_command WHERE project_id = ?", (pid,))
    for name, (text, source) in wanted.items():
        read = source in committed_files or source in commands.LOCK_FILES
        _offer_command(conn, pid, name, text, source, commit if read else None)
    _suggest_test(conn, pid, repo, f"refs/heads/{main_branch}", commit)


_TEST_FILE = re.compile(r"^test.*\.py$")  # a file whose name says it is a test


def _suggest_test(conn: sqlite3.Connection, pid: str, repo: Path, ref: str, commit: str | None) -> None:
    """Offer the test command the repository's test files can run, when the repository file names no test command and
    the person has not accepted one: the first file whose name starts with `test`, with `python3 -m unittest`. Nothing
    runs before the person accepts it under "Commands to review"."""
    if conn.execute("SELECT 1 FROM repo_command WHERE project_id = ? AND name = 'test'", (pid,)).fetchone():
        return  # the repository's own test_command line waits or was refused; that offer is the one
    # bytes: a file name need not be UTF-8
    listed = git_bytes(repo, "ls-tree", "-r", "-z", "--name-only", ref).stdout.decode("utf-8", "replace").split("\0")
    tests = sorted(p for p in listed if _TEST_FILE.match(p.rsplit("/", 1)[-1]))
    if not tests:
        offer = next((p for p in commands.pending(conn, pid) if p["name"] == "test"
                      and p["reason"] == commands.FOUND and p["text"] == commands.FOUND_COMMAND), None)
        if offer:
            commands.withdraw(conn, pid, "test")  # the files that led to the offer are gone; a typed offer stays
        return
    commands.note_repo(conn, pid, "test", commands.FOUND_COMMAND, tests[0], commit)  # keeps `dropped` honest
    if commands.get(conn, pid, "test") is not None:
        return  # accepted: nothing is offered
    if not any(p["name"] == "test" for p in commands.pending(conn, pid)):
        commands.propose(conn, pid, "test", commands.FOUND_COMMAND, tests[0], commit, commands.FOUND)


def _offer_command(conn: sqlite3.Connection, pid: str, name: str, text: str, source: str, at: str | None) -> None:
    """Text that cannot be a command is audited once per text."""
    try:
        reason = commands.SUGGESTED if source in commands.LOCK_FILES else "from the repository"
        commands.propose(conn, pid, name, text, source_file=source, source_commit=at, reason=reason)
        commands.note_repo(conn, pid, name, text, source, at)
    except commands.CommandError as e:
        commands.withdraw(conn, pid, name)
        commands.note_repo(conn, pid, name, text, source, at, error=e)
        digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()  # any refused text, not only UTF-8
        detail = {"name": name, "code": e.code, "sha256": digest, "source_file": source}
        kind = commands.kind(name)
        last = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = ?"
                            " AND object_id = ? ORDER BY id DESC LIMIT 1", (pid, f"{kind}.refused", name)).fetchone()
        if not last or json.loads(last["detail"]).get("sha256") != detail["sha256"]:
            audit.record(conn, pid, f"{kind}.refused", kind, name, detail,
                         actor_type="moshpit", actor_id="sync")


def _commands_at(repo: str, commit: str) -> dict[str, tuple[str, str]]:
    """What the files of `commit` offer. The working tree is never read. Raises LoadError."""
    def show(path: str) -> str:
        # a file the commit lacks reads as empty text, which the parser refuses
        return git(repo, "show", f"{commit}:{path}", check=False).stdout

    try:
        project = project_from_text(show(PROJECT_FILE))
        listed = git(repo, "ls-tree", "-z", "--name-only", commit, "--", ".moshpit/roles/").stdout.split("\0")
        roles = [role_from_text(path, show(path)) for path in listed if path.endswith(".md")]
    except UnicodeDecodeError:
        raise LoadError(["a file of .moshpit is not valid UTF-8 text"]) from None
    return _commands_of(project, roles)


def reread_commands(conn: sqlite3.Connection, project: dict, before: str, after: str | None = None) -> None:
    """After main moved from `before` to `after` (None: to where main is now): offer each command line that changed, as main holds it now (a later
    merge may have moved it on, and its read may have run first). A line the move did not change is left as it is, so the operator's own command stays. A removed line takes its waiting offer
    along; an accepted command stays in force and shows as dropped. Nothing is accepted here. Files that cannot be read
    at `after` change nothing and are named once. Files that cannot be read at `before` are compared with what moshpit
    read last. Call it with no transaction open; it never raises, and a read that cannot finish is named too."""
    pid, repo = project["id"], project["repo_path"]
    try:
        after = after or branch_sha(repo, project["main_branch"])
        try:
            new = _commands_at(repo, after)
        except LoadError as e:
            _name_unread(conn, pid, after, e)
            return
        try:
            old = _commands_at(repo, before)
        except LoadError:
            old = {r["name"]: (r["text"], r["source_file"]) for r in conn.execute(
                "SELECT name, text, source_file FROM repo_command WHERE project_id = ?", (pid,))}
        else:
            _suggest_setup(conn, pid, old, repo, before)
        _suggest_setup(conn, pid, new, repo, after)
        changed = [name for name in {*old, *new} if old.get(name) != new.get(name)]
        if not changed:
            return
        db.begin_write(conn)  # from here a person's accept, and another read, waits
        head = branch_sha(repo, project["main_branch"])  # read under the lock: two reads cannot cross
        try:
            new = _commands_at(repo, head)
        except LoadError as e:
            _name_unread(conn, pid, head, e)
            conn.rollback()
            return
        _suggest_setup(conn, pid, new, repo, head)
        for name in sorted(changed):
            conn.execute("DELETE FROM repo_command WHERE project_id = ? AND name = ?", (pid, name))
            if name in new:
                _offer_command(conn, pid, name, *new[name], head)
            else:
                commands.withdraw(conn, pid, name)
        conn.commit()
    except Exception:  # the merge is done: nothing here may fail it
        conn.rollback()
        log.warning("the commands of project %s were not read again", pid, exc_info=True)
        try:
            audit.record(conn, pid, "commands not read", "project", pid,
                         {"commit": after, "why": "the read did not finish; sync the project"},
                         actor_type="moshpit", actor_id="sync")
            conn.commit()
        except Exception:  # the database is why, most likely: the log line above stays
            conn.rollback()


def _name_unread(conn: sqlite3.Connection, pid: str, commit: str, error: LoadError) -> None:
    """One audit row per broken text. It names the files only: a parser's message quotes their lines."""
    digest = hashlib.sha256("\n".join(error.problems).encode("utf-8", "surrogatepass")).hexdigest()
    files = ", ".join(sorted({p.split(":", 1)[0] for p in error.problems}))
    last = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = 'commands not read'"
                        " ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
    if last and json.loads(last["detail"]).get("sha256") == digest:
        return
    audit.record(conn, pid, "commands not read", "project", pid, {"commit": commit, "files": files, "sha256": digest},
                 actor_type="moshpit", actor_id="sync")
    conn.commit()


def _sync_agents(conn, d: Definition, ts: str) -> None:
    pid = d.project.id
    keep = list(d.agents)
    conn.execute(f"DELETE FROM agent WHERE project_id = ? AND id NOT IN ({','.join('?' * len(keep))})",
                 (pid, *keep))
    for a in d.agents.values():
        upsert_agent(conn, pid, a, ts)
    count_agent_ids(conn, pid, list(d.agents))


def upsert_agent(conn: sqlite3.Connection, pid: str, a: AgentDef, ts: str) -> None:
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


def count_agent_ids(conn: sqlite3.Connection, pid: str, ids: list[str]) -> None:
    """The counter never gives out an id that an agent file has."""
    n = max((int(a[2:]) for a in ids), default=0)
    conn.execute("INSERT INTO counter (project_id, name, value) VALUES (?, 'agent', ?) "
                 "ON CONFLICT(project_id, name) DO UPDATE SET value = MAX(value, excluded.value)", (pid, n))
