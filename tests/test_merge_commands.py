"""The acceptance and mobile start commands run from the command store only, like setup, test and eval."""

import ast
import copy
import json
import os
import re
import shutil
import threading
from pathlib import Path

import pytest
import yaml

from moshpit import audit, commands, sandbox, stops
from moshpit.flow import acceptance, checks, mobilecheck, next_action
from moshpit.gates.errors import GateError
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.command_store import accept, set_command
from tests.flow_env import GOOD_ADD, PLAN, builder, commit_in
from tests.test_approvals import set_rules
from tests.test_acceptance import RUNNER, S1, S2, approve_all, merge_tests_by_hand, scenario_gates, writes_tests
from tests.test_policy_settings import UI

WHERE = "'Commands to review' on the project home page"
MOBILE = {"start_command": "serve-app {port}", "url": "http://127.0.0.1:{port}/"}
ACCEPTED = {"setup": "accepted-setup", "test": "python3 check.py", "eval:backend-dev": "python3 check.py eval",
            "acceptance": "python3 fake_accept.py {item} {results} {evidence}", "mobile_start": "serve-app {port}"}
UI_PLAN = copy.deepcopy(PLAN)
UI_PLAN["milestones"][0]["items"][0]["tasks"][0]["owns"] = ["ui/add.py"]  # a frontend task: it gets the mobile check


@pytest.fixture
def ran(monkeypatch):
    """(kind, command) of everything that reaches the runner. Setup (no network here) and the app and browser of the
    mobile check are only recorded; the rest runs."""
    calls: list[tuple[str, str]] = []
    real = sandbox.run_project_command

    def run(cmd, *, kind, **kw):
        calls.append((kind, " ".join(cmd) if isinstance(cmd, list) else cmd))
        if kind == "setup":
            return sandbox.RunResult(0, "")
        return real(cmd, kind=kind, **kw)
    def beside(app, check, launcher, *, kind, input_data, **kw):
        calls.append((kind, " ".join(app)))
        nonce = json.loads(input_data)["nonce"]
        return sandbox.RunResult(0, json.dumps({"status": "pass", "message": "", "findings": [], "nonce": nonce}))
    monkeypatch.setattr(sandbox, "run_project_command", run)
    monkeypatch.setattr(sandbox, "run_beside", beside)
    monkeypatch.setattr(sandbox, "network_refusal", lambda: None)
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    return calls


@pytest.fixture
def f(build_api):
    client, flow = build_api(acceptance=True)
    with client:
        (flow.repo / "ui").mkdir()
        commit_in(flow.repo, {"fake_accept.py": RUNNER, "add.py": GOOD_ADD, "ui/README": "the app"}, "runner")

        async def po(client, text, tools):
            await tools.scenarios_write("R-1", [S1, S2], None)
        flow.script.on["po-agent"] = po
        yield flow


def repo_says(f, lines):
    """These commands in the committed files of the repository: {name: line}."""
    y = f.repo / ".moshpit" / "project.yaml"
    data = yaml.safe_load(y.read_text())
    for name, line in lines.items():
        if name == "mobile_start":
            data["mobile_check"] = {**MOBILE, "start_command": line}
        elif name.startswith("eval:"):
            role = f.repo / ".moshpit" / "roles" / f"{name[5:]}.md"
            role.write_text(role.read_text().replace("---\n", f"---\neval_command: {line}\n", 1))
        else:
            data[f"{name}_command"] = line
    y.write_text(yaml.safe_dump(data))
    f.git("commit", "-qam", "commands")


def operator_accepts(f, lines):
    with f.c.app.state.flow.conn() as c:
        for name, line in lines.items():
            set_command(c, name, line)


def ready_to_merge(f):
    """The builder's task, reviewed, with the item's acceptance tests on main. Asking for its merge runs everything."""
    f.script.on["reviewer"] = approve_all
    f.script.on["backend-dev"] = builder({"ui/add.py": GOOD_ADD})
    f.script.on["test-agent"] = writes_tests({"S1": "pass", "S2": "pass"})
    f.plan_and_approve_specs(UI_PLAN)
    f.ok(f.decide(f.until(lambda: scenario_gates(f), "the scenarios gate")[0]["id"]))
    for tid in ("T-1", "T-2"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.wait_task(tid, "review")
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"the review of {tid}")
    merge_tests_by_hand(f)
    return "T-1"


def refused(f, tid):
    r = f.post(f"/tasks/{tid}/merge-request")
    assert r.status_code == 409, r.text
    return r.json()["error"]["code"], r.json()["error"]["message"]


def test_a_command_changed_in_the_repository_does_not_run_in_a_task_or_in_the_merge_check(f, ran):
    operator_accepts(f, ACCEPTED)
    repo_says(f, {name: f"changed-{name.split(':')[0]} {{item}}" if name == "acceptance" else f"changed-{name.split(':')[0]}"
                  for name in ACCEPTED})
    f.ok(f.post("/sync"))  # every changed command now waits for the operator
    with f.c.app.state.flow.conn() as c:
        assert {p["name"] for p in commands.pending(c, "demo")} >= set(ACCEPTED)
    tid = ready_to_merge(f)
    assert f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["gate"] == "merge"
    assert [c for c in ran if "changed-" in c[1]] == []
    for kind, line in (("setup", "accepted-setup"), ("test", "python3 check.py"), ("test", "python3 check.py eval"),
                       ("merge_check", "python3 check.py"), ("acceptance", "python3 fake_accept.py R-1"),
                       ("mobile", "serve-app ")):
        assert any(k == kind and line in cmd for k, cmd in ran), (kind, ran)


