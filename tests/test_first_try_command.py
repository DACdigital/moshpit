"""The test command moshpit finds in the project's test files: a sync offers it under "Commands to review", the
person accepts it there or types one of their own, and nothing runs before that yes. The home card says in plain
words what is missing, and while no command is accepted and nothing is planned its button is Start planning."""

import pytest
from fastapi.testclient import TestClient

from moshpit import commands
from moshpit.api import create_app
from moshpit.flow import testline
from tests.command_store import clear, set_command
from tests.flow_env import commit_in
from tests.test_policy_settings import UI
from tests.waiting import until_async

TEST_FILE = "tests/test_math.py"  # below the root: the search reads every folder of main
TEST_BODY = "import unittest\n\n\nclass MathTest(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(1 + 1, 2)\n"


@pytest.fixture
def f(build_api):
    """A project at Build with no test command: the template's line leaves project.yaml and every stored row of
    the command is cleared, so a sync starts from nothing."""
    client, flow = build_api()
    with client:
        y = flow.repo / ".moshpit" / "project.yaml"
        y.write_text("\n".join(line for line in y.read_text().splitlines() if not line.startswith("test_command:")) + "\n")
        flow.git("commit", "-qam", "no test command yet")
        with flow.c.app.state.flow.conn() as c:
            clear(c, "test")
        yield flow


def view(f):
    """The commands page as the operator sees it."""
    return f.ok(f.get("/commands", headers=UI))


def pending_test(f):
    return next((p for p in view(f)["proposals"] if p["name"] == "test"), None)


def accepted_test(f):
    return next((a for a in view(f)["accepted"] if a["name"] == "test"), None)


def card(f):
    return f.get("/next").json()["action"]


def commit_files(f, files, message="test files"):
    """Commit `files` (a name -> text map) into the repo; folders below the root are made first."""
    for name in files:
        (f.repo / name).parent.mkdir(parents=True, exist_ok=True)
    commit_in(f.repo, files, message)


def offer_found(f, files=None):
    """Commit test files and sync: moshpit offers the command it found."""
    commit_files(f, files or {TEST_FILE: TEST_BODY})
    f.ok(f.post("/sync"))
    return pending_test(f)


def adopt(f, **body):
    return f.post("/commands/adopt", json=body, headers=UI)


def test_sync_offers_the_command_it_finds_in_the_test_files(f):
    offer = offer_found(f)
    assert offer["text"] == commands.FOUND_COMMAND
    assert offer["reason"] == commands.FOUND
    assert offer["source_file"] == TEST_FILE
    assert offer["sha256"] == commands.text_sha256(commands.FOUND_COMMAND)
    assert offer["argv"] == ["python3", "-m", "unittest"]
    assert accepted_test(f) is None
    assert f.git("log", "-1", "--format=%s") == "test files"  # the offer wrote nothing: the last commit is the test's own
    assert f.git("status", "--porcelain") == ""
    assert f.sql("SELECT 1 FROM audit_event WHERE project_id = 'demo' AND action = 'command.proposed'")


def test_the_file_command_is_the_one_offered_when_both_exist(f):
    y = f.repo / ".moshpit" / "project.yaml"
    y.write_text(y.read_text() + "test_command: python3 -m pytest\n")
    commit_files(f, {TEST_FILE: TEST_BODY}, "yaml line and test files")
    f.ok(f.post("/sync"))
    offer = pending_test(f)
    assert offer["text"] == "python3 -m pytest"
    assert offer["reason"] == "from the repository"


def test_a_refused_repo_command_stays_the_one_offer(f):
    y = f.repo / ".moshpit" / "project.yaml"
    y.write_text(y.read_text() + "test_command: \"python3 -m pytest 'oops\"\n")  # an unclosed quote: refused
    commit_files(f, {TEST_FILE: TEST_BODY}, "yaml line and test files")
    f.ok(f.post("/sync"))
    assert pending_test(f) is None  # the repository's refused line waits for a person; the found command is not beside it
    refused = [s for s in view(f)["skipped"] if s["name"] == "test"]
    assert [s["code"] for s in refused] == ["BAD_QUOTING"]


