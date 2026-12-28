"""The test command the architect names: offered to the person, written and committed only by their click."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from moshpit import commands, db
from moshpit.api import create_app
from moshpit.flow import testline
from moshpit.template import write_template
from moshpit.workers.mcp import build_tools
from tests.conftest import run_git
from tests.test_command_routes import LOCAL, OWN

PROJECT = ".moshpit/project.yaml"
ADOPT = "/v1/projects/demo/commands/adopt"


@pytest.fixture
def app(tmp_path, repo):
    write_template(repo, "Demo", "demo")
    path = tmp_path / "db" / "api.db"
    with TestClient(create_app(path), base_url=LOCAL) as c:
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        c.db_path, c.repo = path, repo
        yield c


def conn(app):
    return db.connect(app.db_path)


def name(app, text: str) -> str:
    c = conn(app)
    try:
        return testline.name_it(c, "demo", "A-03", text)
    finally:
        c.close()


def pending(app) -> dict:
    c = conn(app)
    try:
        return {p["name"]: p for p in commands.pending(c, "demo")}
    finally:
        c.close()


def accepted(app):
    c = conn(app)
    try:
        return commands.get(c, "demo", "test")
    finally:
        c.close()


def click(app, sha256: str, **body):
    return app.post(ADOPT, headers=OWN, json={"name": "test", "sha256": sha256, **body})


def state(app) -> tuple[str, str, str]:
    return ((app.repo / PROJECT).read_text(), run_git(app.repo, "rev-parse", "HEAD"),
            run_git(app.repo, "status", "--porcelain"))


def test_a_named_command_is_only_offered(app):
    before = state(app)
    name(app, "python3 -m pytest")
    assert pending(app)["test"]["text"] == "python3 -m pytest" and accepted(app) is None and state(app) == before
    assert app.post("/v1/projects/demo/sync").status_code == 200
    assert "test" in pending(app)  # no file holds it yet: a sync does not take it away


def test_a_later_name_replaces_the_offer_and_a_click_on_the_old_one_is_refused(app):
    name(app, "python3 one.py")
    old = pending(app)["test"]["sha256"]
    name(app, "python3 two.py")
    before = state(app)
    assert click(app, old).json()["error"]["code"] == "PROPOSAL_CHANGED"
    assert accepted(app) is None and state(app) == before


def test_the_persons_own_text_wins(app):
    name(app, "python3 one.py")
    r = click(app, pending(app)["test"]["sha256"], line='python3 -m unittest -k "a b"')
    assert r.status_code == 200, r.text
    assert accepted(app) == ["python3", "-m", "unittest", "-k", "a b"]
    assert run_git(app.repo, "status", "--porcelain") == ""
    assert run_git(app.repo, "show", "--name-only", "--format=", "HEAD") == PROJECT
    name(app, "python3 three.py")  # after the accept the architect changes nothing
    assert pending(app) == {} and accepted(app) == ["python3", "-m", "unittest", "-k", "a b"]
    assert app.post("/v1/projects/demo/sync").status_code == 200
    assert pending(app) == {}


def test_typing_the_command_that_is_accepted_already_writes_nothing(app):
    name(app, "python3 one.py")
    sha = pending(app)["test"]["sha256"]
    c = conn(app)
    commands.set(c, "demo", "test", ["python3", "two.py"], by="local")
    c.commit()
    c.close()
    if "test" in pending(app):  # the card may still be open
        before = state(app)
        r = click(app, sha, line="python3 two.py")
        assert r.status_code < 500 and not r.is_success, r.text
        assert accepted(app) == ["python3", "two.py"] and state(app) == before


def test_a_commit_that_fails_accepts_nothing(app):
    name(app, "python3 one.py")
    sha = pending(app)["test"]["sha256"]
    (app.repo / ".git" / "index.lock").write_text("")
    before = (app.repo / PROJECT).read_text()
    r = click(app, sha)
    (app.repo / ".git" / "index.lock").unlink()
    assert r.json()["error"]["code"] == "COMMIT_FAILED" and str(app.repo) not in r.text, r.text
    assert accepted(app) is None and (app.repo / PROJECT).read_text() == before and pending(app)["test"]["sha256"] == sha


@pytest.mark.parametrize("line", ["python3 a.py\nrm x", "   \x00  "], ids=["two lines", "a control character"])
def test_a_typed_text_that_cannot_be_a_command_writes_nothing(app, line):
    name(app, "python3 one.py")
    before = state(app)
    r = click(app, pending(app)["test"]["sha256"], line=line)
    assert r.status_code == 422, r.text
    assert accepted(app) is None and state(app) == before


def test_the_architect_cannot_name_two_lines(app):
    with pytest.raises(commands.CommandError):
        name(app, "python3 a.py\nrm x")
    assert pending(app) == {}


def test_a_checkout_on_another_branch_is_left_alone(app):
    name(app, "python3 one.py")
    run_git(app.repo, "checkout", "-q", "-b", "mine")
    before = state(app)
    r = click(app, pending(app)["test"]["sha256"])
    assert r.json()["error"]["code"] == "WRONG_BRANCH", r.text
    assert accepted(app) is None and state(app) == before


def test_only_the_moshpit_page_can_accept(app):
    name(app, "python3 one.py")
    before = state(app)
    r = app.post(ADOPT, json={"name": "test", "sha256": pending(app)["test"]["sha256"]})
    assert r.status_code == 403 and accepted(app) is None and state(app) == before


def test_a_line_from_the_project_file_is_accepted_without_a_new_commit(app):
    (app.repo / PROJECT).write_text((app.repo / PROJECT).read_text() + "test_command: python3 one.py\n")
    run_git(app.repo, "commit", "-q", "-am", "a command")
    assert app.post("/v1/projects/demo/sync").status_code == 200
    before = state(app)
    r = click(app, pending(app)["test"]["sha256"], line="python3 other.py")  # no line can be typed over a file's
    assert r.status_code == 200, r.text
    assert accepted(app) == ["python3", "one.py"] and state(app) == before


def test_a_project_file_the_line_cannot_be_added_to_is_left_alone(app):
    (app.repo / PROJECT).write_text((app.repo / PROJECT).read_text() + "...\n")
    run_git(app.repo, "commit", "-q", "-am", "a block")
    name(app, "python3 one.py")
    before = state(app)
    r = click(app, pending(app)["test"]["sha256"])
    assert r.json()["error"]["code"] == "PROJECT_FILE_UNREADABLE", r.text
    assert accepted(app) is None and state(app) == before


def test_the_architect_is_told_when_the_name_is_refused(app):
    said = app.portal.call(app.app.state.flow.doc_update, "demo", "A-03", "architecture", "decisions", "Python.", True,
                           "python3 a.py\nrm x")
    assert "refused" in said and pending(app) == {}


def test_a_command_of_the_project_file_is_not_replaced_by_the_architects(app):
    (app.repo / PROJECT).write_text((app.repo / PROJECT).read_text() + "test_command: make check  # keep\n")
    run_git(app.repo, "commit", "-q", "-am", "a command")
    assert app.post("/v1/projects/demo/sync").status_code == 200
    offer = pending(app)["test"]["sha256"]
    assert "not offered" in name(app, "python3 a.py")
    assert pending(app)["test"]["sha256"] == offer and pending(app)["test"]["text"] == "make check"


def test_accepting_never_overwrites_a_line_the_file_has_got_meanwhile(app):
    name(app, "python3 a.py")
    (app.repo / PROJECT).write_text((app.repo / PROJECT).read_text() + "test_command: make check\n")
    run_git(app.repo, "commit", "-q", "-am", "a command moshpit has not read")
    before = state(app)
    r = click(app, pending(app)["test"]["sha256"])
    assert r.json()["error"]["code"] == "PROJECT_HAS_COMMAND", r.text
    assert accepted(app) is None and state(app) == before


def test_the_tool_passes_the_named_command_on():
    seen = []

    class Tools:
        async def architecture_update(self, *args):
            seen.append(args)
            return "ok"

    tool = {t.name: t for t in build_tools(Tools(), role_id="architect")}["moshpit_architecture_update"]
    asyncio.run(tool.handler({"section": "decisions", "test_run_command": "python3 a.py"}))
    assert seen == [("decisions", None, None, "python3 a.py", None)]


def test_the_same_line_in_the_file_is_accepted_and_left_as_it_is(app):
    name(app, "python3 a.py")
    (app.repo / PROJECT).write_text((app.repo / PROJECT).read_text() + "test_command: python3 a.py  # keep\n")
    run_git(app.repo, "commit", "-q", "-am", "the same line")
    before = state(app)
    assert click(app, pending(app)["test"]["sha256"]).status_code == 200
    assert accepted(app) == ["python3", "a.py"] and state(app) == before


def test_a_broken_project_file_is_left_alone(app):
    name(app, "python3 a.py")
    (app.repo / PROJECT).write_text((app.repo / PROJECT).read_text() + "test_command: [\n")
    run_git(app.repo, "commit", "-q", "-am", "broken")
    before = state(app)
    r = click(app, pending(app)["test"]["sha256"])
    assert r.json()["error"]["code"] == "PROJECT_FILE_UNREADABLE", r.text
    assert accepted(app) is None and state(app) == before


def test_a_project_file_that_cannot_be_read_as_text_is_left_alone(app):
    name(app, "python3 a.py")
    (app.repo / PROJECT).write_bytes((app.repo / PROJECT).read_bytes() + b"# \xff\n")
    run_git(app.repo, "commit", "-q", "-am", "not text")
    before = (app.repo / PROJECT).read_bytes(), run_git(app.repo, "rev-parse", "HEAD")
    r = click(app, pending(app)["test"]["sha256"])
    assert r.json()["error"]["code"] == "PROJECT_FILE_UNREADABLE", r.text
    assert accepted(app) is None
    assert ((app.repo / PROJECT).read_bytes(), run_git(app.repo, "rev-parse", "HEAD")) == before


def test_after_an_accept_the_architects_name_offers_nothing(app):
    name(app, "python3 a.py")
    assert click(app, pending(app)["test"]["sha256"]).status_code == 200
    assert "accepted test command already" in name(app, "python3 b.py")
    assert "test" not in pending(app)


def test_the_wait_says_that_the_architect_named_the_command(app):
    name(app, "python3 a.py")
    c = conn(app)
    try:
        why = commands.waiting(c, "demo", "test")
    finally:
        c.close()
    assert "the architect named is not accepted yet" in why


def test_an_offer_replaced_while_the_click_waited_puts_no_line_on_main(app):
    name(app, "python3 one.py")
    old = pending(app)["test"]["sha256"]
    name(app, "python3 two.py")
    before = state(app)
    c = conn(app)
    try:
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        with pytest.raises(commands.CommandError) as refused:
            testline.commit_it(c, project, "test", old, "python3 typed.py", "local")
    finally:
        c.close()
    assert refused.value.code == "PROPOSAL_CHANGED" and state(app) == before
