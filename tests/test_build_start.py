"""Entering Build without a test_command is seen at once: a card names the role that can write the setting, the
lead gets a notice, and a task whose branch lacks the files of main's test command says to rebase."""

import threading

import pytest

from moshpit.flow import next_action
from moshpit.runs.manager import RunError
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.command_store import accept, clear, set_command
from tests.flow_env import BAD_ADD, PLAN, builder, make_api
from tests.waiting import hold_open

FIX = "Set test_command in project.yaml"


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f


@pytest.fixture
def build_flow(build_api):
    client, f = build_api()
    with client:
        yield f


def _clear_test_command(f):
    with f.c.app.state.flow.conn() as c:
        clear(c, "test")


def _lead_texts(f):
    return [t for role, t in f.script.calls if role == "lead" and FIX in t]


def test_approving_the_design_gate_without_a_test_command_raises_the_card_and_tells_the_lead(flow):
    flow.sign_discovery()
    _clear_test_command(flow)
    flow.approve_design()  # the gate path into Build
    card = flow.get("/next").json()["action"]
    assert card["kind"] == "setup" and FIX in card["detail"] and "devops" in card["detail"]
    assert "accept it on the project home page, then retry the review" in card["detail"]  # a retry is refused before
    assert card["screen"] is None  # shown on home, so no button to home
    told = flow.until(lambda: _lead_texts(flow), "notice to the lead")
    assert "devops" in told[0]


def test_a_project_already_in_build_without_a_test_command_gets_the_card_and_the_notice_when_planning_starts(build_flow):
    f = build_flow
    _clear_test_command(f)
    assert f.get("/next").json()["action"]["kind"] == "setup"  # no gate event was needed to see it
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: _lead_texts(f), "notice to the lead")


def test_no_setup_card_when_the_project_has_a_test_command(build_flow):
    f = build_flow
    assert f.get("/next").json()["action"]["kind"] != "setup"
    f.ok(f.post("/planning/start"), 201)
    assert not _lead_texts(f)


@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    conn.commit()
    return "demo"


def _retire(conn, *roles):
    for r in roles:
        conn.execute("UPDATE role SET status = 'retired' WHERE project_id = 'demo' AND id = ?", (r,))
    conn.commit()


def _card_detail(conn):
    act = next_action.compute(conn, "demo")["action"]
    assert act["kind"] == "setup"
    return act["detail"]


def test_the_card_names_devops_when_the_project_has_it(conn, pid):
    assert f"{FIX} (role: devops)" in _card_detail(conn)


def test_the_card_names_the_build_role_when_there_is_no_devops(conn, pid):
    _retire(conn, "devops")
    assert f"{FIX} (role: backend-dev)" in _card_detail(conn)


def test_the_card_names_another_build_role_when_the_default_is_gone_too(conn, pid):
    _retire(conn, "devops", "backend-dev")
    d = _card_detail(conn)
    assert FIX in d and "(role: " in d and "devops" not in d and "backend-dev" not in d


def test_the_card_tells_the_human_when_no_role_can_write(conn, pid):
    rows = [r["id"] for r in conn.execute("SELECT id FROM role WHERE project_id = 'demo' AND mode = 'build'")]
    _retire(conn, *rows)
    d = _card_detail(conn)
    assert FIX in d and "no role" in d and "role: " not in d


@pytest.fixture
def one_failure_flow(build_api):
    client, f = build_api(max_test_failures=1)
    with client:
        with f.c.app.state.flow.conn() as c:  # main's command names a file the task branch does not have
            set_command(c, "test", "sh no_such_script.sh")
        yield f


def test_a_test_command_that_main_has_but_the_branch_lacks_says_to_merge_main(one_failure_flow):
    f = one_failure_flow
    f.script.on["backend-dev"] = builder({"add.py": "x = 1\n"})
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(tid, "stuck")
    card = f.get("/next").json()["action"]
    assert card["kind"] == "stuck" and "merge main into the task branch" in card["detail"]


def _stuck_with(build_api, command, files=None):
    """A task whose only test run fails with `command` as main's test command: its stuck card text."""
    client, f = build_api(max_test_failures=1)
    with client:
        with f.c.app.state.flow.conn() as c:
            set_command(c, "test", command)
        f.script.on["backend-dev"] = builder(files or {"add.py": "x = 1\n"})
        tid = f.plan_and_approve_specs(PLAN)[0]
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
        f.ok(f.post("/build/dispatch"))
        f.wait_task(tid, "stuck")
        return f.get("/next").json()["action"]["detail"]