@pytest.mark.parametrize("name,kind", [("acceptance", "acceptance"), ("mobile_start", "mobile")])
def test_the_merge_waits_until_the_operator_accepts_the_command(f, ran, name, kind):
    label = name.replace("_", " ")
    own = {"acceptance": ACCEPTED["acceptance"]} if name == "mobile_start" else {}  # else acceptance would wait first
    operator_accepts(f, {"test": ACCEPTED["test"], **own})
    tid = ready_to_merge(f)
    repo_says(f, {name: ACCEPTED[name]})
    assert refused(f, tid) == ("COMMAND_NOT_ACCEPTED", f"moshpit has not read the {label} command from the repository "
                                                       f"yet. Sync the project, then accept it under {WHERE}.")
    f.ok(f.post("/sync"))
    assert refused(f, tid) == ("COMMAND_NOT_ACCEPTED",
                               f"The {label} command from the repository is not accepted yet. Accept it under {WHERE}.")
    assert not [c for c in ran if c[0] in (kind, "merge_check") and "fake_accept" in c[1]] and f.approvals("merge") == []
    with f.c.app.state.flow.conn() as c:
        accept(c)
    if name == "mobile_start":  # moshpit's own acceptance command needs a real test there
        operator_accepts(f, {"acceptance": ACCEPTED["acceptance"]})
    f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    assert [k for k, _ in ran].count(kind) == 1


def test_after_an_approving_review_the_home_card_says_what_to_accept_and_a_retry_goes_on(f, ran):
    operator_accepts(f, ACCEPTED)
    tid = ready_to_merge(f)
    repo_says(f, {"mobile_start": "serve-app {port} --new"})
    f.ok(f.post("/sync"))
    with f.c.app.state.flow.conn() as c:
        commands.remove(c, "demo", "mobile_start", by="po")
        c.commit()
    f.c.portal.call(f.c.app.state.flow._auto_merge_request, "demo", tid)
    f.wait_task(tid, "stuck")
    action = f.get("/next").json()["action"]
    assert (f"The mobile start command from the repository is not accepted yet. Accept it under {WHERE}. "
            "Then retry the review.") in action["detail"]
    assert action["retry_task"] == tid
    with f.c.app.state.flow.conn() as c:
        accept(c)
    f.ok(f.post(f"/tasks/{tid}/retry-review"))
    f.wait_task(tid, "review")


@pytest.mark.parametrize("gone", ["folder", "path"])
def test_without_the_worktree_there_is_no_merge_gate_and_nothing_is_called_passed(f, ran, gone):
    operator_accepts(f, ACCEPTED)
    tid = ready_to_merge(f)
    before = len(ran)
    with f.c.app.state.flow.conn() as c:
        wt = Path(c.execute("SELECT worktree_path FROM task WHERE id = ?", (tid,)).fetchone()[0])
        if gone == "path":
            c.execute("UPDATE task SET worktree_path = NULL WHERE id = ?", (tid,))
            c.commit()
    if gone == "folder":
        shutil.rmtree(wt)
    code, said = refused(f, tid)
    assert code == "NO_WORKTREE" and f"task {tid}" in said and "merge check" in said
    assert f.approvals("merge") == [] and len(ran) == before
    checked = f.post(f"/tasks/{tid}/checks/run")  # asking for the checks alone: the same refusal, nothing recorded
    assert checked.status_code == 409 and checked.json()["error"]["code"] == "NO_WORKTREE" and len(ran) == before


def test_the_card_of_a_missing_worktree_gives_a_command_that_brings_the_task_back(f, ran):
    operator_accepts(f, ACCEPTED)
    tid = ready_to_merge(f)
    shutil.rmtree(f.repo / ".worktrees" / tid)
    f.c.portal.call(f.c.app.state.flow._auto_merge_request, "demo", tid)
    f.wait_task(tid, "stuck")
    action = f.get("/next").json()["action"]
    assert action["retry_task"] == tid and "Bring the worktree folder back, then retry the review." in action["detail"]
    line = re.search(r"run: git (worktree add -f \S+ \S+?)\. ", action["detail"])
    assert line, action["detail"]
    f.git(*line[1].split())
    before = [kind for kind, _ in ran].count("merge_check")
    f.ok(f.post(f"/tasks/{tid}/retry-review"))
    f.until(lambda: f.approvals("merge"), "the merge gate after the retry")
    assert [kind for kind, _ in ran].count("merge_check") == before + 1
    assert len(f.get(f"/tasks/{tid}/checks").json()["reviews"]) == 1


