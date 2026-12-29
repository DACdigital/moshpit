"""The app's start command the architect names (flow/testline.py): offered beside the test command, and in force and in
project.yaml only by the person's click. The address is moshpit's own."""

import asyncio

import pytest
import yaml

from moshpit import commands
from moshpit.flow import testline
from moshpit.workers.mcp import build_tools
from tests.conftest import run_git
from tests.test_command_routes import OWN
from tests.test_named_test_command import ADOPT, PROJECT, app, conn, name, pending, state  # noqa: F401

START = "npm run dev -- --port {port}"
ADDRESS = "http://127.0.0.1:{port}/"


def start(app, text: str) -> str:
    c = conn(app)
    try:
        return testline.name_start(c, "demo", "A-03", text)
    finally:
        c.close()


def accepted(app):
    c = conn(app)
    try:
        return commands.get(c, "demo", "mobile_start")
    finally:
        c.close()


def click(app, sha256: str, **body):
    return app.post(ADOPT, headers=OWN, json={"name": "mobile_start", "sha256": sha256, **body})


def add(app, text: str) -> None:
    (app.repo / PROJECT).write_text((app.repo / PROJECT).read_text() + text)
    run_git(app.repo, "commit", "-q", "-am", "by hand")


def test_a_named_start_command_is_only_offered_beside_the_test_command(app):
    name(app, "python3 -m pytest")
    before = state(app)
    assert "waits for the person" in start(app, START)
    assert set(pending(app)) == {"test", "mobile_start"} and pending(app)["mobile_start"]["text"] == START
    assert accepted(app) is None and state(app) == before
    assert app.post("/v1/projects/demo/sync").status_code == 200
    assert "mobile_start" in pending(app)  # no file holds it yet


def test_accepting_both_commits_each_and_writes_moshpits_address(app):
    name(app, "python3 -m pytest")
    start(app, START)
    offers = pending(app)
    r = app.post(ADOPT, headers=OWN, json={"name": "test", "sha256": offers["test"]["sha256"]})
    assert r.status_code == 200, r.text
    r = click(app, offers["mobile_start"]["sha256"])
    assert r.status_code == 200, r.text
    assert accepted(app) == ["npm", "run", "dev", "--", "--port", "{port}"]
    written = yaml.safe_load((app.repo / PROJECT).read_text())
    assert written["mobile_check"] == {"start_command": START, "url": ADDRESS}
    assert written["test_command"] == "python3 -m pytest"
    assert run_git(app.repo, "status", "--porcelain") == ""
    assert run_git(app.repo, "show", "--name-only", "--format=", "HEAD") == PROJECT
    assert app.post("/v1/projects/demo/sync").status_code == 200
    assert pending(app) == {}


@pytest.mark.parametrize("text", ["npm run dev", "npm run dev -- --port ${port}", "npm start {port}\nrm x"],
                         ids=["no-port", "the-shells-variable", "two-lines"])
def test_a_command_that_cannot_serve_is_not_offered_and_cannot_be_typed(app, text):
    with pytest.raises(commands.CommandError):
        start(app, text)
    assert pending(app) == {}
    start(app, START)
    before = state(app)
    r = click(app, pending(app)["mobile_start"]["sha256"], line=text)
    assert r.status_code == 422, r.text
    assert accepted(app) is None and state(app) == before


def test_the_persons_own_command_wins_and_the_architect_is_not_heard_again(app):
    start(app, START)
    assert click(app, pending(app)["mobile_start"]["sha256"], line="python3 app.py {port}").status_code == 200
    assert accepted(app) == ["python3", "app.py", "{port}"]
    assert "accepted start command already" in start(app, START)
    assert pending(app) == {}


# every one of them sets mobile_check, also those that a search of the text for the key does not find
SPELLINGS = {"url-only": "mobile_check:\n  url: 'http://localhost:3000'\n", "empty": "mobile_check: {}\n",
             "bare": "mobile_check:\n", "quoted": '"mobile_check":\n  url: \'http://localhost:3000\'\n',
             "single-quoted": "'mobile_check' :\n  url: 'http://localhost:3000'\n",
             "complex-key": "? mobile_check\n: {url: 'http://localhost:3000'}\n",
             "escaped": '"mobile\\x5fcheck": {}\n'}


@pytest.mark.parametrize("block", SPELLINGS.values(), ids=SPELLINGS.keys())
def test_a_project_with_a_mobile_check_gets_no_offer(app, block):
    add(app, block)
    assert "not offered" in start(app, START)
    assert pending(app) == {}


@pytest.mark.parametrize("block", SPELLINGS.values(), ids=SPELLINGS.keys())
def test_accepting_never_overwrites_a_block_the_file_has_got_meanwhile(app, block):
    start(app, START)
    add(app, block)
    before = state(app)
    r = click(app, pending(app)["mobile_start"]["sha256"])
    assert r.json()["error"]["code"] == "PROJECT_HAS_COMMAND", r.text
    assert accepted(app) is None and state(app) == before


def test_the_same_block_in_the_file_is_accepted_and_left_as_it_is(app):
    start(app, START)
    add(app, f"mobile_check:\n  start_command: {START}  # keep\n  url: '{ADDRESS}'\n")
    before = state(app)
    r = click(app, pending(app)["mobile_start"]["sha256"])
    assert r.status_code == 200, r.text
    assert state(app) == before


def test_the_architect_hears_what_was_offered_and_what_was_refused(app):
    update = app.app.state.flow.doc_update
    said = app.portal.call(update, "demo", "A-03", "architecture", "decisions", "Node.", True, None, START)
    assert "start command waits" in said and "mobile_start" in pending(app)
    said = app.portal.call(update, "demo", "A-03", "architecture", "decisions", "Node.", True, None, "npm start")
    assert "start command was refused" in said


def test_the_tool_passes_the_start_command_on():
    seen = []

    class Tools:
        async def architecture_update(self, *args):
            seen.append(args)
            return "ok"

    tool = {t.name: t for t in build_tools(Tools(), role_id="architect")}["moshpit_architecture_update"]
    asyncio.run(tool.handler({"section": "decisions", "app_start_command": START}))
    assert seen == [("decisions", None, None, None, START)]


@pytest.mark.parametrize("more", [b"# \xff\n", b"no_such_key: 1\n"], ids=["not-text", "does-not-load"])
def test_a_project_file_that_cannot_be_read_gets_no_offer(app, more):
    (app.repo / PROJECT).write_bytes((app.repo / PROJECT).read_bytes() + more)
    with pytest.raises(commands.CommandError) as refused:
        start(app, START)
    assert refused.value.code == "PROJECT_FILE_UNREADABLE" and pending(app) == {}


def test_a_project_file_the_block_cannot_be_added_to_is_left_alone(app):
    add(app, "...\n")  # the end of the document: nothing may follow it
    start(app, START)
    before = state(app)
    r = click(app, pending(app)["mobile_start"]["sha256"])
    assert r.json()["error"]["code"] == "PROJECT_FILE_UNREADABLE", r.text
    assert accepted(app) is None and state(app) == before