def test_a_command_that_is_not_found_alone_says_to_merge_main(build_api):
    assert "merge main into the task branch" in _stuck_with(build_api, "no_such_command_here")


def test_an_interpreter_that_links_outside_the_sandbox_does_not_say_to_rebase(build_api):
    """The branch has the tool (a venv python); it points at a file the sandbox cannot see, so it does not start."""
    import os
    from tests.flow_env import run_git

    async def link_builder(client, text, tools):
        if text.startswith("Task"):
            wt = client.options.cwd
            os.symlink("/nonexistent/pyenv/bin/python", os.path.join(wt, "tool"))
            run_git(wt, "add", ".")
            run_git(wt, "commit", "-q", "-m", "work")
            await tools.done("implemented", [])

    client, f = build_api(max_test_failures=1)
    with client:
        with f.c.app.state.flow.conn() as c:
            set_command(c, "test", "./tool -m pytest")
        f.script.on["backend-dev"] = link_builder
        tid = f.plan_and_approve_specs(PLAN)[0]
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
        f.ok(f.post("/build/dispatch"))
        f.wait_task(tid, "stuck")
        detail = f.get("/next").json()["action"]["detail"]
        assert "rebase" not in detail and "1 failed test runs" in detail


def test_a_test_that_misses_its_own_fixture_does_not_say_to_rebase(build_api):
    own = "python3 -c \"open('fixture.json')\""  # exit 1, FileNotFoundError: the test's own file
    assert "rebase" not in _stuck_with(build_api, own)


def shell(line):
    return ["sh", "-c", line]


@pytest.mark.parametrize("results,hint", [
    ([{"outcome": "fail", "exit_code": 127, "log_tail": "sh: 1: x: not found"}], True),
    ([{"outcome": "fail", "exit_code": 2, "log_tail": "python3: can't open file 'check.py'"}], True),
    ([{"outcome": "fail", "exit_code": 2, "log_tail": "sh: 0: cannot open run.sh: No such file"}], True),
    ([{"outcome": "fail", "exit_code": 1, "log_tail": "FileNotFoundError: No such file or directory: 'a.json'"}], False),
    ([{"outcome": "fail", "exit_code": 127, "log_tail": ""}, {"outcome": "fail", "exit_code": 1, "log_tail": "boom"}], False),
    ([{"outcome": "pass", "exit_code": 0, "log_tail": ""}, {"outcome": "fail", "exit_code": 127, "log_tail": "sh: 1: x: not found"}], True),
    ([], False),
    # the "command not found" branch alone: exit 1 so the 127 clause cannot carry it
    ([{"outcome": "fail", "exit_code": 1, "log_tail": "sh: 1: foo: command not found"}], True),
    # a program's own words in the middle of a line are not the shell speaking
    ([{"outcome": "fail", "exit_code": 1, "log_tail": "ERROR tk init, python3: cannot open display"}], False),
    ([{"outcome": "fail", "exit_code": 1, "log_tail": "ok\nwarning: sh: 1: x: command not found in a doc string"}], False),
])
def test_the_rebase_hint_needs_every_failure_to_be_about_the_command(results, hint, tmp_path):
    from moshpit.flow import buildstart
    assert buildstart.missing_in_branch(results, shell("x --flag"), tmp_path) is hint


def _run127(log):
    return [{"outcome": "fail", "exit_code": 127, "log_tail": log}]


def test_exit_127_says_rebase_only_when_the_output_names_the_test_command_and_the_branch_lacks_it(tmp_path):
    from moshpit.flow import buildstart
    assert buildstart.missing_in_branch(_run127("sh: 1: scripts/t.sh: not found"), shell("scripts/t.sh -q"), tmp_path) is True
    # exit 127 from a tool the command runs inside, not the command itself
    assert buildstart.missing_in_branch(_run127("sh: 1: scripts/t.sh: inner: not found"), shell("scripts/t.sh"), tmp_path) is False
    assert buildstart.missing_in_branch(_run127("scripts/t.sh: 3: pytest: not found"), shell("scripts/t.sh"), tmp_path) is False
    # no output at all: nothing says the command was not found
    assert buildstart.missing_in_branch(_run127(""), shell("scripts/t.sh"), tmp_path) is False