def test_an_open_merge_gate_stays_the_answer_when_the_worktree_goes(f, ran):
    operator_accepts(f, ACCEPTED)
    tid = ready_to_merge(f)
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["id"]
    shutil.rmtree(f.repo / ".worktrees" / tid)
    assert f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["id"] == gate


def test_a_gate_raised_by_another_request_at_the_last_moment_is_the_answer_and_no_second_check_runs(f, ran, monkeypatch):
    operator_accepts(f, ACCEPTED)
    tid = ready_to_merge(f)
    flow, real, other = f.c.app.state.flow, checks.require_worktree, []

    def another_request_first(*a):  # after the first look for an open gate, before this request has the marker
        monkeypatch.setattr(checks, "require_worktree", real)
        with flow.conn() as c:
            other.append(flow.request_merge(c, "demo", tid)["approval"]["id"])
        return real(*a)
    before = [kind for kind, _ in ran].count("merge_check")
    monkeypatch.setattr(checks, "require_worktree", another_request_first)
    assert [f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["id"]] == other
    assert len(f.approvals("merge")) == 1 and [kind for kind, _ in ran].count("merge_check") == before + 1


# what the merge check gets ------------------------------------------------------------------------------------------

@pytest.fixture
def merge_commands(conn, repo):
    """merge_commands() for a frontend task with acceptance scenarios; `**settings` go into project.yaml."""
    write_template(repo, "Demo")
    sync_project(conn, repo)
    set_command(conn, "test", "python3 -m pytest")
    base = (repo / ".moshpit" / "project.yaml").read_text()

    def go(**settings):
        (repo / ".moshpit" / "project.yaml").write_text(base + yaml.safe_dump(settings) if settings else base)
        project = {"id": "demo", "repo_path": str(repo)}
        spec = {"item": "R-1", "offers_command": acceptance.settings(project)["offers_command"]}
        return checks.merge_commands(conn, project, {"id": "T-1", "role_id": "frontend-dev"}, spec)
    return go


def test_a_project_that_offers_no_command_gets_the_runner_of_its_tests_and_a_warning(merge_commands, conn):
    set_command(conn, "test", "python3 -m pytest -q --ignore=tests/acceptance")  # the flags of the tests stay behind
    out = merge_commands()
    assert out["acceptance_spec"]["command"] == acceptance.default_command(["python3", "-m", "pytest"])
    assert out["mobile_spec"]["config"] is None and "not configured" in out["mobile_spec"]["warnings"][0]
    for half in ({"url": "http://127.0.0.1:{port}/"}, {"start_command": "serve-app {port}"}):  # one without the other
        out = merge_commands(mobile_check=half)
        assert out["mobile_spec"]["config"] is None and "not configured" in out["mobile_spec"]["warnings"][0]


def test_the_accepted_commands_stay_when_the_repository_drops_its_own(merge_commands, conn):
    set_command(conn, "acceptance", "run {item}")
    set_command(conn, "mobile_start", "serve {port}")
    out = merge_commands(mobile_check={"url": "http://127.0.0.1:{port}/"})
    assert out["acceptance_spec"]["command"] == ["run", "{item}"]
    assert out["mobile_spec"]["start"] == ["serve", "{port}"]


@pytest.mark.parametrize("name,line,said", [
    ("acceptance", "run {port}", "The acceptance command cannot run: no value for {port}."),
    ("mobile_start", "serve {item}", "The mobile start command cannot run: no value for {item}.")])
def test_a_command_that_needs_a_value_it_does_not_get_is_refused_before_anything_runs(merge_commands, conn, name, line, said):
    set_command(conn, name, line)
    with pytest.raises(GateError) as e:
        merge_commands(mobile_check=MOBILE if name == "mobile_start" else {"url": "http://127.0.0.1:{port}/"})
    assert e.value.code == "COMMAND_UNUSABLE" and said in e.value.message and WHERE in e.value.message


def test_without_scenarios_and_for_other_roles_neither_command_is_needed(conn, repo):
    write_template(repo, "Demo")
    (repo / ".moshpit" / "project.yaml").open("a").write(yaml.safe_dump({"mobile_check": MOBILE, "acceptance_command": "x"}))
    sync_project(conn, repo)
    set_command(conn, "test", "make test")
    out = checks.merge_commands(conn, {"id": "demo", "repo_path": str(repo)}, {"id": "T-1", "role_id": "backend-dev"}, None)
    assert out == {"test": ["make", "test"], "acceptance_spec": None, "mobile_spec": None}


# running ------------------------------------------------------------------------------------------------------------

def test_an_acceptance_value_that_is_not_a_plain_word_runs_nothing_and_leaves_no_folder(tmp_path, monkeypatch, ran):
    odd = tmp_path / "a b"
    odd.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(odd))
    spec = {"item": "R-1", "command": ["run", "{results}"], "pid": "demo", "scenarios": [{"id": "S1"}]}
    with pytest.raises(GateError) as e:
        acceptance.run({}, spec, tmp_path, tmp_path / "data", task_id="T-1", commit=None, timeout=5)
    assert e.value.code == "UNSAFE_VALUE" and "The acceptance command cannot run" in e.value.message
    assert "Set TMPDIR to a folder with only letters, digits, _ . / and -" in e.value.message
    assert str(odd) not in e.value.message
    assert ran == [] and list(odd.iterdir()) == []


