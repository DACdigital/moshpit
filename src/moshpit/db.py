"""SQLite access: connection factory, schema at startup, small helpers."""

import json
import re
import os
import logging
import secrets
import sqlite3
import threading
import time
import weakref
from datetime import datetime, UTC
from importlib import resources
from pathlib import Path

from moshpit.safe_read import read_text_safe

SCHEMA_VERSION = 60
INT64_MAX = 2**63 - 1  # sqlite binds a Python int as int64: a larger one raises OverflowError, not a bad request
_ULID_CHARS = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def new_uid() -> str:
    """Sortable ULID: 48 bit ms timestamp plus 80 random bits, Crockford base32."""
    n = (int(time.time() * 1000) << 80) | secrets.randbits(80)
    return "".join(_ULID_CHARS[(n >> (5 * i)) & 31] for i in reversed(range(26)))


def default_db_path() -> Path:
    return Path(os.environ.get("MOSHPIT_DB", Path.home() / ".moshpit" / "moshpit.db"))


log = logging.getLogger("moshpit.db")
_live: "weakref.WeakSet[Connection]" = weakref.WeakSet()  # connections of this process, to find the one a thread is writing on
_live_lock = threading.Lock()
_stamp = 0


class Connection(sqlite3.Connection):
    """A connection that can run callbacks after its transaction commits.
    A callback queued while a write is open must not start before the commit: it may need the DB lock."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.after_commit: list = []
        self.thread_id = 0  # the thread that used this connection last
        self.stamp = 0
        with _live_lock:
            _live.add(self)

    def _touch(self) -> None:
        global _stamp
        _stamp += 1
        self.thread_id, self.stamp = threading.get_ident(), _stamp

    def execute(self, *a, **kw):
        self._touch()
        return super().execute(*a, **kw)

    def executemany(self, *a, **kw):
        self._touch()
        return super().executemany(*a, **kw)

    def executescript(self, *a, **kw):
        self._touch()
        return super().executescript(*a, **kw)

    def commit(self):
        super().commit()
        cbs, self.after_commit = self.after_commit, []
        for cb in cbs:  # the lock is free now; one failing callback does not stop the others or the commit
            try:
                cb()
            except Exception:
                log.exception("after-commit callback failed")

    def rollback(self):
        self._drop("rollback")
        super().rollback()

    def close(self):
        self._drop("close")
        super().close()

    def _drop(self, why: str) -> None:
        if self.after_commit:
            log.info("dropped %d after-commit callback(s) on %s", len(self.after_commit), why)
            self.after_commit = []


def after_commit(callback) -> bool:
    """Run callback once the calling thread's open transaction commits. Returns False when that thread has no
    open transaction: the caller must run the callback itself, now."""
    me = threading.get_ident()
    with _live_lock:
        mine = [c for c in list(_live) if c.thread_id == me]
    for c in sorted(mine, key=lambda c: c.stamp, reverse=True):
        try:
            open_tx = c.in_transaction
        except sqlite3.ProgrammingError:  # closed
            continue
        if open_tx:
            c.after_commit.append(callback)
            return True
    return False


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False, factory=Connection)  # one connection per request, but FastAPI may hop threads
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def begin_write(conn: sqlite3.Connection) -> None:
    """Take the write lock now (BEGIN IMMEDIATE), so a check and the insert after it are one step.

    Other writers wait up to the connection timeout. Held until the caller commits; a 4xx or any
    error before that rolls back when the request's connection closes.
    """
    conn.execute("BEGIN IMMEDIATE")


def init_db(path: Path | str) -> None:
    """Create the file if needed and apply schema.sql. Refuses a newer schema."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
        current = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()["v"] or 0
        if current > SCHEMA_VERSION:
            raise RuntimeError(f"database schema {current} is newer than this moshpit ({SCHEMA_VERSION})")
        if current < SCHEMA_VERSION:
            schema = read_text_safe(resources.files("moshpit").joinpath("schema.sql"), follow_symlinks=True)  # a package file, may be linked
            conn.executescript(schema)
            _add_columns(conn)
            migrate_project_types(conn)
            if current < 30:
                migrate_command_proposals(conn)
            if current < 32:
                migrate_repo_commands(conn)
            if current < 33:
                migrate_settings(conn)
            if current < 36:
                migrate_run_tasks(conn)
            if current < 38:
                from moshpit.flow.order import number_all
                number_all(conn)
            _widen_checks(conn, schema)
            conn.executescript(schema)  # indexes and triggers of rebuilt tables
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
            conn.commit()
    finally:
        conn.close()