def test_an_absolute_first_word_missing_on_the_machine_is_not_a_missing_file_in_the_branch(tmp_path):
    """/opt/tools/t.sh is the machine's, not the branch's: rebasing the branch would not bring it."""
    from moshpit.flow import buildstart
    log = _run127("sh: 1: /opt/tools/t.sh: not found")
    assert buildstart.missing_in_branch(log, shell("/opt/tools/t.sh -q"), tmp_path) is False
    assert buildstart.missing_in_branch(_run127("sh: 1: tools/t.sh: not found"), shell("tools/t.sh -q"), tmp_path) is True


def test_a_command_the_sandbox_could_not_find_says_rebase_when_the_branch_lacks_it(tmp_path):
    """No shell runs a plain command: the sandbox itself says it is missing, with exit 1."""
    from moshpit.flow import buildstart
    log = [{"outcome": "fail", "exit_code": 1, "log_tail": "bwrap: execvp tools/t.sh: No such file or directory"}]
    assert buildstart.missing_in_branch(log, ["tools/t.sh", "-q"], tmp_path) is True
    assert buildstart.missing_in_branch(log, ["other.sh"], tmp_path) is False
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "t.sh").write_text("")
    assert buildstart.missing_in_branch(log, ["tools/t.sh", "-q"], tmp_path) is False


def test_exit_127_for_a_command_the_branch_has_does_not_say_rebase(tmp_path):
    """A venv python that links to a file outside the sandbox is in the branch (as a link) and still gives 127."""
    from moshpit.flow import buildstart
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").symlink_to("/nonexistent/pyenv/bin/python")
    log = "sh: 1: .venv/bin/python: not found"
    assert buildstart.missing_in_branch(_run127(log), shell(".venv/bin/python -m pytest"), tmp_path) is False
    assert buildstart.missing_in_branch(_run127(log), shell(".venv/bin/python -m pytest"), tmp_path / "other") is True


def _notices_sent(f):
    return [t for role, t in f.script.calls if role == "lead" and FIX in t]


def _rows(f):
    return f.sql("SELECT COUNT(*) AS n FROM audit_event WHERE action = 'build needs test_command'")[0]["n"]


def _redefine(f, *, retire_devops=False, test_command=None):
    """Change the project files the way a person would, commit, and ask moshpit to sync them."""
    from tests.conftest import run_git
    y = f.repo / ".moshpit" / "project.yaml"
    lines = [x for x in y.read_text().splitlines() if not x.startswith("test_command:")]
    if test_command:
        lines.append(f"test_command: {test_command}")
    y.write_text("\n".join(lines) + "\n")
    if retire_devops:
        r = f.repo / ".moshpit" / "roles" / "devops.md"
        r.write_text(r.read_text().replace("status: active", "status: retired", 1))
    run_git(f.repo, "add", ".")
    run_git(f.repo, "commit", "-q", "-m", "change the definition", "--allow-empty")
    f.ok(f.c.post("/v1/projects/demo/sync"))
    with f.c.app.state.flow.conn() as c:
        accept(c) if test_command else clear(c, "test")


def test_dispatch_alone_into_build_without_a_test_command_shows_the_card_and_tells_the_lead(build_flow):
    f = build_flow
    _redefine(f)
    f.ok(f.post("/build/dispatch"))
    assert f.get("/next").json()["action"]["kind"] == "setup"
    f.until(lambda: _notices_sent(f) and _rows(f) == 1, "notice")


def test_a_second_check_gives_no_second_notice(build_flow):
    f = build_flow
    _redefine(f)
    for _ in range(3):
        f.ok(f.post("/build/dispatch"))
    f.until(lambda: _notices_sent(f) and _rows(f) == 1, "notice")
    f.ok(f.post("/build/dispatch"))
    assert _rows(f) == 1 and len(_notices_sent(f)) == 1


def _lead_gives_up(f, monkeypatch, calls):
    async def gave_up(pid, text):
        calls.append(text)
        return True

    monkeypatch.setattr(f.c.app.state.flow, "_ask_lead", gave_up)


def _count(f, action):
    return f.sql("SELECT COUNT(*) AS n FROM audit_event WHERE action = ?", action)[0]["n"]


def test_a_lead_that_never_took_the_notice_is_not_counted_as_told_and_the_next_check_tries_again(build_flow, monkeypatch):
    f = build_flow
    _redefine(f)
    calls = []
    real = f.c.app.state.flow._ask_lead
    _lead_gives_up(f, monkeypatch, calls)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: _count(f, "could not tell the lead") == 1, "the failed notice is audited")
    assert _rows(f) == 0 and f.get("/next").json()["action"]["kind"] == "setup"
    monkeypatch.setattr(f.c.app.state.flow, "_ask_lead", real)  # the lead is back
    f.ok(f.c.post("/v1/projects/demo/sync"))
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: _rows(f) == 1 and _notices_sent(f), "the next check told the lead")
    assert len(calls) == 1 and _count(f, "could not tell the lead") == 1