def test_a_start_program_that_is_missing_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")  # the app never comes up: no page is checked
    r = mobilecheck.run_project({"config": {"url": "http://127.0.0.1:{port}/"}, "start": ["no-such-program", "x"],
                                 "viewports": ["phone"]}, tmp_path)
    assert r == {"status": "fail", "start_failed": True, "findings": [],
                 "message": "the program no-such-program could not start: No such file or directory"}


def test_a_failed_start_says_that_a_changed_command_must_be_accepted():
    from moshpit.flow.service import merge_check_message
    said = merge_check_message({"reason": "mobile_fail", "start_failed": True, "message": "x"}, "main")
    assert f"A changed command runs only after the operator accepted it under {WHERE}." in said


# sync ---------------------------------------------------------------------------------------------------------------

def test_a_project_with_mobile_settings_loads_and_offers_its_start_command(conn, repo):
    write_template(repo, "Demo")
    y = repo / ".moshpit" / "project.yaml"
    base = y.read_text()
    y.write_text(base + yaml.safe_dump({
        "mobile_check": {**MOBILE, "paths": ["/"], "viewports": ["phone"]}, "acceptance_viewports": ["phone", "tablet"],
        "mobile": {"required": False, "decision": "D-4"}}))
    sync_project(conn, repo)
    [p] = commands.pending(conn, "demo")
    assert (p["name"], p["text"], p["source_file"]) == ("mobile_start", "serve-app {port}", ".moshpit/project.yaml")
    y.write_text(base)
    sync_project(conn, repo)
    assert commands.pending(conn, "demo") == []  # the repository no longer offers it: nothing to accept
    y.write_text(base + yaml.safe_dump({"mobile_check": MOBILE}))
    sync_project(conn, repo)
    accept(conn)
    y.write_text(base)
    sync_project(conn, repo)
    [a] = commands.accepted(conn, "demo")
    assert (a["name"], a["dropped"]) == ("mobile_start", True)  # it stays in force until the operator removes it


# the source ---------------------------------------------------------------------------------------------------------

KEYS = {"setup_command", "test_command", "eval_command", "acceptance_command", "start_command"}


def command_reads(tree) -> set[str]:
    """Where a command of the repository files is named: as a key ("start_command") or as an attribute of the loaded
    definition (`d.project.test_command`). The name of the function, or "<module>" for a line outside every function."""
    found = set()

    def look(n, where):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            where = n.name
        if (isinstance(n, ast.Constant) and n.value in KEYS) or (isinstance(n, ast.Attribute) and n.attr in KEYS):
            found.add(where)
        for child in ast.iter_child_nodes(n):
            look(child, where)
    look(tree, "<module>")
    return found


@pytest.mark.parametrize("line,seen", [('cfg["start_command"]', True), ('data.get("acceptance_command")', True),
                                       ("d.project.test_command", True), ('"Set test_command in project.yaml"', False)])
def test_the_source_guard_sees_keys_and_attributes(line, seen):
    assert command_reads(ast.parse(f"def fn():\n    return {line}\n")) == ({"fn"} if seen else set())
    assert command_reads(ast.parse(f"KEY = {line}\ndef fn():\n    return data[KEY]\n")) == ({"<module>"} if seen else set())


def test_no_runner_reads_a_command_from_the_repository_files():
    src = Path(commands.__file__).parent
    found = {(p.relative_to(src).as_posix(), name) for p in sorted(src.rglob("*.py"))
             for name in command_reads(ast.parse(p.read_text(encoding="utf-8")))}
    assert found == {
        ("sync.py", "_as_committed"), ("sync.py", "_commands_of"),  # the offer to the operator
        # only so that an accept never writes over the file's own line or block, and reads back what it wrote
        ("flow/testline.py", "_commit_line"), ("flow/testline.py", "_commit_block"),
        ("db.py", "<module>"), ("db.py", "_add_columns"), ("db.py", "_old_commands"),  # migrations
        ("flow/acceptance.py", "settings"), ("flow/mobilecheck.py", "plan"),  # only whether there is one, see below
    }


@pytest.mark.parametrize("value,offers", [("run", True), (["a", "b"], True), (5, True), ("", False), ("  ", False),
                                          (None, False), ([], False)])
def test_every_value_that_is_not_empty_counts_as_an_offered_command(conn, repo, value, offers):
    write_template(repo, "Demo")
    (repo / ".moshpit" / "project.yaml").open("a").write(yaml.safe_dump(
        {"acceptance_command": value, "mobile_check": {**MOBILE, "start_command": value}}))
    project = {"id": "demo", "repo_path": str(repo)}
    assert acceptance.settings(project)["offers_command"] is offers
    plan = mobilecheck.plan(conn, project, {"role_id": "frontend-dev"})
    assert bool(plan.get("offers_command")) is offers


