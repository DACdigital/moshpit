"""After the push of a task branch in autonomous mode, moshpit opens the task's pull request. `gh`, the agents and the ssh
in front of the server are fake; the app, the mirror and the server repo are real. Keys and tokens are FAKE."""

import json
import threading

import pytest
import yaml

from moshpit import stops
from moshpit.flow import forge_flow
from tests.forge_helpers import write_token
from tests.test_flow import build_flow, build_one  # noqa: F401  (build_flow is a fixture)
from tests.test_forge_pr import FakeGh
from tests.test_mirror_trust_host import BLOB
from tests.test_push_caller import forge, held, needs_sandbox  # noqa: F401  (forge is a fixture)
from tests.test_push_task import w  # noqa: F401  (fixture)

REMOTE = "git@github.com:acme/repo.git"
FORGE = {"kind": "github", "host": "github.com", "token": "acme", "approved": {"by": "Owner", "at": "2026-12-18"}}
FAKE_KEY = "gh" + "p_" + "Fake0" * 8


def configure(data, pid, key, forge=FORGE, **push):  # noqa: F811
    (data / "known_hosts" / pid).write_text(f"github.com ssh-ed25519 {BLOB}\n")
    write_token(data)
    section = {"push": {"remote": REMOTE, "key": key, **push}, **({"forge": forge} if forge else {})}
    (data / "integrations.yaml").write_text(yaml.safe_dump({pid: section}))


@pytest.fixture
def p(w):  # noqa: F811
    """A project in autonomous mode whose task T-1 was just pushed."""
    w.gh, w.sha = FakeGh(), w.task()
    configure(w.data, "p", w.key)
    w.sql("UPDATE project SET autonomy = 'autonomous'")
    assert w.push()["code"] == "OK"
    w.open = lambda stopping=None, runner=w.gh: forge_flow.open_after_push(
        w.conn, w.project, "T-1", run_id="R-1", sha=w.sha, runner=runner, stopping=stopping)
    w.row = lambda: dict(w.conn.execute("SELECT * FROM task WHERE id = 'T-1'").fetchone())
    w.notes = lambda: forge_flow.waiting(w.conn, w.project)
    return w


def test_one_pull_request_is_opened_and_a_later_push_opens_no_other(p):
    assert [n["id"] for n in p.notes()] == ["T-1"]
    assert p.open()["ok"]
    [pr] = p.gh.prs
    assert (pr["sent"]["head"], pr["sent"]["base"], pr["sent"]["draft"]) == ("task/T-1", "main", True)
    assert p.row()["pr_number"] == pr["number"] and p.notes() == []
    pr["state"], calls = "closed", len(p.gh.calls)  # a person closed it: it stays closed
    assert p.open() is None and len(p.gh.calls) == calls


def test_a_pull_request_that_moshpit_did_not_note_is_found_again(p):
    p.open()
    p.sql("UPDATE task SET pr_number = NULL, pr_url = NULL, forge_state = NULL")  # moshpit crashed after the create
    assert p.open()["created"] is False and len(p.gh.prs) == 1 and p.row()["pr_number"] == 7


OFF = {
    "supervised": lambda p: p.sql("UPDATE project SET autonomy = 'supervised'"),
    "supervised with the push on": lambda p: (configure(p.data, "p", p.key, task_branches=True, branches=["task/*"]),
                                              OFF["supervised"](p)),
    "push switched off": lambda p: configure(p.data, "p", p.key, task_branches=False),
    "branch not allowed": lambda p: configure(p.data, "p", p.key, branches=["main"]),
    "gitlab": lambda p: configure(p.data, "p", p.key, remote="git@gitlab.com:acme/repo.git",
                                  forge={**FORGE, "kind": "gitlab", "host": "gitlab.com"}),
}


@pytest.mark.parametrize("change", OFF.values(), ids=OFF)
def test_where_no_pull_request_is_wanted_nothing_is_called_or_shown(p, change):
    change(p)
    assert p.open() is None and p.gh.calls == [] and p.row()["forge_error"] is None
    assert not [n for n in p.notes() if "pull request" in n["title"] + n["text"]]


MISSING = {
    "no forge section": (None, "a forge section in integrations.yaml"),
    "not approved": ({**FORGE, "approved": None}, "approved: {by, at}"),
    "no token file": ({**FORGE, "token": "other"}, "the token file is missing"),
}


@pytest.mark.parametrize(("section", "says"), MISSING.values(), ids=MISSING)
def test_the_page_says_what_the_pull_requests_need(p, section, says):
    configure(p.data, "p", p.key, forge=section)
    assert p.open() is None and p.gh.calls == []
    [note] = p.notes()
    assert note["id"] == "" and note["title"] == "Pull requests are not opened yet" and says in note["text"]
    assert str(p.data) not in note["text"]