def _count_starts(flow, monkeypatch):
    """A list that gets one entry each time the Build-start notice coroutine starts."""
    started, real = [], flow._tell_build_start

    async def counted(pid, text):
        started.append(text)
        return await real(pid, text)

    monkeypatch.setattr(flow, "_tell_build_start", counted)
    return started


def test_two_checks_at_once_tell_the_lead_once(build_flow, monkeypatch):
    f = build_flow
    _redefine(f)
    flow = f.c.app.state.flow
    real, calls, release = flow._ask_lead, [], threading.Event()
    started = _count_starts(flow, monkeypatch)

    async def slow(pid, text):
        calls.append(text)
        await hold_open(release)
        return await real(pid, text)

    monkeypatch.setattr(flow, "_ask_lead", slow)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: len(calls) == 1, "the first notice is on its way")
    f.ok(f.post("/build/dispatch"))  # a second check while the first is still being sent
    f.until(lambda: len(started) == 2, "the second check reached the notice")
    release.set()
    f.until(lambda: _rows(f) == 1 and _notices_sent(f), "the notice went out")
    assert len(calls) == 1 and len(_notices_sent(f)) == 1


def test_a_lead_that_raises_is_not_counted_as_told_and_the_next_check_tries_again(build_flow, monkeypatch):
    f = build_flow
    _redefine(f)
    flow = f.c.app.state.flow
    real = flow._ask_lead

    async def broken(pid, text):
        raise RuntimeError("the lead run could not start")

    monkeypatch.setattr(flow, "_ask_lead", broken)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: _count(f, "could not tell the lead") == 1, "the failed notice is audited")
    assert _rows(f) == 0 and f.get("/next").json()["action"]["kind"] == "setup"
    monkeypatch.setattr(flow, "_ask_lead", real)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: _rows(f) == 1 and _notices_sent(f), "the next check told the lead")
    assert _count(f, "could not tell the lead") == 1


def test_a_check_inside_a_transaction_that_rolls_back_does_not_block_the_next_check(build_flow, monkeypatch):
    f = build_flow
    _redefine(f)
    flow = f.c.app.state.flow
    started = _count_starts(flow, monkeypatch)

    async def checked_then_rolled_back():
        with flow.conn() as c:
            c.execute("UPDATE project SET name = name WHERE id = 'demo'")  # opens the write transaction
            flow.check_build_start(c, "demo")  # its notice waits for the commit
            c.rollback()  # and is dropped

    f.c.portal.call(checked_then_rolled_back)
    assert not started and _rows(f) == 0 and not _notices_sent(f)  # the rollback dropped the notice
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: _rows(f) == 1 and _notices_sent(f), "the later check told the lead")


def _slow_lead_start(f, monkeypatch):
    """Hold the first lead run in its launch. Returns the event that lets it go and the list of lead starts tried."""
    mgr = f.c.app.state.runs
    release, tried, held = threading.Event(), [], []
    launch, start = mgr._launch_inner, mgr.start_lead

    async def slow(e):
        if e.lead and not held:
            held.append(1)
            await hold_open(release)
        return await launch(e)

    async def counted(*a, **kw):
        tried.append(1)
        return await start(*a, **kw)

    monkeypatch.setattr(mgr, "_launch_inner", slow)
    monkeypatch.setattr(mgr, "start_lead", counted)
    return release, tried


def test_a_notice_that_meets_a_lead_run_still_starting_waits_for_it(build_flow, monkeypatch):
    f = build_flow
    _redefine(f)
    release, tried = _slow_lead_start(f, monkeypatch)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: tried, "the lead run is starting")
    _redefine(f, retire_devops=True)  # the writer role is now another one
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: len(tried) >= 2, "the second notice found the lead still starting")
    release.set()
    f.until(lambda: _rows(f) == 2 and len(_notices_sent(f)) == 2, "both notices")
    assert "backend-dev" in _notices_sent(f)[1] and not _count(f, "could not tell the lead")


