"""The next-step answer of a project whose Build work is all done: what was built, what the lead decided and the
command to try it."""

import json

import pytest

from moshpit.events import EventBus
from moshpit.flow import next_action, po
from moshpit.gates import approvals
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.command_store import set_command
from tests import task_helpers as tasks


@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    set_command(conn, "test", "true")  # without one the card asks for it
    conn.commit()
    return "demo"


def task(conn, title, status="done", pr=None):
    tid = tasks.create_task(conn, "demo", title, actor_id="t")
    conn.execute("UPDATE task SET status = ?, pr_number = ?, pr_url = ? WHERE id = ?",
                 (status, pr, f"https://github.com/o/r/pull/{pr}" if pr else None, tid))
    conn.commit()
    return tid


def decide(conn, repo, question, answer="yes", by="lead (autonomous)", **kw):
    d = po.add(conn, {"id": "demo", "repo_path": str(repo)}, question, answer, by=by, **kw)
    conn.commit()
    return d["id"]


def lead_signed(conn, phase, by="lead"):
    n = conn.execute("SELECT COUNT(*) FROM approval").fetchone()[0] + 1
    conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, payload, configured_mode, mode, status,"
                 " decider_kind, created_at) VALUES ('demo', ?, ?, 'phase', 'Sign', ?, 'lead', 'lead', 'approved', ?, ?)",
                 (f"AP-{n}", f"u-{n}", json.dumps({"phase_id": phase}), by, "2026-01-01T00:00:00+00:00"))
    conn.commit()


def test_all_done_says_what_was_built(conn, pid):
    one = task(conn, "Read the CSV file", pr=12)
    two = task(conn, "Sum per category")
    task(conn, "Dropped idea", status="cancelled")
    out = next_action.compute(conn, pid)
    act = out["action"]
    assert (act["kind"], act["title"], act["detail"], act["do"]) == ("idle", "Built: 2 of 2 tasks are done", "", "plan_more")
    assert out["done"]["tasks"] == [
        {"id": one, "title": "Read the CSV file", "pr_number": 12, "pr_url": "https://github.com/o/r/pull/12"},
        {"id": two, "title": "Sum per category", "pr_number": None, "pr_url": None}]
    assert out["done"] | {"tasks": 0} == {"tasks": 0, "decisions": [], "signed": [], "try_it": None}


def test_one_task_is_counted_in_the_singular(conn, pid):
    task(conn, "Read the CSV file")
    assert next_action.compute(conn, pid)["action"]["title"] == "Built: 1 of 1 task is done"


@pytest.mark.parametrize("statuses", [[], ["cancelled"], ["done", "backlog"], ["done", "ready"]])
def test_without_done_work_or_with_open_work_there_is_no_summary(conn, pid, statuses):
    for s in statuses:
        task(conn, "A task", status=s)
    out = next_action.compute(conn, pid)
    assert out.get("done") is None and not out["action"]["title"].startswith("Built")


def test_an_open_question_comes_before_the_summary(conn, pid):
    task(conn, "A task")
    approvals.raise_gate(conn, EventBus(), pid, "question", "Which one?", payload={"question": "Which one?"})
    conn.commit()
    out = next_action.compute(conn, pid)
    assert out.get("done") is None and out["action"]["kind"] == "answer"


def test_only_what_the_lead_answered_and_still_holds_is_listed_newest_first(conn, pid, repo):
    task(conn, "A task")
    old = decide(conn, repo, "Old?")
    decide(conn, repo, "Mine?", by="human")
    decide(conn, repo, "Signing the design gate: notes and picks", asked_by="moshpit")
    replaced = decide(conn, repo, "Replaced?")
    decide(conn, repo, "Replaced?", by="human", replaces=replaced)
    new = decide(conn, repo, "New?", answer="Read the file as UTF-8.")
    got = next_action.compute(conn, pid)["done"]["decisions"]
    assert got == [{"id": new, "question": "New?", "answer": "Read the file as UTF-8."},
                   {"id": old, "question": "Old?", "answer": "yes"}]


@pytest.mark.parametrize("signed,expected", [
    ([("discovery", "lead"), ("design", "lead")], ["Discovery", "Design"]),
    ([("discovery", "human"), ("design", "lead")], ["Design"]),
    ([("discovery", "lead"), ("discovery", "human")], []),  # the newest signature counts
])
def test_the_phases_the_lead_signed_are_named(conn, pid, signed, expected):
    task(conn, "A task")
    for phase, by in signed:
        lead_signed(conn, phase, by)
    assert next_action.compute(conn, pid)["done"]["signed"] == expected


