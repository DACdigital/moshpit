"""The operator command store: commands are set or adopted by the operator, agent text only ever becomes a proposal."""

import ast
import hashlib
import re
from pathlib import Path

import pytest

from moshpit import audit, commands, db
from moshpit.commands import CommandError

ROLE = ("INSERT INTO role (project_id, id, uid, name, label, status, created_by, avatar_family, worker, model, purpose,"
        " mode, tools, eval_command, budget, rule_sets, context, prompt, created_at)"
        " VALUES (?, ?, ?, 'R', 'R', 'active', 'human', 'a', 'claude', 'm', 'p', 'build', '{}', ?, '{}', '[]', '{}', 'x', 't')")
NEW_TABLES = ("project_command", "command_proposal", "repo_command", "project_setting")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def add_project(conn, pid="p", setup=None, test=None, synced="c0ffee"):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, setup_command, test_command, synced_commit, created_at)"
                 " VALUES (?, ?, 'P', '/r', ?, ?, ?, 't')", (pid, "u-" + pid, setup, test, synced))


def add_role(conn, rid, eval_command, pid="p"):
    conn.execute(ROLE, (pid, rid, f"u-{pid}-{rid}", eval_command))


def actions(conn, pid="p"):
    items, _ = audit.list_events(conn, pid, limit=500)
    return [(e["action"], e["actor_type"], e["actor_id"], e["detail"]) for e in reversed(items)]


def old_columns(conn, pid="p"):
    r = conn.execute("SELECT setup_command, test_command FROM project WHERE id = ?", (pid,)).fetchone()
    return r["setup_command"], r["test_command"]


@pytest.fixture
def store(conn):
    add_project(conn)
    conn.commit()
    return conn


def make_old(path: Path, fill, version: int = 28) -> None:
    """A real file database from before the store (28: the last such version): no store tables, `fill` writes the rows."""
    db.init_db(path)
    c = db.connect(path)
    for t in NEW_TABLES:
        c.execute(f"DROP TABLE {t}")
    fill(c)
    c.execute("DELETE FROM schema_version")
    c.execute("INSERT INTO schema_version VALUES (?)", (version,))
    c.commit()
    c.close()


def proposals(conn, pid="p"):
    return [dict(r) for r in conn.execute(
        "SELECT name, text, argv, sha256, source_file, source_commit, reason, state FROM command_proposal"
        " WHERE project_id = ? ORDER BY id", (pid,))]


# --- migration ---------------------------------------------------------------------------------------------------

def test_an_old_database_turns_old_commands_into_proposals_not_store_rows(tmp_path):
    path = tmp_path / "db" / "old.db"

    def fill(c):
        add_project(c, setup="uv sync", test="pytest -q | tee out.txt")
        add_role(c, "agentic-engineer", "scripts/eval.sh --strict")
        add_role(c, "builder", None)
        add_role(c, "reviewer", "")
        add_project(c, pid="bare")
    make_old(path, fill)
    db.init_db(path)
    c = db.connect(path)
    assert commands.get(c, "p", "setup") is None and commands.get(c, "p", "test") is None
    assert c.execute("SELECT COUNT(*) n FROM project_command").fetchone()["n"] == 0
    rows = {r["name"]: r for r in commands.pending(c, "p")}
    assert set(rows) == {"setup", "test", "eval:agentic-engineer"}
    assert rows["setup"]["text"] == "uv sync" and rows["setup"]["argv"] == ["uv", "sync"]
    assert rows["setup"]["shell"] is False
    assert rows["test"]["argv"] == ["sh", "-c", "pytest -q | tee out.txt"] and rows["test"]["shell"] is True
    assert rows["eval:agentic-engineer"]["source_file"] == ".moshpit/roles/agentic-engineer.md"
    assert rows["setup"]["source_file"] == ".moshpit/project.yaml"
    assert {r["reason"] for r in rows.values()} == {"migrated: not approved"}
    assert {r["source_commit"] for r in rows.values()} == {"c0ffee"}
    assert rows["setup"]["sha256"] == sha("uv sync")
    assert commands.pending(c, "bare") == []
    proposed = [a for a in actions(c) if a[0] == "command.proposed"]
    assert len(proposed) == 3 and {a[1] for a in proposed} == {"moshpit"}
    assert old_columns(c) == ("uv sync", "pytest -q | tee out.txt")  # kept, not cleared and not rewritten
    c.close()