def _add_columns(conn: sqlite3.Connection) -> None:
    """Bring older databases up to the current tables. v2 added three columns; v3 adds project.share,
    design_version.feasibility, and brief_section.doc (the section check is gone, so it is rebuilt).
    v5 adds project.mcp_can_decide and approval.draft_answer. v7 adds after_items to milestone and roadmap_item.
    v8 adds project.sandbox_hosts. v9 adds task.owns. v10 adds roadmap_item.human_done and item_mark.
    v11 adds dispatch_state and dispatch_hold (new tables only). v12 adds run.model and the local run
    metering columns. v20 adds the run context token and window columns. v22 adds project.gates_uncommitted.
    v23 adds the task forge columns. v24 adds a JSON list in discovery.project_type (see migrate_project_types).
    v25 adds discovery.lead_silent. v26 adds start_queue (a new table only).
    v27 adds approval.lead_at: when a row became the lead's, so the wait for its answer starts there.
    v28 adds start_stop (a new table only).
    v29 adds the command store tables (new tables only) and turns old commands into proposals (see migrate_command_proposals).
    v30 adds proposals for commands synced before sync proposed them (data only: that migration runs again).
    v31 adds stop_work, stop_lift, held_step and builder_note (new tables only).
    v32 adds repo_command (a new table) and fills it (see migrate_repo_commands).
    v33 adds proposals for sandbox_hosts and seat_owner (data only, see migrate_settings).
    v34 adds review.rework.
    v35 adds team_finding (a new table only).
    v36 adds run.task_id (see migrate_run_tasks).
    v37 adds run_time (a new table only).
    v38 adds task.place and numbers the open tasks (see flow.order.number_all).
    v39 adds project.order_version: how often a person moved a task.
    v40 adds task.merges_on_github.
    v41 adds appraisal and appraisal_proposal (new tables only).
    v42 adds chat_message (a new table only).
    v43 adds server_gap (a new table only).
    v44 adds chat_message.run_id, asks and numbers.
    v45 adds milestone.goal and features.
    v46 adds feedback_note (a new table only).
    v47 adds task.covers and roadmap_item.criteria_names.
    v48 adds phone, phone_code and phone_address (new tables only).
    v49 adds scenario_change (a new table only).
    v50 adds attach (a new table only). v51 adds milestone_round (a new table only).
    v52 adds first_test_run (a new table only). v53 adds built_line (a new table only).
    v55 adds reading, reading_area and reading_run (new tables only). v56 adds built_update (a new table only).
    v57 adds built_offer (a new table only). v58 adds red_accept and red_seen (new tables only).
    v59 adds milestone.go_ahead. v60 adds project_rule (a new table only)."""
    cols = lambda t: {r["name"] for r in conn.execute(f"PRAGMA table_info({t})")}  # noqa: E731
    for table, column, decl in (("project", "test_command", "TEXT"), ("role", "eval_command", "TEXT"),
                                ("task", "role_id", "TEXT"), ("project", "share", "REAL NOT NULL DEFAULT 1"),
                                ("design_version", "feasibility", "TEXT"),
                                ("project", "mcp_can_decide", "INTEGER NOT NULL DEFAULT 0"),
                                ("approval", "draft_answer", "TEXT"), ("milestone", "after_items", "TEXT"),
                                ("roadmap_item", "after_items", "TEXT"),
                                ("project", "sandbox_hosts", "TEXT"), ("task", "owns", "TEXT"),
                                ("roadmap_item", "human_done", "INTEGER NOT NULL DEFAULT 0"),
                                ("run", "model", "TEXT"), ("run", "tokens_in", "INTEGER"), ("run", "tokens_out", "INTEGER"),
                                ("run", "wall_seconds", "REAL"), ("run", "tokens_per_s", "REAL"),
                                ("scenario_set", "exempt", "TEXT NOT NULL DEFAULT '[]'"),
                                ("usage_record", "calls", "INTEGER"), ("usage_record", "context_sum", "INTEGER"),
                                ("usage_record", "context_max", "INTEGER"),  # v15: per call context
                                ("review_post", "blocking", "TEXT NOT NULL DEFAULT '[]'"),  # v18
                                ("review_post", "replied_ids", "TEXT NOT NULL DEFAULT '[]'"),
                                ("review_post", "audited", "INTEGER NOT NULL DEFAULT 0"),  # v19
                                ("run", "context_tokens", "INTEGER"),  # v20: absolute tokens and the window they were read against
                                ("run", "context_peak_tokens", "INTEGER"), ("run", "context_window", "INTEGER"),
                                ("run", "context_peak_window", "INTEGER"),
                                ("project", "gates_uncommitted", "INTEGER NOT NULL DEFAULT 0"),  # v22
                                ("task", "pr_number", "INTEGER"),  # v23: the pull request of the forge flow
                                ("task", "pr_url", "TEXT"), ("task", "forge_state", "TEXT"),
                                ("task", "forge_error", "TEXT"), ("task", "forge_claimed_at", "TEXT"),
                                ("discovery", "lead_silent", "INTEGER NOT NULL DEFAULT 0"),
                                ("approval", "lead_at", "TEXT"),  # v27
                                ("review", "rework", "INTEGER NOT NULL DEFAULT 0"),  # v34
                                ("run", "task_id", "TEXT"),  # v36
                                ("task", "place", "INTEGER"),  # v38
                                ("project", "order_version", "INTEGER NOT NULL DEFAULT 0"),  # v39
                                ("task", "merges_on_github", "INTEGER NOT NULL DEFAULT 0"),  # v40
                                ("chat_message", "run_id", "TEXT"),  # v44
                                ("chat_message", "asks", "INTEGER NOT NULL DEFAULT 0"),
                                ("chat_message", "numbers", "TEXT"),
                                ("milestone", "goal", "TEXT"),  # v45
                                ("milestone", "features", "TEXT"),
                                ("milestone", "go_ahead", "TEXT"),  # v59
                                ("task", "covers", "TEXT"), ("roadmap_item", "criteria_names", "TEXT")):  # v47
        if column not in cols(table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            if column == "audited":  # rows written before the column existed were audited when they were posted
                conn.execute("UPDATE review_post SET audited = 1 WHERE github_review_id IS NOT NULL")
    if "doc" not in cols("brief_section"):
        conn.executescript("""
            ALTER TABLE brief_section RENAME TO brief_section_v2;
            CREATE TABLE brief_section (
              project_id TEXT NOT NULL REFERENCES project(id),
              section TEXT NOT NULL,
              doc TEXT NOT NULL DEFAULT 'brief' CHECK (doc IN ('brief','architecture')),
              uid TEXT NOT NULL UNIQUE,
              complete INTEGER NOT NULL DEFAULT 0,
              updated_at TEXT NOT NULL,
              created_at TEXT NOT NULL,
              PRIMARY KEY (project_id, section)
            );
            INSERT INTO brief_section (project_id, section, uid, complete, updated_at, created_at)
              SELECT project_id, section, uid, complete, updated_at, created_at FROM brief_section_v2;
            DROP TABLE brief_section_v2;
        """)


def migrate_project_types(conn: sqlite3.Connection) -> None:
    """v24: discovery.project_type holds a JSON list of ids. An old single id becomes a list of one; an empty,
    null or unknown value becomes ["generic"]. Safe to run again: a value that is already a list is rewritten as is.
    (The column keeps its old declaration, so a fresh and an old database have the same shape.)"""
    from moshpit.project_types import dump_stored, parse_stored
    for pid, value in conn.execute("SELECT project_id, project_type FROM discovery").fetchall():
        conn.execute("UPDATE discovery SET project_type = ? WHERE project_id = ?", (dump_stored(parse_stored(value)), pid))


def migrate_run_tasks(conn: sqlite3.Connection) -> None:
    """v36: link older runs to their task where the reviews and approvals that name the run agree on one task. A lead
    run stays unlinked: the lead asks about tasks it does not work on."""
    have = {r["name"] for r in conn.execute("PRAGMA table_info(project)")}  # a very old project table lacks it
    lead = "p.lead_role" if "lead_role" in have else "NULL"
    conn.execute(
        "UPDATE run SET task_id = (SELECT MIN(task_id) FROM ("
        "   SELECT project_id, run_id, task_id FROM review UNION SELECT project_id, run_id, task_id FROM approval) x"
        "  WHERE x.project_id = run.project_id AND x.run_id = run.id HAVING COUNT(DISTINCT x.task_id) = 1)"
        " WHERE task_id IS NULL AND NOT EXISTS (SELECT 1 FROM agent a JOIN project p ON p.id = a.project_id"
        f"  WHERE a.project_id = run.project_id AND a.id = run.agent_id AND a.role_id = {lead})")


MIGRATED_REASON = "migrated: not approved"


# Still in the tables, but nothing writes them since v32 (sandbox_hosts: v33) and only the migrations read them.
OLD_COMMAND_COLUMNS = ("setup_command", "test_command", "eval_command", "sandbox_hosts")


def _old_commands(conn: sqlite3.Connection) -> list[tuple[str, str, str, str, str | None]]:
    """The values in the command columns that sync wrote before schema 32: project.setup_command, project.test_command
    and role.eval_command, as (project, name, text, file, synced commit). Only the migrations read them; blank ones
    are left out."""
    have = {r["name"] for r in conn.execute("PRAGMA table_info(project)")}  # a very old project table lacks some
    cols = ", ".join(c if c in have else f"NULL AS {c}" for c in ("setup_command", "test_command", "synced_commit"))
    found: list[tuple[str, str, str, str, str | None]] = []
    synced: dict[str, str | None] = {}
    for r in conn.execute(f"SELECT id, {cols} FROM project ORDER BY id").fetchall():
        synced[r["id"]] = r["synced_commit"]
        for name, text in (("setup", r["setup_command"]), ("test", r["test_command"])):
            found.append((r["id"], name, text, ".moshpit/project.yaml", r["synced_commit"]))
    for r in conn.execute("SELECT project_id, id, eval_command FROM role ORDER BY project_id, id").fetchall():
        if r["project_id"] in synced:
            found.append((r["project_id"], f"eval:{r['id']}", r["eval_command"], f".moshpit/roles/{r['id']}.md",
                          synced[r["project_id"]]))
    return [f for f in found if f[2] is not None and f[2].strip()]


def migrate_command_proposals(conn: sqlite3.Connection) -> None:
    """v29 and v30: the old command columns become proposals, never store rows. An agent merge may have written them,
    and the database does not say who did, so the operator adopts each one.
    The old columns stay. A text that was ever proposed for its command (pending, adopted or superseded) is skipped, so
    a second run adds nothing; so is a text that splits to the stored argv (propose).
    A value that cannot be a command (empty, too long, a NUL, a bad role id) is logged and skipped."""
    from moshpit import commands
    for pid, name, text, source, commit in _old_commands(conn):
        try:
            if conn.execute("SELECT 1 FROM command_proposal WHERE project_id = ? AND name = ? AND sha256 = ?",
                            (pid, name, commands.text_sha256(text))).fetchone():
                continue
            commands.propose(conn, pid, name, text, source_file=source, source_commit=commit, reason=MIGRATED_REASON,
                             actor_id="migration")
        except commands.CommandError as e:
            log.warning("not migrated: %s of project %s (%s)", name, pid, e.code)


def migrate_repo_commands(conn: sqlite3.Connection) -> None:
    """v32: fill repo_command as the last sync would have. Setup, test and eval come from the old columns. Acceptance
    has no column: its newest proposal that is not superseded stands in until the next sync."""
    from moshpit import commands
    found = _old_commands(conn) + [tuple(r) for r in conn.execute(
        "SELECT project_id, name, text, source_file, source_commit FROM command_proposal WHERE id IN (SELECT MAX(id)"
        " FROM command_proposal WHERE name = 'acceptance' AND state != 'superseded' GROUP BY project_id)")]
    for pid, name, text, source, commit in found:
        error = None
        try:
            commands.check_name(name)
            commands.offer(text)
        except commands.CommandError as e:
            error = e
        commands.note_repo(conn, pid, name, text, source, commit, error)


def _old_seat_owner(repo_path: str) -> str | None:
    """`seat_owner` in the project.yaml of a repository, as it was read before v33; None when there is none or the file
    cannot be read. Only the migration uses it, to make the proposal: the database never held the value."""
    from moshpit import safe_yaml
    try:
        data = safe_yaml.load(read_text_safe(Path(repo_path) / ".moshpit" / "project.yaml"))
        value = data.get("seat_owner")
    except Exception as e:  # noqa: BLE001 - what a YAML text can raise is open (see safe_yaml); one project must not stop the upgrade
        log.warning("seat_owner not read for the upgrade: %s", type(e).__name__)
        return None
    return value.strip() or None if isinstance(value, str) else None


def migrate_settings(conn: sqlite3.Connection) -> None:
    """v33: sandbox_hosts and seat_owner become proposals, as the commands did in v29. One exception, so that the upgrade
    never opens a host to an agent: until a person decides, the old hosts that are on the built-in list stay in force,
    also when none is left (no network). A setting the store knows already is skipped, so a second run adds nothing."""
    from moshpit import commands
    source = ".moshpit/project.yaml"
    have = {r["name"] for r in conn.execute("PRAGMA table_info(project)")}  # a very old project table lacks it
    commit = "synced_commit" if "synced_commit" in have else "NULL AS synced_commit"
    for r in conn.execute(f"SELECT id, repo_path, sandbox_hosts, {commit} FROM project ORDER BY id").fetchall():
        pid, owner = r["id"], _old_seat_owner(r["repo_path"])
        for name, text in (("sandbox_hosts", r["sandbox_hosts"]), ("seat_owner", owner and json.dumps(owner))):
            if text is None or conn.execute(
                    "SELECT 1 FROM repo_command WHERE project_id = :p AND name = :n UNION SELECT 1 FROM project_setting"
                    " WHERE project_id = :p AND key = :n UNION SELECT 1 FROM command_proposal WHERE project_id = :p"
                    " AND name = :n", {"p": pid, "n": name}).fetchone():
                continue
            if name == "sandbox_hosts":
                from moshpit.workers.claude import SANDBOX_DOMAINS
                commands.keep_hosts(conn, pid, [h for h in json.loads(text) if h in SANDBOX_DOMAINS])
            error = None
            try:
                commands.propose(conn, pid, name, text, source_file=source, source_commit=r["synced_commit"],
                                 reason=MIGRATED_REASON, actor_id="migration")
            except commands.CommandError as e:
                error = e
            commands.note_repo(conn, pid, name, text, source, r["synced_commit"], error)


def _widen_checks(conn: sqlite3.Connection, schema: str) -> None:
    """SQLite cannot change a CHECK, so a table is rebuilt from schema.sql when its CHECK lacks a marker. Rows are kept.
    v4 added the gate types question and proposal (approval, gate_rule). v5 adds the decider and actor type `mcp`
    (approval, audit_event). v8 adds the gate type dependency (D-29). v16 adds the approval status withdrawn.
    v21 adds the advisor trigger kind phase. v49 adds the gate type scenario_change. The audit triggers are created again
    by the caller (schema.sql)."""
    wanted = {"approval": ("'question'", "'mcp'", "'dependency'", "'withdrawn'", "'scenario_change'"),
              "gate_rule": ("'question'", "'dependency'", "'scenario_change'"),
              "audit_event": ("'mcp'",), "scenario_set": ("'waived'",), "advisor_trigger": ("'phase'",)}
    for table, markers in wanted.items():
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()[0]
        if all(m in sql for m in markers):
            continue
        found = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\n\);", schema, re.S)
        assert found is not None
        create = found.group(0)
        cols = ", ".join(r["name"] for r in conn.execute(f"PRAGMA table_info({table})"))
        conn.executescript(f"ALTER TABLE {table} RENAME TO {table}_old;\n{create}\n"
                           f"INSERT INTO {table} ({cols}) SELECT {cols} FROM {table}_old;\nDROP TABLE {table}_old;")


def dumps(value) -> str:
    return json.dumps(value, sort_keys=True)


def next_id(conn: sqlite3.Connection, project_id: str, name: str) -> int:
    """Per-project counter, for T-n, A-nn and AP-n ids."""
    conn.execute(
        "INSERT INTO counter (project_id, name, value) VALUES (?, ?, 1) "
        "ON CONFLICT(project_id, name) DO UPDATE SET value = value + 1",
        (project_id, name),
    )
    return conn.execute(
        "SELECT value FROM counter WHERE project_id = ? AND name = ?", (project_id, name)
    ).fetchone()["value"]
