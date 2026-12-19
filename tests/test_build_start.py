"""Entering Build without a test_command is seen at once: a card names the role that can write the setting, the
lead gets a notice, and a task whose branch lacks the files of main's test command says to rebase."""

import pytest

from moshpit.flow import next_action
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.flow_env import BAD_ADD, PLAN, builder, make_api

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
        c.execute("UPDATE project SET test_command = NULL WHERE id = 'demo'")
        c.commit()


def _lead_texts(f):
    return [t for role, t in f.script.calls if role == "lead" and FIX in t]


def test_approving_the_design_gate_without_a_test_command_raises_the_card_and_tells_the_lead(flow):
    flow.sign_discovery()
    _clear_test_command(flow)
    flow.approve_design()  # the gate path into Build
    card = flow.get("/next").json()["action"]
    assert card["kind"] == "setup" and FIX in card["detail"] and "devops" in card["detail"]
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
    conn.execute("UPDATE project SET current_phase = 'build', test_command = NULL WHERE id = 'demo'")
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
            c.execute("UPDATE project SET test_command = 'sh no_such_script.sh' WHERE id = 'demo'")
            c.commit()
        yield f


def test_a_test_command_that_main_has_but_the_branch_lacks_says_to_rebase(one_failure_flow):
    f = one_failure_flow
    f.script.on["backend-dev"] = builder({"add.py": "x = 1\n"})
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(tid, "stuck")
    card = f.get("/next").json()["action"]
    assert card["kind"] == "stuck" and "rebase the task branch on main" in card["detail"]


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