def test_a_lead_run_that_never_finishes_starting_ends_the_wait(build_flow, monkeypatch):
    f = build_flow
    _redefine(f)
    release, tried = _slow_lead_start(f, monkeypatch)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: tried, "the lead run is starting")
    monkeypatch.setattr(f.c.app.state.flow, "max_tries", 3)
    _redefine(f, retire_devops=True)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: _count(f, "could not tell the lead") == 1, "the second notice gave up")
    assert len(tried) == 4  # one for the first notice, three for the second
    release.set()
    f.until(lambda: _rows(f) == 1, "the first notice")


def test_a_lead_start_refused_for_another_reason_is_not_tried_again(build_flow, monkeypatch):
    f = build_flow
    _redefine(f)
    tried = []

    async def refused(*a, **kw):
        tried.append(1)
        raise RunError(404, "NO_LEAD_AGENT", "the project has no active lead agent")

    monkeypatch.setattr(f.c.app.state.runs, "start_lead", refused)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: _count(f, "could not tell the lead") == 1, "the refused notice is audited")
    assert len(tried) == 1


def test_a_sync_that_changes_the_definition_gives_a_new_notice(build_flow):
    f = build_flow
    _redefine(f)
    f.ok(f.post("/build/dispatch"))
    _redefine(f, retire_devops=True)  # the writer role is now another one
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: _rows(f) == 2 and len(_notices_sent(f)) == 2, "second notice")
    assert "backend-dev" in _notices_sent(f)[1]


def test_a_sync_that_changes_nothing_gives_no_new_notice(build_flow):
    f = build_flow
    _redefine(f)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: _rows(f) == 1, "first notice")
    f.ok(f.c.post("/v1/projects/demo/sync"))
    f.ok(f.c.post("/v1/projects/demo/sync"))
    f.ok(f.post("/build/dispatch"))
    assert _rows(f) == 1 and len(_notices_sent(f)) == 1


def test_setting_the_command_and_losing_it_again_gives_a_new_notice(build_flow):
    f = build_flow
    _redefine(f)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: _rows(f) == 1, "first notice")
    _redefine(f, test_command="python3 check.py")
    f.ok(f.post("/build/dispatch"))  # the command is there: nothing to say
    assert _rows(f) == 1
    _redefine(f)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: _rows(f) == 2, "second notice")


def test_a_test_that_fails_for_its_own_reason_does_not_say_to_rebase(build_api):
    client, f = build_api(max_test_failures=1)
    with client:
        f.script.on["backend-dev"] = builder({"add.py": BAD_ADD})
        tid = f.plan_and_approve_specs(PLAN)[0]
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
        f.ok(f.post("/build/dispatch"))
        f.wait_task(tid, "stuck")
        card = f.get("/next").json()["action"]
        assert card["kind"] == "stuck" and "rebase" not in card["detail"]


def _program_here(tmp_path, monkeypatch, name="fake-npm"):
    """A program on moshpit's PATH that is a link to a file the sandbox does not show."""
    import os
    (tmp_path / "apps").mkdir()
    cli = tmp_path / "apps" / "cli"
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o755)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / name).symlink_to(cli)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")


def test_a_program_the_sandbox_cannot_see_is_named_on_the_stuck_task(build_api, tmp_path, monkeypatch):
    _program_here(tmp_path, monkeypatch)
    detail = _stuck_with(build_api, "fake-npm test")
    assert "fake-npm cannot start in the sandbox" in detail and "merge main" not in detail


@pytest.mark.parametrize(("line", "results", "said"), [
    ("fake-npm test", _run127("sh: 1: fake-npm: not found"), True),
    ("fake-npm test", [{"outcome": "fail", "exit_code": 1, "log_tail": "bwrap: execvp fake-npm: No such file or directory"}], True),
    ("other test", _run127("sh: 1: other: not found"), False),  # not on this computer either
    ("fake-npm test", _run127("sh: 1: fake-npm: not found") + [{"outcome": "fail", "exit_code": 1, "log_tail": "boom"}], False),
    ("fake-npm test", [{"outcome": "pass", "exit_code": 0, "log_tail": ""}], False),
    ("fake-npm test", [{"outcome": "fail", "exit_code": 2, "log_tail": "sh: 1: fake-npm: not found"}], False),
    ("bin/fake-npm", _run127("sh: 1: bin/fake-npm: not found"), False),  # a file of the branch, not a program
])
def test_cannot_start_is_said_only_for_a_program_this_computer_has(tmp_path, monkeypatch, line, results, said):
    from moshpit.flow import buildstart
    _program_here(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    got = buildstart.cannot_start(results, shell(line), tmp_path / "wt")
    assert got == (f"{line.split()[0]} cannot start in the sandbox" if said else None)