def test_no_offer_when_the_command_is_accepted(f):
    with f.c.app.state.flow.conn() as c:
        set_command(c, "test", "python3 check.py")
    offer_found(f)
    assert pending_test(f) is None
    assert accepted_test(f)["argv"] == ["python3", "check.py"]


def test_typed_line_is_stored_only_and_adopted(f):
    offer = offer_found(f)
    r = adopt(f, name="test", sha256=offer["sha256"], line="python3 -m pytest tests")
    assert r.status_code == 200, r.text
    assert accepted_test(f)["argv"] == ["python3", "-m", "pytest", "tests"]
    assert pending_test(f) is None
    assert f.git("log", "-1", "--format=%s") == "test files"  # the store only: no file, no commit by moshpit
    assert f.git("status", "--porcelain") == ""


def test_adopting_twice_says_it_is_adopted(f):
    offer = offer_found(f)
    assert adopt(f, name="test", sha256=offer["sha256"]).status_code == 200
    r = adopt(f, name="test", sha256=offer["sha256"])
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "PROPOSAL_ADOPTED"
    assert err["message"] == "this proposal is adopted already"
    assert err["details"] == ["reload the project commands"]


def test_a_typed_command_with_no_proposal_is_adopted(f):
    r = adopt(f, name="test", line="python3 -m pytest")  # the field alone: no sha256 at all
    assert r.status_code == 200, r.text
    assert accepted_test(f)["argv"] == ["python3", "-m", "pytest"]
    assert f.git("log", "-1", "--format=%s") == "no test command yet"
    assert f.git("status", "--porcelain") == ""


def test_a_typed_command_with_a_stale_sha_is_refused(f):
    offer = offer_found(f)
    with f.c.app.state.flow.conn() as c:
        commands.propose(c, "demo", "test", "python3 -m unittest discover", None, None, commands.FOUND)
        c.commit()
    r = adopt(f, name="test", sha256=offer["sha256"], line="python3 -m pytest")
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "PROPOSAL_CHANGED"
    assert err["message"] == "the proposal changed since it was shown"
    assert err["details"] == ["reload the project commands and review the new text"]


def test_a_typed_line_with_the_sha_of_no_pending_proposal_is_refused(f):
    offer = offer_found(f)
    with f.c.app.state.flow.conn() as c:
        commands.withdraw(c, "demo", "test")  # the offer the sha was of is gone
        c.commit()
    r = adopt(f, name="test", sha256=offer["sha256"], line="python3 -m pytest")
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "PROPOSAL_CHANGED"


def test_a_blank_typed_line_is_refused(f):
    r = adopt(f, name="test", line="   ")
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"  # not a stored empty command: the field alone needs a word
    assert accepted_test(f) is None


def test_a_typed_line_on_another_command_is_not_stored_as_a_test_command(f):
    r = adopt(f, name="mobile_start", line="python3 -m http.server {port}")  # no sha256: refused, not proposed as test
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"
    assert pending_test(f) is None


def test_a_typed_line_already_in_force_says_it_is_adopted(f):
    offer = offer_found(f)
    with f.c.app.state.flow.conn() as c:
        set_command(c, "test", "python3 -m pytest")  # the store holds the typed line already
    r = adopt(f, name="test", sha256=offer["sha256"], line="python3 -m pytest")
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "PROPOSAL_ADOPTED"


def test_a_typed_command_that_is_not_one_line_says_plain_words(f):
    r = adopt(f, name="test", line="python3 -m unittest\npython3 -m pytest")
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "COMMAND_INVALID"
    assert err["message"] == "the test command must be one line"


def test_the_card_offers_the_planner_when_nothing_is_found(f):
    act = card(f)
    assert act["kind"] == "setup"
    assert act["title"] == "Start with your wish"
    assert act["detail"] == ("moshpit does not know your test command yet. Accept or type it under"
                             " Commands to review.")
    assert act["primary"] == "Start planning"
    assert act["do"] == "plan"
    assert "also" not in act