def test_the_settings_of_a_check_do_not_carry_the_text(conn, repo):
    write_template(repo, "Demo")
    (repo / ".moshpit" / "project.yaml").open("a").write(yaml.safe_dump(
        {"acceptance_command": "secret-text", "mobile_check": {**MOBILE, "start_command": "secret-text"}}))
    sync_project(conn, repo)
    project = {"id": "demo", "repo_path": str(repo)}
    out = acceptance.settings(project), mobilecheck.plan(conn, project, {"role_id": "frontend-dev"})
    assert "secret-text" not in json.dumps(out) and all(x["offers_command"] is True for x in out)


@pytest.mark.parametrize("argv,runner", [
    (["pytest"], ["pytest"]),
    (["pytest", "-q", "tests", "--ignore=tests/acceptance"], ["pytest"]),
    ([".venv/bin/pytest", "-x"], [".venv/bin/pytest"]),
    (["python3", "-m", "pytest", "tests"], ["python3", "-m", "pytest"]),
    ([".venv/bin/python3.12", "-m", "pytest"], [".venv/bin/python3.12", "-m", "pytest"]),
    (["uv", "run", "pytest", "-q"], ["uv", "run", "pytest"]),
    (["uv", "run", "--frozen", "--extra", "test", "python", "-m", "pytest"],
     ["uv", "run", "--frozen", "--extra", "test", "python", "-m", "pytest"]),
    (["npm", "test"], None),
    (["make", "pytest"], None),
    (["echo", "pytest"], None),
    (["sh", "-c", "pytest && mypy"], None),
    (["python3", "check.py", "pytest"], None),
    (["uv", "run", "other", "pytest"], None),
    (["uv", "run", "--extra"], None),
    (["uv", "run", "--isolated", "pytest"], None),
], ids=["bare", "with arguments", "in a venv", "python -m", "a versioned python", "uv", "uv with options",
        "npm", "make", "echo", "a shell line", "a script", "uv and another program", "uv cut short",
        "uv with an unknown option"])
def test_only_a_pytest_call_gives_the_acceptance_runner(argv, runner):
    want = None if runner is None else [*runner, "tests/acceptance/{item}", "-q", "--junitxml={results}"]
    assert acceptance.default_command(argv) == want


def test_without_a_usable_command_acceptance_waits_and_says_what_is_missing(merge_commands, conn):
    set_command(conn, "test", "make test")
    with pytest.raises(GateError) as e:
        merge_commands()
    assert e.value.code == "NO_ACCEPTANCE_COMMAND"
    assert "acceptance_command" in e.value.message and WHERE in e.value.message


def test_the_home_card_says_what_acceptance_waits_for(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    set_command(conn, "test", "make test")
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    assert next_action.compute(conn, "demo")["action"]["kind"] != "setup"  # no scenario waits for a run yet
    conn.execute("INSERT INTO scenario_set (project_id, item_id, status, test_task_id, updated_at)"
                 " VALUES ('demo', 'R-1', 'approved', 'T-1', 'now')")
    conn.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch,"
                 " created_by, created_at) VALUES ('demo', 'T-2', 'u2', 'R-1', 'build', 'Feature', 'backend-dev', 'ready',"
                 " 'task/T-2', 'po', 'now')")
    card = next_action.compute(conn, "demo")["action"]
    assert card["kind"] == "setup" and "acceptance_command" in card["detail"]
    y = repo / ".moshpit" / "project.yaml"
    before = y.read_text()
    y.write_text(before + "acceptance: false\n")  # the flow is off: nothing to wait for
    assert next_action.compute(conn, "demo")["action"]["kind"] != "setup"
    y.write_text(before)
    conn.execute("UPDATE task SET status = 'done' WHERE id = 'T-2'")  # no builder task left to check
    assert next_action.compute(conn, "demo")["action"]["kind"] != "setup"
    conn.execute("UPDATE task SET status = 'ready' WHERE id = 'T-2'")
    assert next_action.compute(conn, "demo")["action"]["kind"] == "setup"
    y.write_text(before + "acceptance_command: make accept\n")
    sync_project(conn, repo)  # offered and not accepted yet: the card says to accept it, not to add one
    card = next_action.compute(conn, "demo")["action"]
    assert card["kind"] == "setup" and "Accept it under" in card["detail"] and "Add acceptance_command" not in card["detail"]
    set_command(conn, "acceptance", "make accept")  # accepted: nothing to wait for, whatever the test command is
    assert next_action.compute(conn, "demo")["action"]["kind"] != "setup"
    conn.execute("DELETE FROM repo_command WHERE project_id = 'demo' AND name = 'acceptance'")
    y.write_text(before)
    sync_project(conn, repo)
    set_command(conn, "test", "pytest -q")
    assert next_action.compute(conn, "demo")["action"]["kind"] != "setup"
    conn.execute("DELETE FROM project_command WHERE project_id = 'demo' AND name = 'test'")
    card = next_action.compute(conn, "demo")["action"]  # no test command at all: that is not a check to waive
    assert card["kind"] == "setup" and "waive_item" not in card