@pytest.mark.parametrize("version", [24, 27, 28])
def test_every_version_before_the_store_is_migrated_and_keeps_a_persons_stop(tmp_path, version):
    path = tmp_path / "db" / "old.db"

    def fill(c):
        add_project(c, setup="make setup")
        c.execute("INSERT INTO start_stop (project_id, scope, stopped_at) VALUES ('p', 'project', 't')")
    make_old(path, fill, version)
    db.init_db(path)
    c = db.connect(path)
    assert [r["text"] for r in commands.pending(c, "p")] == ["make setup"]
    assert c.execute("SELECT scope FROM start_stop WHERE project_id = 'p'").fetchone()["scope"] == "project"
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION
    c.close()


def test_a_project_with_no_commands_gets_no_proposals(tmp_path, caplog):
    path = tmp_path / "db" / "old.db"
    make_old(path, lambda c: add_project(c, setup=None, test="   "))
    db.init_db(path)
    c = db.connect(path)
    assert commands.pending(c, "p") == []
    assert actions(c) == []
    assert "not migrated" not in caplog.text  # a blank value is not set: nothing to warn about
    c.close()


def test_a_role_left_without_its_project_does_not_stop_the_migration(tmp_path):
    path = tmp_path / "db" / "old.db"

    def fill(c):
        add_project(c, setup="make setup")
        c.commit()
        c.execute("PRAGMA foreign_keys = OFF")
        add_role(c, "builder", "make eval", pid="gone")
    make_old(path, fill)
    db.init_db(path)
    c = db.connect(path)
    assert [r["name"] for r in commands.pending(c, "p")] == ["setup"] and commands.pending(c, "gone") == []
    c.close()


def test_a_value_that_cannot_be_a_command_is_skipped_and_the_rest_migrate(tmp_path):
    path = tmp_path / "db" / "old.db"
    make_old(path, lambda c: (add_project(c, setup="x" * (commands.MAX_LINE + 1), test="pytest"),
                              add_project(c, pid="q", setup="make setup")))
    db.init_db(path)
    c = db.connect(path)
    assert [r["name"] for r in commands.pending(c, "p")] == ["test"]
    assert [r["text"] for r in commands.pending(c, "q")] == ["make setup"]
    c.close()


def test_opening_the_migrated_database_again_copies_nothing(tmp_path):
    path = tmp_path / "db" / "old.db"
    make_old(path, lambda c: add_project(c, setup="make setup", test="make test"))
    db.init_db(path)
    c = db.connect(path)
    commands.adopt(c, "p", "setup", sha("make setup"), by="local")
    c.commit()
    before = (proposals(c), actions(c))
    c.close()
    db.init_db(path)
    c = db.connect(path)
    assert (proposals(c), actions(c)) == before
    c.close()


def test_running_the_migration_twice_copies_nothing_more(tmp_path):
    path = tmp_path / "db" / "old.db"
    make_old(path, lambda c: (add_project(c, setup="make setup", test="make test"), add_role(c, "builder", "make eval")))
    db.init_db(path)
    c = db.connect(path)
    commands.adopt(c, "p", "test", sha("make test"), by="local")
    commands.set(c, "p", "test", ["make", "check"], by="local")  # the operator changed it after adopting
    before = (proposals(c), actions(c), commands.get(c, "p", "test"))
    db.migrate_command_proposals(c)
    db.migrate_command_proposals(c)
    assert (proposals(c), actions(c), commands.get(c, "p", "test")) == before
    c.close()


def test_migrated_and_fresh_databases_have_the_same_store_tables(tmp_path):
    fresh = tmp_path / "db" / "fresh.db"
    db.init_db(fresh)
    old = tmp_path / "db" / "old.db"
    make_old(old, lambda c: None)
    db.init_db(old)

    def shape(p):
        c = db.connect(p)
        out = {t: [(r["name"], r["type"], r["notnull"], r["pk"]) for r in c.execute(f"PRAGMA table_info({t})")]
               for t in NEW_TABLES}
        c.close()
        return out
    assert shape(old) == shape(fresh) and all(shape(fresh).values())


def test_store_changes_never_write_the_old_columns(store):
    store.execute("UPDATE project SET setup_command = 'old setup', test_command = 'old test' WHERE id = 'p'")
    commands.set(store, "p", "setup", ["uv", "sync"], by="local")
    commands.propose(store, "p", "test", "pytest -x", source_file=".moshpit/project.yaml", source_commit="abc",
                     reason="changed in project.yaml")
    commands.adopt(store, "p", "test", sha("pytest -x"), by="local")
    db.migrate_command_proposals(store)
    assert old_columns(store) == ("old setup", "old test")