def test_the_card_names_the_command_moshpit_found(f):
    offer_found(f)
    act = card(f)
    assert act["kind"] == "setup"
    assert act["detail"] == ("The test command moshpit found is not accepted yet. Accept it under"
                             " 'Commands to review' on the project home page.")
    assert act["primary"] is None and act["screen"] is None and "do" not in act


def test_the_card_keeps_sync_when_the_project_is_planned(f):
    f.plan_and_approve_specs()
    act = card(f)
    assert act["kind"] == "setup"
    assert act["primary"] == "Sync the project"
    assert act["do"] == "sync"


def test_the_card_becomes_start_planning_after_the_command_is_adopted(f):
    offer = offer_found(f)
    assert adopt(f, name="test", sha256=offer["sha256"]).status_code == 200
    act = card(f)
    assert (act["kind"], act["title"], act["do"]) == ("plan", "Start planning", "plan")


def test_the_offer_survives_a_restart(f):
    offer = offer_found(f)
    db_path = f.c.app.state.db_path
    with TestClient(create_app(db_path), base_url="http://127.0.0.1") as c2:
        r = c2.get("/v1/projects/demo/commands", headers=UI)
    assert r.status_code == 200, r.text
    again = next(p for p in r.json()["proposals"] if p["name"] == "test")
    assert again["sha256"] == offer["sha256"]
    assert again["reason"] == commands.FOUND


def test_the_offer_is_withdrawn_when_the_files_are_gone(f):
    offer_found(f)
    (f.repo / TEST_FILE).unlink()
    commit_in(f.repo, {}, "the files are gone")
    f.ok(f.post("/sync"))
    assert pending_test(f) is None


def test_a_typed_offer_stays_when_the_files_are_gone(f):
    with f.c.app.state.flow.conn() as c:
        commands.propose(c, "demo", "test", "python3 -m pytest", None, None, commands.FOUND,
                         actor_type="human", actor_id="po")
        c.commit()
    f.ok(f.post("/sync"))  # the repo holds no test files
    assert pending_test(f)["text"] == "python3 -m pytest"


def test_a_detected_offer_stays_while_the_files_exist(f):
    with f.c.app.state.flow.conn() as c:
        commands.propose(c, "demo", "test", "python3 -m pytest", None, None, commands.FOUND,
                         actor_type="human", actor_id="po")
        c.commit()
    commit_files(f, {TEST_FILE: TEST_BODY})
    f.ok(f.post("/sync"))
    assert pending_test(f)["text"] == "python3 -m pytest"  # the typed offer is not replaced by the found command
    rows = f.sql("SELECT source_file FROM repo_command WHERE project_id = 'demo' AND name = 'test'")
    assert [r["source_file"] for r in rows] == [TEST_FILE]


def test_a_sync_tells_the_open_page_which_commands_wait(f):
    commit_files(f, {TEST_FILE: TEST_BODY})

    async def subscribe():
        return f.c.app.state.bus.subscribe()  # as the open page subscribes: on the app's own loop

    q = f.c.portal.call(subscribe)
    f.ok(f.post("/sync"))  # the route publishes while it answers; the event lands in q on the app loop

    async def read():
        await until_async(lambda: q.qsize() >= 1, "the sync event reaches the page")  # arrives in ms; 30 s is the net
        return [q.get_nowait() for _ in range(q.qsize())]

    found = [e for e in f.c.portal.call(read) if e["kind"] == "commands" and e["project_id"] == "demo"]
    assert found


def test_a_typed_line_does_not_replace_an_accepted_command(f):
    offer = offer_found(f)
    assert adopt(f, name="test", sha256=offer["sha256"]).status_code == 200
    assert accepted_test(f)["argv"] == ["python3", "-m", "unittest"]
    r = adopt(f, name="test", line="python3 -m pytest")  # a stale page: the field alone, a text of its own
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "PROPOSAL_ADOPTED"
    assert err["message"] == "this command is accepted already"
    assert err["details"] == ["reload the project commands"]
    assert accepted_test(f)["argv"] == ["python3", "-m", "unittest"]  # what was accepted stands