@pytest.mark.parametrize("action", ["auto merge request waits", "auto merge request failed"])  # the second: older rows
def test_a_task_that_waits_for_a_command_is_found_by_its_row(conn, repo, action):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, role_id, status, branch, created_by,"
                 " created_at) VALUES ('demo', 'T-1', 'u1', 'build', 'Feature', 'backend-dev', 'review', 'task/T-1',"
                 " 'po', 'now')")
    audit.record(conn, "demo", action, "task", "T-1", {"code": "NO_ACCEPTANCE_COMMAND"}, actor_type="moshpit")
    assert acceptance.waiting_tasks(conn, "demo") == ["T-1"]


def test_a_task_that_did_not_wait_for_a_command_is_not_asked_again(f, ran):
    operator_accepts(f, ACCEPTED)
    ready_to_merge(f)  # T-1 waits for a person to ask: nothing refused it
    flow = f.c.app.state.flow
    flow.auto_merge_request = True
    assert flow.release_command_waiting("demo") == []


# a program named pytest, as far as moshpit can tell: its acceptance run reports one passing test per scenario
PYTEST_STAND_IN = """#!/usr/bin/env python3
import sys
for a in sys.argv[1:]:
    if a.startswith("--junitxml="):
        with open(a.split("=", 1)[1], "w") as f:
            f.write('<testsuite><testcase name="test_s1"/><testcase name="test_s2"/></testsuite>')
"""


HOLDS = ("paused", "task stopped", "killed", "paused during the check")


@pytest.mark.parametrize("offered,way_out", [(False, "accept"), (True, "accept"), (False, "switch off"), (False, "pytest"),
                                             *[(False, h) for h in HOLDS]],
                         ids=["none named", "named and not accepted", "acceptance switched off", "a pytest test command",
                              *HOLDS])
