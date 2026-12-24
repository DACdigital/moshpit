import re

import pytest

from moshpit import audit, commands
from moshpit.loader import LoadError, load_definition
from moshpit.sync import ProjectExists, sync_project
from moshpit.template import head_commit, write_template
from tests.conftest import run_git


def count(conn, table):
    return conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]


def test_sync_fills_tables(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    p = conn.execute("SELECT * FROM project").fetchone()
    assert p["id"] == "demo" and p["synced_commit"] == head_commit(repo)
    assert p["max_parallel_agents"] == 6 and p["queue_at"] == 0.85
    assert p["autonomy"] == "supervised" and p["lead_role"] == "lead"
    assert p["current_phase"] == "discovery"
    assert count(conn, "phase") == 3 and count(conn, "role") == 16
    assert count(conn, "agent") == 16 and count(conn, "rule_set") == 3 and count(conn, "gate_rule") > 5
    phases = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM phase")}
    assert phases == {"discovery": "active", "design": "pending", "build": "pending"}
    assert conn.execute("SELECT mcp_servers FROM role WHERE id='qa'").fetchone()[0] == "[]"


def test_resync_keeps_runtime_state_and_updates_cache(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    conn.execute("UPDATE agent SET status='running', step='busy' WHERE id='A-05'")
    conn.execute("UPDATE phase SET status='done' WHERE id='discovery'")
    f = repo / ".moshpit" / "rules" / "process.md"
    f.write_text("- new rule\n")
    sync_project(conn, repo)
    assert conn.execute("SELECT status, step FROM agent WHERE id='A-05'").fetchone()[:] == ("running", "busy")
    assert conn.execute("SELECT status FROM phase WHERE id='discovery'").fetchone()[0] == "done"
    assert conn.execute("SELECT body FROM rule_set WHERE id='process'").fetchone()[0] == "- new rule"
    assert count(conn, "agent") == 16


def test_bad_files_change_nothing(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    (repo / ".moshpit" / "project.yaml").write_text("name: [unclosed\n")
    with pytest.raises(LoadError):
        sync_project(conn, repo)
    assert count(conn, "role") == 16


def test_other_repo_with_same_id_is_refused(conn, repo, tmp_path):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    from tests.conftest import run_git
    other = tmp_path / "other"
    other.mkdir()
    run_git(other, "init", "-q", "-b", "main")
    write_template(other, "Demo")
    with pytest.raises(ProjectExists):
        sync_project(conn, other)


def test_lead_avg_context_max_loads_and_syncs(conn, repo):
    write_template(repo, "Demo")
    y = repo / ".moshpit" / "project.yaml"
    y.write_text(y.read_text() + "lead:\n  avg_context_max: 90000\n")
    from moshpit.loader import load_definition
    assert load_definition(repo).project.lead.avg_context_max == 90000
    import subprocess
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "lead limit"], check=True)
    sync_project(conn, repo)


# --- command values become proposals -----------------------------------------------------------------------------

def offered(conn, pid="demo"):
    return {p["name"]: (p["text"], p["source_file"], p["source_commit"]) for p in commands.pending(conn, pid)}


def write_commands(repo, project="", role=None):
    """project.yaml gets these extra lines, the agentic engineer this eval_command (both replace earlier ones)."""
    y = repo / ".moshpit" / "project.yaml"
    kept = [x for x in y.read_text().splitlines() if not x.startswith(("setup_command:", "test_command:",
                                                                       "acceptance_command:"))]
    y.write_text("\n".join(kept) + "\n" + project)
    r = repo / ".moshpit" / "roles" / "agentic-engineer.md"
    text = re.sub(r"(?m)^eval_command:.*\n", "", r.read_text())
    if role is not None:
        text = text.replace("---\n", f"---\neval_command: {role}\n", 1)
    r.write_text(text)


def refusals(conn):
    items, _ = audit.list_events(conn, "demo", limit=500)
    return [e["detail"] for e in reversed(items) if e["action"] == "command.refused"]


def test_sync_proposes_every_repository_command_and_stores_none(conn, repo):
    write_template(repo, "Demo")
    write_commands(repo, "setup_command: uv sync\ntest_command: pytest -q | tee out\n"
                         "acceptance_command: run {item} {results}\n"
                         "mobile_check: {start_command: 'serve {port}', url: 'http://127.0.0.1:{port}/'}\n",
                   role="scripts/eval.sh")
    run_git(repo, "commit", "-qam", "commands")
    sync_project(conn, repo)
    head = head_commit(repo)
    assert offered(conn) == {
        "setup": ("uv sync", ".moshpit/project.yaml", head),
        "test": ("pytest -q | tee out", ".moshpit/project.yaml", head),
        "acceptance": ("run {item} {results}", ".moshpit/project.yaml", head),
        "mobile_start": ("serve {port}", ".moshpit/project.yaml", head),
        "eval:agentic-engineer": ("scripts/eval.sh", ".moshpit/roles/agentic-engineer.md", head),
    }
    assert [commands.get(conn, "demo", n) for n in offered(conn)] == [None] * 5
    p = conn.execute("SELECT setup_command, test_command FROM project").fetchone()
    assert (p["setup_command"], p["test_command"]) == (None, None)  # the old columns are not written


def test_resync_proposes_only_what_differs_from_the_operators_command(conn, repo):
    write_template(repo, "Demo")
    write_commands(repo, "test_command: pytest\n")
    sync_project(conn, repo)
    commands.adopt(conn, "demo", "test", commands.text_sha256("pytest"), by="local")
    conn.commit()
    sync_project(conn, repo)
    assert offered(conn) == {}
    write_commands(repo, "test_command: pytest -x\n")
    sync_project(conn, repo)
    assert offered(conn)["test"][0] == "pytest -x"
    assert commands.get(conn, "demo", "test") == ["pytest"]


@pytest.mark.parametrize("gone", ["", "setup_command: '   '\n"])
def test_a_command_removed_from_the_repository_withdraws_its_proposal(conn, repo, gone):
    write_template(repo, "Demo")
    write_commands(repo, "setup_command: make setup\n", role="make eval")
    sync_project(conn, repo)
    assert set(offered(conn)) == {"setup", "eval:agentic-engineer"}
    commands.propose(conn, "demo", "mobile_start", "npm start", source_file=None, source_commit=None, reason="x")
    conn.commit()
    write_commands(repo, gone)
    sync_project(conn, repo)
    assert offered(conn) == {}
    assert refusals(conn) == []  # a blank value is no command, not a bad one
    with pytest.raises(commands.CommandError):
        commands.adopt(conn, "demo", "setup", commands.text_sha256("make setup"), by="local")


def test_text_that_cannot_be_a_command_is_audited_once_and_sync_goes_on(conn, repo):
    write_template(repo, "Demo")
    write_commands(repo, "test_command: make test\n")
    sync_project(conn, repo)
    write_commands(repo, "setup_command: make setup\ntest_command: run {nope}\n")
    sync_project(conn, repo)
    sync_project(conn, repo)
    assert list(offered(conn)) == ["setup"]  # the earlier test proposal is no longer what the repository says
    assert [(r["name"], r["code"], r["source_file"]) for r in refusals(conn)] == [
        ("test", "UNKNOWN_PLACEHOLDER", ".moshpit/project.yaml")]
    write_commands(repo, "test_command: run {other}\n")
    sync_project(conn, repo)
    assert len(refusals(conn)) == 2


@pytest.mark.parametrize("value,code", [
    ('"a\\0b"', "BAD_CHARACTER"),
    ("x" * 9000, "TOO_LONG"),
    ("\"echo 'a\"", "BAD_QUOTING"),
    ('"\\ud800"', "BAD_CHARACTER"),  # a lone surrogate: no strict encoding takes it
], ids=["nul", "too-long", "open-quote", "lone-surrogate"])
def test_every_refused_text_is_audited_and_sync_goes_on(conn, repo, value, code):
    write_template(repo, "Demo")
    write_commands(repo, f"acceptance_command: {value}\n")
    sync_project(conn, repo)
    sync_project(conn, repo)
    assert [(r["name"], r["code"]) for r in refusals(conn)] == [("acceptance", code)]
    assert offered(conn) == {}


def test_each_of_two_bad_commands_is_audited_once_per_text(conn, repo):
    write_template(repo, "Demo")
    write_commands(repo, "setup_command: run {nope}\ntest_command: run {other}\n")
    sync_project(conn, repo)
    write_commands(repo, "setup_command: run {nope}\ntest_command: run {third}\n")
    sync_project(conn, repo)
    sync_project(conn, repo)
    assert [r["name"] for r in refusals(conn)] == ["setup", "test", "test"]


@pytest.mark.parametrize("key", ["setup_command", "test_command", "eval_command"])
def test_a_command_with_a_lone_surrogate_does_not_break_sync_and_is_shown(conn, repo, key):
    write_template(repo, "Demo")
    bad = '"a\\ud800"'
    write_commands(repo, "" if key == "eval_command" else f"{key}: {bad}\n", role=bad if key == "eval_command" else None)
    sync_project(conn, repo)
    [s] = commands.skipped(conn, "demo")
    assert (s["text"], s["code"]) == ("a\\ud800", "BAD_CHARACTER")


def test_sync_remembers_what_the_repository_offers_now(conn, repo):
    write_template(repo, "Demo")
    write_commands(repo, "setup_command: make setup\ntest_command: make test\n")
    sync_project(conn, repo)
    for name in ("setup", "test"):
        commands.adopt(conn, "demo", name, commands.text_sha256(f"make {name}"), by="local")
    conn.commit()
    write_commands(repo, "test_command: make test\n")
    sync_project(conn, repo)
    assert {a["name"]: a["dropped"] for a in commands.accepted(conn, "demo")} == {"setup": True, "test": False}
    write_commands(repo, "test_command: run {nope}\n")
    sync_project(conn, repo)
    commands.remove(conn, "demo", "test", by="local")
    assert "cannot be used" in commands.waiting(conn, "demo", "test")
    write_commands(repo)
    sync_project(conn, repo)
    assert commands.waiting(conn, "demo", "test") is None and commands.skipped(conn, "demo") == []


def test_a_failed_sync_gives_its_lock_back_and_keeps_the_callers_transaction(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    (repo / ".moshpit" / "project.yaml").write_text("[")
    with pytest.raises(LoadError):
        sync_project(conn, repo)
    assert not conn.in_transaction
    conn.execute("UPDATE agent SET step = 'busy' WHERE id = 'A-05'")
    with pytest.raises(LoadError):
        sync_project(conn, repo)
    assert conn.in_transaction and conn.execute("SELECT step FROM agent WHERE id = 'A-05'").fetchone()[0] == "busy"


def test_the_commit_is_checked_against_the_text_that_was_loaded(conn, repo):
    write_template(repo, "Demo")
    write_commands(repo, "setup_command: make setup\n", role="make eval")
    definition = load_definition(repo)
    run_git(repo, "checkout", "-q", "--", ".moshpit")  # the files are back to HEAD before the sync looks again
    sync_project(conn, repo, definition=definition)
    assert offered(conn) == {
        "setup": ("make setup", ".moshpit/project.yaml", None),
        "eval:agentic-engineer": ("make eval", ".moshpit/roles/agentic-engineer.md", None),
    }


@pytest.mark.parametrize("at_head", [b"", b"#\xff not UTF-8\n"], ids=["edited", "head-is-not-utf-8"])
def test_a_proposal_names_a_commit_only_when_that_commit_holds_the_file(conn, repo, at_head):
    write_template(repo, "Demo")
    write_commands(repo, role="make eval")
    y = repo / ".moshpit" / "project.yaml"
    valid = y.read_bytes()
    y.write_bytes(valid + at_head)
    run_git(repo, "commit", "-qam", "commands")
    y.write_bytes(valid + b"setup_command: make setup\n")
    sync_project(conn, repo)
    assert offered(conn) == {
        "setup": ("make setup", ".moshpit/project.yaml", None),
        "eval:agentic-engineer": ("make eval", ".moshpit/roles/agentic-engineer.md", head_commit(repo)),
    }