def mobile_url(repo, url):
    f = repo / ".moshpit" / "project.yaml"
    f.write_text(f.read_text() + f"\nmobile_check:\n  url: {json.dumps(url)}\n")


def try_it(conn, pid, line):
    task(conn, "A task")
    set_command(conn, "mobile_start", line)
    return next_action.compute(conn, pid)["done"]["try_it"]


def test_try_it_gives_the_accepted_command_with_a_port_its_address_and_the_folder(conn, pid, repo):
    mobile_url(repo, "http://127.0.0.1:{port}/app")
    assert try_it(conn, pid, "npm run dev -- --port {port}") == {
        "command": "npm run dev -- --port 8000", "address": "http://127.0.0.1:8000/app", "folder": str(repo)}


def test_the_accepted_setup_command_is_the_first_line(conn, pid):
    set_command(conn, "setup", "npm ci")
    assert try_it(conn, pid, "npm run dev -- --port {port}")["command"] == "npm ci\nnpm run dev -- --port 8000"


def test_a_setup_command_with_something_to_fill_in_leaves_try_it_out(conn, pid):
    set_command(conn, "setup", "true")
    conn.execute("UPDATE project_command SET argv = ? WHERE name = 'setup'", ('["install", "{item}"]',))
    assert try_it(conn, pid, "serve {port}") is None


@pytest.mark.parametrize("name", ["start", "setup"])
@pytest.mark.parametrize("left", ["{host}", "{HOST}", "{data-dir}", "{db2}"])
def test_a_name_left_unfilled_in_a_shell_line_leaves_try_it_out(conn, pid, name, left):
    if name == "setup":
        set_command(conn, "setup", f"sh -c 'install --from {left}'")
    line = f"serve --port {{port}} {left}" if name == "start" else "serve --port {port}"
    assert try_it(conn, pid, f"sh -c '{line}'") is None


def test_a_shell_variable_and_braces_that_name_nothing_stay_as_they_are(conn, pid):
    shown = try_it(conn, pid, "serve --port {port} --host ${HOST} {} {a,b}")  # a shell line: it has a $
    assert shown["command"] == "sh -c 'serve --port 8000 --host ${HOST} {} {a,b}'"


def test_a_command_without_a_port_has_no_address(conn, pid, repo):
    mobile_url(repo, "http://127.0.0.1:{port}/")
    assert try_it(conn, pid, "python3 expenses.py 'my data.csv'") == {
        "command": "python3 expenses.py 'my data.csv'", "address": None, "folder": str(repo)}


@pytest.mark.parametrize("url", ["http://example.com:{port}/", "javascript://localhost:{port}/%0aalert(1)",
                                 "ftp://127.0.0.1:{port}/", "http://127.0.0.1:3000/", ""])
def test_an_address_that_is_not_this_computer_on_that_port_is_left_out(conn, pid, repo, url):
    mobile_url(repo, url)
    assert try_it(conn, pid, "serve {port}")["address"] is None


@pytest.mark.parametrize("text", [b"mobile_check: [1]\n", b"\xff\xfe", b"a: [\n"],
                         ids=["mobile_check a list", "not utf-8", "not yaml"])
def test_a_project_file_that_cannot_say_the_address_leaves_it_out(conn, pid, repo, text):
    (repo / ".moshpit" / "project.yaml").write_bytes(text)
    assert try_it(conn, pid, "serve {port}") == {"command": "serve 8000", "address": None, "folder": str(repo)}


def test_a_decisions_file_that_cannot_be_read_lists_no_decision(conn, pid, repo):
    task(conn, "A task")
    (repo / po.FILE).write_bytes(b"\xff\xfe")
    assert next_action.compute(conn, pid)["done"]["decisions"] == []


def test_a_command_with_something_else_to_fill_in_is_not_shown(conn, pid):
    task(conn, "A task")
    set_command(conn, "mobile_start", "serve {port}")
    conn.execute("UPDATE project_command SET argv = ? WHERE name = 'mobile_start'", ('["serve", "{item}"]',))
    conn.commit()
    assert next_action.compute(conn, pid)["done"]["try_it"] is None


def test_the_test_command_is_never_offered_to_try_it(conn, pid):
    task(conn, "A task")
    set_command(conn, "test", "pytest -q")
    assert next_action.compute(conn, pid)["done"]["try_it"] is None