def test_a_failure_is_shown_and_the_next_push_tries_again(p):
    p.gh.fail["create"] = ("gh: FAKE words of the server (HTTP 502)", 1)
    assert p.open()["ok"] is False
    [note] = p.notes()
    assert note["id"] == "T-1" and note["text"] == (
        "No pull request yet: GitHub did not do it (HTTP 502). The next push of this task tries again.")
    assert p.push()["code"] == "NO_NEW_COMMITS"  # the push itself is not lost
    kill(p)
    assert p.push()["code"] == "STOPPED"  # a push that did not happen is told alone
    assert [n["text"].split(":")[0] for n in p.notes()] == ["Not pushed"]
    stops.lift(p.conn, "p")
    p.conn.commit()
    p.push()
    assert p.open()["ok"] and p.notes() == [] and p.row()["forge_error"] is None


@pytest.mark.parametrize("field", ["title", "description"])
def test_a_credential_in_the_text_is_not_sent(p, field):
    p.sql(f"UPDATE task SET {field} = ?", f"use {FAKE_KEY} here")
    assert p.open()["ok"] is False and p.gh.calls == []
    [note] = p.notes()
    assert "credential" in note["text"] and FAKE_KEY not in note["text"] + json.dumps(p.row()["forge_error"])


def kill(p):
    stops.stop(p.conn, "p", stops.PROJECT)
    p.conn.commit()


STOPS = {
    "kill": (kill, True), "server stops": (lambda p: p.stopping.set(), True),
    "held": (lambda p: p.sql("INSERT INTO dispatch_hold VALUES ('p','T-1','po','why','t')"), False),
    "task done": (lambda p: p.sql("UPDATE task SET status = 'done'"), False),
    "supervised": (OFF["supervised"], False),
}


@pytest.mark.parametrize("when", ["before", "after the search"])
@pytest.mark.parametrize(("stop", "again"), STOPS.values(), ids=STOPS)
def test_after_a_stop_nothing_is_created(p, stop, again, when):
    p.stopping = threading.Event()

    def runner(argv, **k):
        out = p.gh(argv, **k)
        stop(p)
        return out
    if when == "before":
        stop(p)
    p.open(p.stopping, p.gh if when == "before" else runner)
    assert p.gh.prs == [] and len(p.gh.calls) == (0 if when == "before" else 1)
    if when == "before":  # no attempt, so no failure either
        assert p.row()["forge_error"] is None
    assert held(p.conn) == ([["p", "T-1", "R-1", p.sha]] if again else [])


# ---------------------------------------------------------------- in the app


@needs_sandbox
def test_a_run_that_ends_opens_the_pull_request_and_a_kill_only_delays_it(forge):  # noqa: F811
    f, gh = forge.f, FakeGh()
    flow, killed = f.c.app.state.flow, []

    def runner(argv, **k):
        if not killed:
            killed.append(1)
            with flow.conn() as c:
                stops.stop(c, "demo", stops.PROJECT)
                c.commit()
        return gh(argv, **k)
    flow.pr_runner = runner
    configure(forge.data, "demo", forge.key)
    f.ok(f.c.put("/v1/projects/demo/autonomy", json={"autonomy": "autonomous"}))
    tid = build_one(f)[0]
    f.until(lambda: forge.held(), "the step waits")
    assert gh.prs == [] and forge.branch(tid) == forge.head(tid)
    with flow.conn() as c:
        stops.lift(c, "demo")
        c.commit()
    f.c.portal.call(flow.push_held, *json.loads(forge.held()[0]["args"]))
    f.until(lambda: gh.prs, "the pull request")
    f.until(lambda: f.sql("SELECT pr_number FROM task WHERE id = ?", tid)[0]["pr_number"], "it is noted")
    assert [pr["head"] for pr in gh.prs] == [f"task/{tid}"] and f.get("/next").json()["not_pushed"] == []


@needs_sandbox
def test_a_refused_push_opens_no_pull_request(forge):  # noqa: F811
    f, gh = forge.f, FakeGh()
    f.c.app.state.flow.pr_runner = gh
    configure(forge.data, "demo", forge.key)
    f.ok(f.c.put("/v1/projects/demo/autonomy", json={"autonomy": "autonomous"}))
    (forge.data / "known_hosts" / "demo").unlink()
    build_one(f)
    f.until(lambda: forge.rows(), "the audit row")
    forge.runs_ended()
    names = lambda: [getattr(t.get_coro(), "__name__", "") for t in list(f.c.app.state.flow.background)]  # noqa: E731
    f.until(lambda: "_push_task" not in names(), "the step is over")
    assert forge.rows()[0]["code"] == "HOST_NOT_CONFIRMED" and gh.calls == []