def test_a_project_under_way_gets_one_card_and_its_tasks_wait_for_the_command(build_api, monkeypatch, offered, way_out):
    """The accepted test command is not pytest, and no acceptance command is named or nobody accepted it yet: nothing
    gets stuck, the home page says it once, and accepting a command lets the waiting tasks go on."""
    code = "COMMAND_NOT_ACCEPTED" if offered else "NO_ACCEPTANCE_COMMAND"
    client, f = build_api(acceptance=True, auto_merge_request=True)
    with client:
        (f.repo / "ui").mkdir()
        (f.repo / "tools").mkdir()
        commit_in(f.repo, {"fake_accept.py": RUNNER, "add.py": GOOD_ADD, "ui/README": "the app",
                           "tools/pytest": PYTEST_STAND_IN}, "runner")
        (f.repo / "tools" / "pytest").chmod(0o755)
        f.git("commit", "-qam", "runnable")
        plan = copy.deepcopy(UI_PLAN)
        tasks = plan["milestones"][0]["items"][0]["tasks"]
        tasks[0]["covers"] = "1"
        tasks.append({"title": "Add the other", "owns": ["ui/other.py"], "description": "Write it.", "covers": "2",
                      "role": "backend-dev"})

        async def po(client, text, tools):
            await tools.scenarios_write("R-1", [S1, S2], None)

        async def build(client, text, tools):
            if text.startswith("Task"):
                name = "ui/add.py" if str(client.options.cwd).endswith("T-1") else "ui/other.py"
                commit_in(client.options.cwd, {name: GOOD_ADD})
                await tools.done("implemented", [])

        f.script.on.update({"po-agent": po, "reviewer": approve_all, "backend-dev": build,
                            "test-agent": writes_tests({"S1": "pass", "S2": "pass"})})
        if offered:
            repo_says(f, {"acceptance": ACCEPTED["acceptance"]})
            f.ok(f.post("/sync"))
        f.plan_and_approve_specs(plan)
        f.ok(f.decide(f.until(lambda: scenario_gates(f), "the scenarios gate")[0]["id"]))
        for tid in ("T-1", "T-2", "T-3"):
            f.ok(f.post(f"/tasks/{tid}/assign"), 201)

        def refused_both():
            rows = f.sql("SELECT DISTINCT object_id FROM audit_event WHERE action = 'auto merge request waits'"
                         " AND detail LIKE ?", f"%{code}%")
            return len(rows) == 2

        f.until(refused_both, "both merge requests to be refused")
        assert f.sql("SELECT 1 FROM audit_event WHERE action = 'auto merge request failed'") == []  # nothing failed
        assert [f.task(t)["status"] for t in ("T-1", "T-2")] == ["review", "review"]
        out = f.get("/next").json()
        assert out["stalled"] == [] and out["action"]["kind"] == "setup"
        said = "Accept it under" if offered else 'your test command "python3 check.py" is not a plain pytest or unittest command'
        assert said in out["action"]["detail"]

        real = next_action._now
        monkeypatch.setattr(next_action, "_now", lambda: real() + 24 * 3600)  # the person comes back a day later
        later = f.get("/next").json()
        assert later["stalled"] == [] and later["action"] == out["action"]

        flow = f.c.app.state.flow
        flow.auto_merge_request = False  # merges are asked by hand: nothing asks by itself
        assert flow.release_command_waiting("demo") == []
        flow.auto_merge_request = True

        if way_out == "switch off":
            y = f.repo / ".moshpit" / "project.yaml"
            y.write_text(y.read_text() + "acceptance: false\n")
            f.git("commit", "-qam", "no acceptance")
            # nothing to wait for now; the tests wait to be merged too
            assert [t["id"] for t in f.get("/next").json()["stalled"]] == ["T-1", "T-2", "T-3"]
            f.ok(f.post("/sync"))
            f.until(lambda: {a["task_id"] for a in f.approvals("merge")} >= {"T-1", "T-2"}, "both merge gates")
            return
        if way_out == "pytest" or way_out in HOLDS:
            line = "tools/pytest tests/unit"
            y = f.repo / ".moshpit" / "project.yaml"
            y.write_text(y.read_text().replace("test_command: python3 check.py", f"test_command: {line}"))
            f.git("commit", "-qam", "pytest")
            f.ok(f.post("/sync"))
            f.until(lambda: len(f.sql("SELECT 1 FROM audit_event WHERE action = 'auto merge request waits'"
                                      " AND detail LIKE '%NO_ACCEPTANCE%'")) == 4, "the sync's asking to end")
            [offer] = [p for p in f.ok(f.get("/commands", headers=UI))["proposals"] if p["name"] == "test"]
            def test_runs():
                return len(f.sql("SELECT 1 FROM audit_event WHERE object_id = 'T-1' AND action = 'ran tests'"))

            before = test_runs()

            def asked():
                return {a["task_id"] for a in f.approvals("merge")} & {"T-1", "T-2"}

            def adopt():
                f.ok(f.post("/commands/adopt", {"name": "test", "sha256": offer["sha256"]}, headers=UI))

            def work(change):
                with flow.conn() as c:
                    for tid in ("T-1", "T-2"):
                        change(c, "demo", tid)
                    c.commit()

            def in_the_next_check(step):
                inner, done = sandbox.run_project_command, []

                def run(cmd, *, kind, **kw):
                    if kind == "test" and not done:
                        done.append(True)
                        step()
                    return inner(cmd, kind=kind, **kw)
                monkeypatch.setattr(sandbox, "run_project_command", run)

            if way_out == "paused during the check":
                in_the_next_check(lambda: flow.dispatcher.pause("demo", "human", "hold on"))
                adopt()
                f.until(lambda: not flow.background, "what the accept started to end")
                assert "T-1" not in asked()
                f.ok(f.post("/build/dispatcher/resume", {"reason": "go on"}))
                f.until(lambda: asked() == {"T-1", "T-2"}, "both merge gates")
                return
            if way_out in HOLDS:
                if way_out == "paused":
                    f.ok(f.post("/build/dispatcher/pause", {"reason": "hold on"}))
                elif way_out == "task stopped":
                    work(stops.stop_work)
                else:
                    f.ok(f.c.post("/v1/stop-all"))
                adopt()
                f.ok(f.post("/sync"))
                f.until(lambda: not flow.background, "what the accept and the sync started to end")
                assert test_runs() == before and not asked()
                if way_out == "paused":  # T-2 is sent back to its builder while the project is paused
                    def runs_of_t2():
                        return len(f.sql("SELECT 1 FROM audit_event WHERE object_id = 'T-2' AND action = 'ran tests'"))

                    checked = runs_of_t2()
                    f.ok(f.post("/tasks/T-2/transition", {"to": "building"}))
                    f.ok(f.post("/build/dispatcher/resume", {"reason": "go on"}))
                    f.until(lambda: asked() == {"T-1"} and not flow.background, "the merge gate of T-1 alone")
                    assert f.task("T-2")["status"] == "building" and runs_of_t2() == checked
                    assert not f.sql("SELECT 1 FROM held_step WHERE step = '_ask_again'")
                    return
                elif way_out == "task stopped":
                    work(stops.lift_work)
                    go, ended = threading.Event(), []
                    in_the_next_check(lambda: (go.wait(60), ended.append(True)))
                    f.c.portal.call(flow._replay_held)  # returns while a check it started still runs
                    assert not ended
                    go.set()
                else:
                    f.post("/lead")  # the person starts the lead: the stop is lifted
                f.until(lambda: asked() == {"T-1", "T-2"}, "both merge gates")
                assert test_runs() > before
                return
            flow.checking[("demo", "T-1")] = "tests"  # a check of T-1 is running: it gets no second one
            f.ok(f.post("/commands/adopt", {"name": "test", "sha256": offer["sha256"]}, headers=UI))
            f.until(lambda: "T-2" in {a["task_id"] for a in f.approvals("merge")} and not flow.background,
                    "T-2's merge gate, and nothing more to do")
            assert test_runs() == before and "T-1" not in {a["task_id"] for a in f.approvals("merge")}
            del flow.checking[("demo", "T-1")]
            assert "T-1" in flow.release_command_waiting("demo")
            f.until(lambda: {a["task_id"] for a in f.approvals("merge")} >= {"T-1", "T-2"}, "both merge gates")
            assert {f.task(t)["status"] for t in ("T-1", "T-2")} == {"review"}
            return

        if not offered:
            repo_says(f, {"acceptance": ACCEPTED["acceptance"]})
            f.ok(f.post("/sync"))
        [offered] = [p for p in f.ok(f.get("/commands", headers=UI))["proposals"] if p["name"] == "acceptance"]
        f.ok(f.post("/commands/adopt", {"name": "acceptance", "sha256": offered["sha256"]}, headers=UI))
        f.until(lambda: {a["task_id"] for a in f.approvals("merge")} >= {"T-1", "T-2"}, "both merge gates")