OLD_COLUMN = re.compile(r"\b(setup_command|test_command|eval_command)\b")
SQL = re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE|WHERE|SET|FROM|VALUES)\b|^\s*,|,\s*$")


def old_column_uses(source: str) -> set[int]:
    """Lines where a string names an old command column: as a key (row["test_command"]) or inside SQL. A text for
    people that names the key of project.yaml is neither; the YAML model has attributes, not strings."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = re.sub(r"'[^']*'", "''", node.value)  # an SQL literal is a value, not a column
            if OLD_COLUMN.fullmatch(text) or (OLD_COLUMN.search(text) and SQL.search(text)):
                found.add(node.lineno)
    return found


@pytest.mark.parametrize("source,used", [
    ('p["test_command"]', True), ('p.get("setup_command")', True),
    ('c.execute("SELECT eval_command FROM role")', True), ('c.execute("UPDATE project SET a=?, test_command=?")', True),
    ('c.execute("INSERT INTO project (name, setup_command,"\n " x)")', True), ("p.setup_command", False),
    ('"Set test_command in project.yaml"', False),
    ("c.execute(\"SELECT 1 FROM a WHERE x IN ('build needs test_command')\")", False),
])
def test_the_column_guard_sees_keys_and_sql_only(source, used):
    assert bool(old_column_uses(source)) is used


def test_no_code_uses_the_old_command_columns():
    """Only the migrations read them (db.py), and nothing writes them."""
    src = Path(commands.__file__).parent
    found = {p.relative_to(src).as_posix() for p in src.rglob("*.py") if old_column_uses(p.read_text(encoding="utf-8"))}
    assert found == {"db.py"}
    tree = ast.parse((src / "db.py").read_text(encoding="utf-8"))
    inside = {f.name for f in tree.body if isinstance(f, ast.FunctionDef)
              and old_column_uses(ast.unparse(f))}
    assert inside == {"_add_columns", "_old_commands"}


# --- set and get -------------------------------------------------------------------------------------------------

def test_set_stores_argv_and_writes_an_audit_row(store):
    commands.set(store, "p", "mobile_start", ["npm", "run", "dev", "--", "--port", "{port}"], by="local")
    commands.set(store, "p", "mobile_start", ["npm", "start"], by="local")
    assert commands.get(store, "p", "mobile_start") == ["npm", "start"]
    assert actions(store) == [
        ("command.set", "human", "local", {"name": "mobile_start", "argv": ["npm", "run", "dev", "--", "--port", "{port}"],
                                           "previous": None}),
        ("command.set", "human", "local", {"name": "mobile_start", "argv": ["npm", "start"],
                                           "previous": ["npm", "run", "dev", "--", "--port", "{port}"]}),
    ]


@pytest.mark.parametrize("name,code", [
    ("setup", None), ("test", None), ("acceptance", None), ("mobile_start", None), ("eval:agentic-engineer", None),
    ("eval:", "UNKNOWN_COMMAND"), ("eval:Bad_Role", "UNKNOWN_COMMAND"), ("eval:-x", "UNKNOWN_COMMAND"),
    ("eval:../x", "UNKNOWN_COMMAND"), ("deploy", "UNKNOWN_COMMAND"), ("Setup", "UNKNOWN_COMMAND"),
    ("setup ", "UNKNOWN_COMMAND"), ("", "UNKNOWN_COMMAND"), (None, "UNKNOWN_COMMAND"),
    ("eval:a/../x", "UNKNOWN_COMMAND"), ("eval:a b", "UNKNOWN_COMMAND"), ("eval:a\n", "UNKNOWN_COMMAND"),
])
def test_command_names(store, name, code):
    if code is None:
        commands.set(store, "p", name, ["true"], by="local")
        assert commands.get(store, "p", name) == ["true"]
    else:
        with pytest.raises(CommandError) as e:
            commands.set(store, "p", name, ["true"], by="local")
        assert e.value.code == code
        assert actions(store) == []


@pytest.mark.parametrize("argv,code", [
    ([], "BAD_ARGV"), ("pytest", "BAD_ARGV"), (["pytest", 3], "BAD_ARGV"), (["", "x"], "BAD_ARGV"),
    (["py\0test"], "BAD_ARGV"), (["x" * (commands.MAX_LINE + 1)], "BAD_ARGV"),
    (["run", "{nope}"], "UNKNOWN_PLACEHOLDER"),
])
def test_set_refuses_a_bad_argv(store, argv, code):
    with pytest.raises(CommandError) as e:
        commands.set(store, "p", "test", argv, by="local")
    assert e.value.code == code
    assert commands.get(store, "p", "test") is None and actions(store) == []


def test_set_needs_who(store):
    with pytest.raises(CommandError) as e:
        commands.set(store, "p", "test", ["pytest"], by="")
    assert e.value.code == "BAD_ACTOR"


# --- propose and pending -----------------------------------------------------------------------------------------

def propose(conn, name, text, **kw):
    kw.setdefault("source_file", ".moshpit/project.yaml")
    kw.setdefault("source_commit", "abc")
    kw.setdefault("reason", "changed in project.yaml")
    return commands.propose(conn, "p", name, text, **kw)


def test_pending_lists_what_adopt_would_store(store):
    propose(store, "test", "pytest -q 'a b'")
    propose(store, "setup", "make && make install")
    rows = {r["name"]: r for r in commands.pending(store, "p")}
    assert rows["test"] | {"created_at": None} == {
        "name": "test", "text": "pytest -q 'a b'", "sha256": sha("pytest -q 'a b'"), "argv": ["pytest", "-q", "a b"], "value": None, "current": None, "problem": None,
        "shell": False, "source_file": ".moshpit/project.yaml", "source_commit": "abc",
        "reason": "changed in project.yaml", "created_at": None}
    assert rows["setup"]["argv"] == ["sh", "-c", "make && make install"] and rows["setup"]["shell"] is True
    assert [a[0] for a in actions(store)] == ["command.proposed", "command.proposed"]
    assert actions(store)[0][1:3] == ("moshpit", "sync")


def test_the_same_text_again_adds_no_proposal(store):
    propose(store, "test", "pytest")
    propose(store, "test", "pytest")
    assert len(proposals(store)) == 1 and len(actions(store)) == 1


def test_a_new_text_supersedes_the_pending_one(store):
    propose(store, "test", "pytest")
    propose(store, "test", "pytest -x")
    assert [(p["text"], p["state"]) for p in proposals(store)] == [("pytest", "superseded"), ("pytest -x", "pending")]
    assert [r["text"] for r in commands.pending(store, "p")] == ["pytest -x"]
    assert [a[0] for a in actions(store)] == ["command.proposed", "command.superseded", "command.proposed"]


def test_a_text_equal_to_the_store_adds_no_proposal_and_drops_the_pending_one(store):
    commands.set(store, "p", "test", ["pytest", "-q"], by="local")
    propose(store, "test", "pytest -x")
    propose(store, "test", "pytest  -q")
    assert commands.pending(store, "p") == []
    assert [p["state"] for p in proposals(store)] == ["superseded"]


@pytest.mark.parametrize("text,code", [(None, "EMPTY_COMMAND"), ("", "EMPTY_COMMAND"), ("   ", "EMPTY_COMMAND"), ("a\0b", "BAD_CHARACTER"),
                                       ("x" * (8192 + 1), "TOO_LONG")])
def test_propose_refuses_text_that_cannot_be_a_command(store, text, code):
    with pytest.raises(CommandError) as e:
        propose(store, "test", text)
    assert e.value.code == code
    assert proposals(store) == []


# --- adopt -------------------------------------------------------------------------------------------------------

def test_adopt_copies_the_proposal_into_the_store(store):
    propose(store, "test", "pytest -q")
    assert commands.adopt(store, "p", "test", sha("pytest -q"), by="local") == ["pytest", "-q"]
    assert commands.get(store, "p", "test") == ["pytest", "-q"]
    assert commands.pending(store, "p") == []
    assert actions(store)[-1] == ("command.adopted", "human", "local",
                                  {"name": "test", "sha256": sha("pytest -q"), "argv": ["pytest", "-q"], "previous": None})


def test_adopting_a_shell_proposal_stores_sh_c(store):
    propose(store, "setup", "curl -s x | sh")
    commands.adopt(store, "p", "setup", sha("curl -s x | sh"), by="local")
    assert commands.get(store, "p", "setup") == ["sh", "-c", "curl -s x | sh"]


@pytest.mark.parametrize("case,code", [
    ("wrong", "PROPOSAL_CHANGED"), ("superseded", "PROPOSAL_CHANGED"), ("normalised", "PROPOSAL_CHANGED"),
    ("adopted", "PROPOSAL_ADOPTED"), ("none", "NO_PROPOSAL"), ("unknown_name", "UNKNOWN_COMMAND"),
    ("other_name", "NO_PROPOSAL"), ("other_project", "NO_PROPOSAL"),
])
def test_adopt_refusals(store, case, code):
    add_project(store, pid="q")
    if case != "none":
        propose(store, "test", "pytest")
    if case == "superseded":
        propose(store, "test", "pytest -x")
    if case == "adopted":
        commands.adopt(store, "p", "test", sha("pytest"), by="local")
    before = (proposals(store), commands.get(store, "p", "test"))
    digest = {"wrong": "0" * 64, "normalised": sha("pytest ")}.get(case, sha("pytest"))
    project, name = {"unknown_name": ("p", "deploy"), "other_name": ("p", "setup"),
                     "other_project": ("q", "test")}.get(case, ("p", "test"))
    with pytest.raises(CommandError) as e:
        commands.adopt(store, project, name, digest, by="local")
    assert e.value.code == code and e.value.hint
    assert (proposals(store), commands.get(store, "p", "test")) == before


@pytest.mark.parametrize("step", ["set", "propose_again", "adopt", "withdraw"])
def test_the_write_lock_is_taken_before_the_first_read(store, step):
    """The check and the write after it are one step: no other writer can get in between."""
    propose(store, "test", "pytest")
    store.commit()
    seen: list[str] = []
    store.set_trace_callback(seen.append)
    {"set": lambda: commands.set(store, "p", "test", ["pytest"], by="local"),
     "propose_again": lambda: propose(store, "test", "pytest"),
     "adopt": lambda: commands.adopt(store, "p", "test", sha("pytest"), by="local"),
     "withdraw": lambda: commands.withdraw(store, "p", "test")}[step]()
    store.set_trace_callback(None)
    assert seen[0] == "BEGIN IMMEDIATE"


def test_remove_takes_the_write_lock_before_the_first_read(store):
    commands.set(store, "p", "test", ["pytest"], by="local")
    store.commit()
    seen: list[str] = []
    store.set_trace_callback(seen.append)
    commands.remove(store, "p", "test", by="local")
    store.set_trace_callback(None)
    assert seen[0] == "BEGIN IMMEDIATE"
    store.rollback()
    assert commands.get(store, "p", "test") == ["pytest"]  # nothing is committed until the caller commits


def test_adopt_stores_nothing_when_the_proposal_cannot_be_marked_adopted(store):
    propose(store, "test", "pytest")
    store.execute("CREATE TEMP TRIGGER stuck BEFORE UPDATE ON command_proposal BEGIN SELECT RAISE(IGNORE); END")
    with pytest.raises(CommandError) as e:
        commands.adopt(store, "p", "test", sha("pytest"), by="local")
    assert e.value.code == "PROPOSAL_CHANGED" and commands.get(store, "p", "test") is None


def test_adopt_needs_who(store):
    propose(store, "test", "pytest")
    with pytest.raises(CommandError) as e:
        commands.adopt(store, "p", "test", sha("pytest"), by="  ")
    assert e.value.code == "BAD_ACTOR" and commands.get(store, "p", "test") is None


@pytest.mark.parametrize("step", ["set", "propose", "adopt"])
def test_nothing_is_committed_until_the_caller_commits(store, step):
    """A caller that fails after the call and rolls back leaves no store row, no proposal and no audit row."""
    if step == "adopt":
        propose(store, "test", "pytest")
        store.commit()
    before = (proposals(store), commands.get(store, "p", "test"), actions(store))
    {"set": lambda: commands.set(store, "p", "test", ["pytest"], by="local"),
     "propose": lambda: propose(store, "test", "pytest -x"),
     "adopt": lambda: commands.adopt(store, "p", "test", sha("pytest"), by="local")}[step]()
    assert store.in_transaction
    store.rollback()
    assert (proposals(store), commands.get(store, "p", "test"), actions(store)) == before


def test_only_one_pending_proposal_per_name_in_the_database(store):
    propose(store, "test", "pytest")
    with pytest.raises(Exception, match="UNIQUE"):
        store.execute("INSERT INTO command_proposal (project_id, name, text, sha256, reason, state, created_at, updated_at)"
                      " VALUES ('p', 'test', 'x', 'h', 'r', 'pending', 't', 't')")
    with pytest.raises(Exception, match="CHECK"):
        store.execute("UPDATE command_proposal SET state = 'running'")


# --- parse_line --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "a | b", "a || b", "a && b", "a & b", "a; b", "a ;b", "a > out", "a >> out", "a 2>&1", "a < in", "echo $(id)",
    "echo `id`", "echo $HOME", "echo ${HOME}", "a\nb", "a\r\nb", "echo 'a|b'", 'echo "x;y"', "echo 'a > b'",
])
def test_parse_line_refuses_shell_syntax_even_in_quotes(text):
    with pytest.raises(CommandError) as e:
        commands.parse_line(text)
    assert e.value.code == "SHELL_SYNTAX"
    assert '["sh", "-c",' in e.value.hint


@pytest.mark.parametrize("text,argv", [
    ("pytest", ["pytest"]),
    ("  pytest   -q  ", ["pytest", "-q"]),
    ("pytest -k 'not slow'", ["pytest", "-k", "not slow"]),
    ('npm run "dev server"', ["npm", "run", "dev server"]),
    ("run --port {port} --out {results}", ["run", "--port", "{port}", "--out", "{results}"]),
    ("pytest -k 'a*b' \"c?[d]\" '(e)' '#f' '~g'", ["pytest", "-k", "a*b", "c?[d]", "(e)", "#f", "~g"]),
    ("echo a\\*b a#b x~ A=1", ["echo", "a*b", "a#b", "x~", "A=1"]),
    ("echo a\\ b", ["echo", "a b"]),
    ("x" * commands.MAX_LINE, ["x" * commands.MAX_LINE]),
])
def test_parse_line_splits_like_a_shell_would(text, argv):
    assert commands.parse_line(text) == argv


@pytest.mark.parametrize("text,code", [
    (None, "EMPTY_COMMAND"), ("", "EMPTY_COMMAND"), ("   ", "EMPTY_COMMAND"), ("''", "EMPTY_COMMAND"), ("x" * (commands.MAX_LINE + 1), "TOO_LONG"),
    ("a\0b", "BAD_CHARACTER"), ("echo 'open", "BAD_QUOTING"), ("run {nope}", "UNKNOWN_PLACEHOLDER"),
])
def test_parse_line_refuses(text, code):
    with pytest.raises(CommandError) as e:
        commands.parse_line(text)
    assert e.value.code == code


# --- lines that only a shell understands keep their old meaning ------------------------------------------------------

@pytest.mark.parametrize("text", [
    "CI=1 npm ci", "  A_1=x make", "PATH+=/x make", "pytest # all", "# nothing", "~/bin/run", "run --out ~/x",
    "pytest tests/*.py", "ls file?.txt", "ls [ab].txt", "(make)", "cd ui", ". ./env", "source env", "export CI",
    "exec make", "! grep x f", "set -e", "ulimit -n 100", "eval make", "ls 'a\\' *.py",
])
def test_a_line_that_needs_a_shell_is_adopted_as_sh_c(store, text):
    propose(store, "test", text)
    assert commands.adopt(store, "p", "test", sha(text), by="local") == ["sh", "-c", text]


# --- what pending offers, set accepts ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "pytest -q", "run {port}", "run {nope}", "run {nope} | tee x", "ls | awk '{print}'", "echo ${port} | cat",
    "x" * (commands.MAX_LINE - 2) + " | y", "echo | " + "x" * (commands.MAX_LINE - 7), "echo {item} | cat",
    "sh -c 'echo {item}'", "env bash -euo pipefail -c 'echo {item}'", "pytest a\ud800", "pytest | a\ud800",
])
def test_whatever_pending_offers_set_accepts_and_runs(store, text):
    try:
        propose(store, "test", text)
    except CommandError:
        assert commands.pending(store, "p") == []
        return
    [offered] = commands.pending(store, "p")
    commands.set(store, "p", "setup", offered["argv"], by="local")
    assert commands.adopt(store, "p", "test", offered["sha256"], by="local") == offered["argv"]
    commands.substitute(offered["argv"], VALUES)


HOSTILE = "x; echo INJECTED"
SCRIPT = "echo {item}"


@pytest.mark.parametrize("argv", [
    ["sh", "-c", SCRIPT], ["bash", "-c", "-", SCRIPT], ["zsh", "-c", "-", SCRIPT], ["bash", "-oc", "pipefail", SCRIPT],
    ["bash", "-oec", "pipefail", SCRIPT], ["sh", "-oc", "nounset", SCRIPT], ["bash", "--rcfile", "/dev/null", "-c", SCRIPT],
    ["bash", "--init-file", "/dev/null", "-c", SCRIPT], ["rbash", "-c", SCRIPT], ["busybox", "ash", "-c", SCRIPT],
    ["env", "-S", "sh -c 'echo {item}'"], ["script", "-qc", SCRIPT, "/dev/null"],
    ["sh", "-c", 'eval "$1"', "sh", "{item}"], ["python3", "-c", "print('{item}')"],
])
def test_a_hostile_value_is_refused_however_the_command_uses_it(argv):
    with pytest.raises(CommandError) as e:
        commands.substitute(argv, {**VALUES, "item": HOSTILE})
    assert e.value.code == "UNSAFE_VALUE"


@pytest.mark.parametrize("value", [
    "", "a b", "a;b", "a|b", "a&b", "$(id)", "`id`", "a'b", 'a"b', "a\\b", "a\nb", "a\n", "a*b", "~x", "{port}",
    "-rf", "--x=1", "\u017c",
])
def test_substitute_accepts_only_safe_values_used_or_not(value):
    with pytest.raises(CommandError) as e:
        commands.substitute(["true"], {"item": value})
    assert e.value.code == "UNSAFE_VALUE"


def test_braces_that_are_the_shells_own_are_left_alone(store):
    argv = ["sh", "-c", "ls | awk '{print}' ${port} ${file} {port}"]
    commands.set(store, "p", "test", argv, by="local")
    assert commands.substitute(argv, VALUES) == ["sh", "-c", "ls | awk '{print}' ${port} ${file} 5173"]
    assert commands.substitute(["echo", "${port}"], VALUES) == ["echo", "${port}"]


@pytest.mark.parametrize("argv", [["run", "{nope}"], ["sh", "-c", "x", "{nope}"], ["bash", "-c", "{nope}"]])
def test_an_unknown_placeholder_outside_a_shell_line_is_refused(store, argv):
    with pytest.raises(CommandError) as e:
        commands.set(store, "p", "test", argv, by="local")
    assert e.value.code == "UNKNOWN_PLACEHOLDER"


def test_adopt_refuses_a_stored_proposal_that_set_would_refuse(store):
    store.execute("INSERT INTO command_proposal (project_id, name, text, argv, sha256, reason, state, created_at,"
                  " updated_at) VALUES ('p', 'test', 'x', '[\"run\", \"{nope}\"]', 'h', 'r', 'pending', 't', 't')")
    with pytest.raises(CommandError) as e:
        commands.adopt(store, "p", "test", "h", by="local")
    assert e.value.code == "UNKNOWN_PLACEHOLDER" and commands.get(store, "p", "test") is None


@pytest.mark.parametrize("step", ["set", "propose"])
def test_a_lone_surrogate_is_refused(store, step):
    with pytest.raises(CommandError) as e:
        if step == "set":
            commands.set(store, "p", "test", ["a\ud800"], by="local")
        else:
            propose(store, "test", "a\ud800")
    assert e.value.code == "BAD_CHARACTER" if step == "propose" else e.value.code == "BAD_ARGV"


def test_a_later_schema_version_does_not_propose_the_old_columns_again(tmp_path, monkeypatch):
    path = tmp_path / "db" / "now.db"
    db.init_db(path)
    c = db.connect(path)
    add_project(c, test="make t")
    c.commit()
    c.close()
    monkeypatch.setattr(db, "SCHEMA_VERSION", db.SCHEMA_VERSION + 1)
    db.init_db(path)
    c = db.connect(path)
    assert commands.pending(c, "p") == []
    c.close()


# --- substitute --------------------------------------------------------------------------------------------------

VALUES = {"port": "5173", "item": "AC-3", "results": "/tmp/r.json", "evidence": "/tmp/ev"}


@pytest.mark.parametrize("argv,expected", [
    (["serve", "--port", "{port}"], ["serve", "--port", "5173"]),
    (["check", "{item}"], ["check", "AC-3"]),
    (["check", "--out={results}"], ["check", "--out=/tmp/r.json"]),
    (["check", "{evidence}/shots"], ["check", "/tmp/ev/shots"]),
    (["x", "{port}:{port}"], ["x", "5173:5173"]),
    (["find", ".", "-exec", "rm", "{}", ";"], ["find", ".", "-exec", "rm", "{}", ";"]),
    (["node", "-e", '{"a": 1}'], ["node", "-e", '{"a": 1}']),
    (["x", "{Port}"], ["x", "{Port}"]),
])
def test_substitute_replaces_each_placeholder_per_element(argv, expected):
    assert commands.substitute(argv, VALUES) == expected


def test_substitute_does_no_quoting_and_no_shell_expansion():
    values = {"item": "A-1", "results": "/tmp/r_1.json"}
    assert commands.substitute(["check", "{item}", "{results}", "$(id)", "$HOME"], values) == [
        "check", "A-1", "/tmp/r_1.json", "$(id)", "$HOME"]


@pytest.mark.parametrize("argv,mapping,code", [
    (["x", "{nope}"], VALUES, "UNKNOWN_PLACEHOLDER"),
    (["x", "--a={item}{nope}"], VALUES, "UNKNOWN_PLACEHOLDER"),
    (["x", "{port}"], {"item": "a"}, "MISSING_VALUE"),
    (["x"], {"nope": "a"}, "UNKNOWN_PLACEHOLDER"),
])
def test_substitute_refuses(argv, mapping, code):
    with pytest.raises(CommandError) as e:
        commands.substitute(argv, mapping)
    assert e.value.code == code


# --- catch-up for values synced after the store arrived ----------------------------------------------------------

def test_commands_synced_before_sync_proposed_them_are_proposed_on_upgrade(tmp_path):
    path = tmp_path / "db" / "old.db"
    db.init_db(path)
    c = db.connect(path)
    add_project(c, setup="make setup", test="make test new")
    add_role(c, "builder", "make eval")
    add_role(c, "qa", "make qa")
    # as left by the upgrade to 29: an adopted setup, a test proposal from before the value changed
    commands.propose(c, "p", "setup", "make setup", source_file=None, source_commit=None, reason="r")
    commands.adopt(c, "p", "setup", sha("make setup"), by="local")
    commands.set(c, "p", "setup", ["make", "other"], by="local")
    commands.propose(c, "p", "test", "make test", source_file=None, source_commit=None, reason="r")
    commands.propose(c, "p", "eval:qa", "make qa", source_file=None, source_commit=None, reason="r")
    c.execute("DELETE FROM schema_version")
    c.execute("INSERT INTO schema_version VALUES (29)")
    c.commit()
    c.close()
    db.init_db(path)
    c = db.connect(path)
    assert {p["name"]: p["text"] for p in commands.pending(c, "p")} == {
        "test": "make test new", "eval:builder": "make eval", "eval:qa": "make qa"}
    assert commands.get(c, "p", "setup") == ["make", "other"]
    c.close()


# --- what the repository offers, filled in on upgrade ------------------------------------------------------------

def test_the_upgrade_fills_what_the_repository_offers(tmp_path):
    """Until the next sync, a waiting, a refused and a dropped command must look as they are."""
    path = tmp_path / "db" / "old.db"
    db.init_db(path)
    c = db.connect(path)
    add_project(c, setup="make setup", test="run {nope}")
    add_role(c, "builder", "make eval")
    add_role(c, "Bad_Role", "make eval")
    for name in ("acceptance", "eval:gone"):
        commands.propose(c, "p", name, "make x", source_file=None, source_commit=None, reason="r")
        commands.adopt(c, "p", name, sha("make x"), by="local")
    add_project(c, "q")
    for pid in ("p", "q"):  # the newest acceptance text is one the repository took back
        commands.propose(c, pid, "acceptance", "make old", source_file=None, source_commit=None, reason="r")
        commands.withdraw(c, pid, "acceptance")
    c.execute("DROP TABLE repo_command")
    c.execute("DELETE FROM schema_version")
    c.execute("INSERT INTO schema_version VALUES (30)")
    c.commit()
    c.close()
    db.init_db(path)
    c = db.connect(path)
    assert "not accepted yet" in commands.waiting(c, "p", "setup")
    assert "cannot be used" in commands.waiting(c, "p", "test")
    assert "not accepted yet" in commands.waiting(c, "p", "eval:builder")
    assert [(s["name"], s["code"]) for s in commands.skipped(c, "p")] == [
        ("test", "UNKNOWN_PLACEHOLDER"), ("eval:Bad_Role", "UNKNOWN_COMMAND")]
    assert {a["name"]: a["dropped"] for a in commands.accepted(c, "p")} == {"acceptance": False, "eval:gone": True}
    assert [tuple(r) for r in c.execute("SELECT project_id, text FROM repo_command WHERE name = 'acceptance'")] == [
        ("p", "make x")]
    c.close()