def test_a_typed_line_when_another_offer_arrived_says_the_offer_changed(f):
    with f.c.app.state.flow.conn() as c:
        testline.name_it(c, "demo", "A-03", "python3 -m pytest")  # the architect names a command meanwhile
    r = adopt(f, name="test", line="python3 -m pytest -x")  # the stand-alone field of a page that never saw it
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "PROPOSAL_CHANGED"
    assert err["message"] == "the proposal changed since it was shown"
    assert err["details"] == ["reload the project commands and review the new text"]
    assert pending_test(f)["text"] == "python3 -m pytest"  # the architect's offer stands for the person


def test_a_typed_command_is_not_shown_as_dropped(f):
    assert adopt(f, name="test", line="python3 -m pytest").status_code == 200
    assert accepted_test(f)["dropped"] is False  # a typed command was never in the repository


def test_a_found_command_is_still_shown_as_dropped_when_the_files_go(f):
    offer = offer_found(f)
    assert adopt(f, name="test", sha256=offer["sha256"]).status_code == 200
    assert accepted_test(f)["dropped"] is False
    (f.repo / TEST_FILE).unlink()
    commit_in(f.repo, {}, "the files are gone")
    f.ok(f.post("/sync"))
    assert accepted_test(f)["dropped"] is True  # it was in the repository; now it is not


def test_an_architect_command_with_no_repository_row_is_shown_as_dropped(f):
    with f.c.app.state.flow.conn() as c:
        commands.propose(c, "demo", "test", "python3 -m pytest", None, None, commands.ARCHITECT,
                         actor_type="agent", actor_id="A-03")
        c.commit()
        sha = next(p["sha256"] for p in commands.pending(c, "demo") if p["name"] == "test")
        commands.adopt(c, "demo", "test", sha, by="po")
        c.commit()
    assert accepted_test(f)["dropped"] is True  # named by the architect, never held by the repository


def test_removing_the_found_command_offers_it_again_as_found(f):
    offer = offer_found(f)
    assert adopt(f, name="test", sha256=offer["sha256"]).status_code == 200
    assert f.post("/commands/remove", json={"name": "test"}, headers=UI).status_code == 200
    assert accepted_test(f) is None
    p = pending_test(f)
    assert p["reason"] == commands.FOUND  # found again, with the typed field: not "from the repository"
    assert p["text"] == commands.FOUND_COMMAND


def test_removing_a_typed_command_whose_line_is_now_in_project_yaml_does_not_offer_it_as_found(f):
    r = adopt(f, name="test", line="pytest -q")  # the stand-alone field: typed, adopted, reason found
    assert r.status_code == 200, r.text
    y = f.repo / ".moshpit" / "project.yaml"
    lines = [line for line in y.read_text().splitlines() if not line.startswith("test_command:")]
    y.write_text("\n".join(lines + ["test_command: pytest -q"]) + "\n")
    f.git("commit", "-qam", "the project names the command")
    f.ok(f.post("/sync"))
    assert accepted_test(f)["argv"] == ["pytest", "-q"]
    assert pending_test(f) is None  # the store already says the file's line: nothing to review until the remove
    assert f.post("/commands/remove", json={"name": "test"}, headers=UI).status_code == 200
    assert accepted_test(f) is None
    p = pending_test(f)
    assert p["reason"] == "from the repository"  # not found in test files: the row is the project file's, no typed field
    assert p["text"] == "pytest -q"
    assert p["source_file"] == ".moshpit/project.yaml"


def test_a_found_row_does_not_refuse_the_architects_command(f):
    offer_found(f)  # the sync notes the found command under the test file's name
    rows = f.sql("SELECT source_file FROM repo_command WHERE project_id = 'demo' AND name = 'test'")
    assert [r["source_file"] for r in rows] == [TEST_FILE]
    with f.c.app.state.flow.conn() as c:
        said = testline.name_it(c, "demo", "A-03", "python3 -m pytest")
    assert said == "The test command waits for the person to accept it."
    offer = pending_test(f)
    assert offer["reason"] == commands.ARCHITECT and offer["text"] == "python3 -m pytest"