@pytest.mark.parametrize("main_moves", [False, True], ids=["main stays", "main moves first"])
@pytest.mark.parametrize("who", ["the resume", "a person"])
def test_a_pause_during_the_merge_check_keeps_an_automatic_merge_back(f, ran, monkeypatch, who, main_moves):
    operator_accepts(f, ACCEPTED)
    tid = ready_to_merge(f)
    flow, inner = f.c.app.state.flow, sandbox.run_project_command
    with flow.conn() as c:
        set_rules(c, "demo", ("merge", "auto", None, None))
    paused = []

    def pause_in_the_check(cmd, *, kind, **kw):
        if kind == "merge_check" and not paused:
            paused.append(flow.dispatcher.pause("demo", "human", "hold on"))
        return inner(cmd, kind=kind, **kw)
    monkeypatch.setattr(sandbox, "run_project_command", pause_in_the_check)
    if main_moves:  # main gets a commit after the request read it, so the request reads it once more
        real, moved = acceptance.should_run, []

        def move_main(*a):
            if not moved:
                moved.append(commit_in(f.repo, {"notes.txt": "new"}, "notes"))
            return real(*a)
        monkeypatch.setattr(acceptance, "should_run", move_main)

    with pytest.raises(GateError) as refusal:
        f.c.portal.call(flow._auto_merge_request, "demo", tid)
    assert refusal.value.code == stops.HELD and paused
    assert f.task(tid)["status"] == "review" and not [a for a in f.approvals("merge") if a["task_id"] == tid]

    checks_run = [kind for kind, _ in ran].count("merge_check")
    with pytest.raises(GateError):
        f.c.portal.call(flow._auto_merge_request, "demo", tid)  # still paused: not even the merge check runs
    assert [kind for kind, _ in ran].count("merge_check") == checks_run

    if who == "a person":  # their own request is not held
        f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    else:
        f.ok(f.post("/build/dispatcher/resume", {"reason": "go on"}))
        f.c.portal.call(flow._auto_merge_request, "demo", tid)
    f.wait_task(tid, "done")


def test_the_card_names_a_shell_line_as_the_person_wrote_it():
    assert 'your test command "make lint && make test" is not' in acceptance.no_command(["sh", "-c", "make lint && make test"])
    assert 'your test command "make test" is not' in acceptance.no_command(["make", "test"])


def test_the_card_of_an_npm_project_lets_a_person_merge_without_the_check(f, ran, tmp_path, monkeypatch):
    """moshpit cannot run acceptance tests with `npm test`. The card says so and takes a waive with a note."""
    npm = tmp_path / "bin" / "npm"  # a stand-in: not every machine has an npm that the sandbox opens
    npm.parent.mkdir()
    npm.write_text("#!/bin/sh\nexit 0\n")
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", str(npm.parent), prepend=os.pathsep)
    commit_in(f.repo, {"package.json": json.dumps({"scripts": {"test": "exit 0"}})}, "npm project")
    operator_accepts(f, {"test": "npm test"})
    f.script.on["reviewer"] = approve_all
    f.script.on["backend-dev"] = builder({"ui/add.py": GOOD_ADD})
    f.script.on["test-agent"] = writes_tests({"S1": "pass", "S2": "pass"})
    f.plan_and_approve_specs(UI_PLAN)
    f.ok(f.decide(f.until(lambda: scenario_gates(f), "the scenarios gate")[0]["id"]))
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"], "the review of T-1")
    card = f.get("/next").json()["action"]
    assert (card["title"], card["waive_item"]) == ("Build cannot check its work yet", "R-1")
    f.ok(f.c.post(f"{f.p}/acceptance/items/R-1/waive", json={"note": "no browser tests here"}, headers=UI), 201)
    assert "waive_item" not in f.get("/next").json()["action"]
    gate = f.ok(f.post("/tasks/T-1/merge-request"), 201)["approval"]
    f.ok(f.decide(gate["id"]))
    f.wait_task("T-1", "done")
    [row] = f.sql("SELECT actor_type, object_id, detail FROM audit_event WHERE action = 'waived acceptance'")
    assert (row["actor_type"], row["object_id"]) == ("human", "R-1") and "no browser tests here" in row["detail"]


def test_the_item_with_a_task_in_review_is_the_one_to_waive_first(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    for item, tid, status in (("R-1", "T-1", "ready"), ("R-2", "T-2", "review")):
        conn.execute("INSERT INTO scenario_set (project_id, item_id, status, test_task_id, updated_at)"
                     " VALUES ('demo', ?, 'approved', 'T-9', 'now')", (item,))
        conn.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch, created_by,"
                     " created_at) VALUES ('demo', ?, ?, ?, 'build', 'Feature', 'backend-dev', ?, ?, 'po', 'now')",
                     (tid, tid, item, status, f"task/{tid}"))
    assert acceptance.items_to_check(conn, "demo") == ["R-2", "R-1"]
