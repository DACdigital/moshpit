"""After the push of a task branch in autonomous mode, moshpit opens the task's pull request. `gh`, the agents and the ssh
in front of the server are fake; the app, the mirror and the server repo are real. Keys and tokens are FAKE."""

import json
import subprocess
import threading

import pytest
import yaml

from moshpit import stops
from moshpit.flow import forge_flow
from moshpit.integrations import forge_config, task_push
from tests.conftest import run_git
from tests.forge_helpers import write_token
from tests.test_flow import build_flow, build_one  # noqa: F401  (build_flow is a fixture)
from tests.test_forge_pr import FakeGh
from tests.test_mirror_trust_host import BLOB
from tests.test_push_caller import forge, held, needs_sandbox  # noqa: F401  (forge is a fixture)
from tests.test_push_task import w  # noqa: F401  (fixture)

REMOTE = "git@github.com:acme/repo.git"
FORGE = {"kind": "github", "host": "github.com", "token": "acme", "approved": {"by": "Owner", "at": "2026-12-18"}}
FAKE_KEY = "gh" + "p_" + "Fake0" * 8


def configure(data, pid, key, forge=FORGE, review_posting=True, **push):  # noqa: F811
    (data / "known_hosts" / pid).write_text(f"github.com ssh-ed25519 {BLOB}\n")
    write_token(data)
    section = {"push": {"remote": REMOTE, "key": key, **push}, **({"forge": forge} if forge else {})}
    if not review_posting:
        section["review_posting"] = {"enabled": False}
    (data / "integrations.yaml").write_text(yaml.safe_dump({pid: section}))


def pushed(w, sha):  # noqa: F811
    """A project in autonomous mode that just pushed `sha` for its task T-1."""
    w.gh, w.sha = FakeGh(), sha
    configure(w.data, "p", w.key)
    w.sql("UPDATE project SET autonomy = 'autonomous'")
    assert w.push()["code"] == "OK"
    w.open = lambda stopping=None, runner=w.gh: forge_flow.open_after_push(
        w.conn, w.project, "T-1", run_id="R-1", sha=w.sha, runner=runner, stopping=stopping)
    w.row = lambda: dict(w.conn.execute("SELECT * FROM task WHERE id = 'T-1'").fetchone())
    w.notes = lambda: forge_flow.waiting(w.conn, w.project)
    return w


@pytest.fixture
def p(w):  # noqa: F811
    return pushed(w, w.task())


def no_commit(w):  # noqa: F811
    w.start()
    return w.imported(run_git(w.work, "rev-parse", "HEAD"))


def no_commit_and_main_is_ahead(w):  # noqa: F811
    w.commit({"plan.md": "x\n"})
    return no_commit(w)


def already_in_the_servers_main(w):  # noqa: F811
    sha = w.task()
    run_git(w.work, "push", "-q", str(w.server), f"{sha}:refs/heads/main")
    return sha


@pytest.mark.parametrize("work", [no_commit, no_commit_and_main_is_ahead, already_in_the_servers_main])
def test_a_branch_with_nothing_of_its_own_waits_for_its_first_commit(w, work):  # noqa: F811
    p = pushed(w, work(w))
    assert p.open()["kind"] == "empty" and p.open() is None and p.gh.calls == []
    assert p.notes() == [] and p.row()["forge_error"] is None
    assert p.conn.execute("SELECT COUNT(*) FROM audit_event WHERE action = 'forge pr'").fetchone()[0] == 1  # told once
    p.sha = w.imported(w.commit({"new.txt": "x\n"}))
    assert w.push()["code"] == "OK" and [n["id"] for n in p.notes()] == ["T-1"]
    assert p.open()["ok"] and len(p.gh.prs) == 1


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
    assert [n["text"] for n in p.notes()] == ["No pull request yet. The next push of this task tries again."]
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
    "not approved": ({**FORGE, "approved": None}, "Missing: approved: {by, at} in the forge section"),
    "no token key": ({k: v for k, v in FORGE.items() if k != "token"}, "forge.token is missing"),
    "no token file": ({**FORGE, "token": "other"}, "the token file is missing"),
}


@pytest.mark.parametrize(("section", "says"), MISSING.values(), ids=MISSING)
def test_the_page_says_what_the_pull_requests_need(p, section, says):
    configure(p.data, "p", p.key, forge=section)
    assert p.open() is None and p.gh.calls == []
    [note] = p.notes()
    assert note["id"] == "" and note["title"] == "Pull requests are not opened yet" and says in note["text"]
    assert str(p.data) not in note["text"]
    configure(p.data, "p", "/no/such/key", forge=section)
    assert [n["title"] for n in p.notes()] == ["Task branches are not pushed yet"]  # first things first


def fails(error):
    def runner(argv, **k):
        raise error
    return runner


def answers(text):
    return lambda argv, **k: subprocess.CompletedProcess(argv, 0, text, "")


@pytest.mark.parametrize(("runner", "says"), [
    (fails(subprocess.TimeoutExpired(["gh", "FAKE words"], 60)), "GitHub did not answer in time"),
    (fails(FileNotFoundError(2, "FAKE words", "gh")), "moshpit could not start `gh`; is it installed?"),
    (answers('[{"number": "FAKE words"}]'), "moshpit could not open it; the audit log says why"),
    (answers("FAKE words"), "GitHub did not do it"),
    (fails(OSError("FAKE words")), "moshpit could not open it; the audit log says why")])
def test_the_page_never_repeats_an_error(p, runner, says):
    assert p.open(runner=runner)["ok"] is False
    assert [n["text"] for n in p.notes()] == [f"No pull request yet: {says}. The next push of this task tries again."]


def test_a_token_file_that_goes_bad_is_named(p, monkeypatch):
    monkeypatch.setattr(forge_config.ForgeConfig, "token", lambda self: forge_config.read_token_file(p.data, "gone"))
    assert p.open()["ok"] is False and p.gh.calls == []
    assert "token file refused: the token file is missing. The next" in p.notes()[0]["text"]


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


LATER = "The commits go with the next push of this task."
STOPS = {
    "kill": (kill, "the project is stopped. Start the lead to push again."),
    "server stops": (lambda p: p.stopping.set(), "moshpit was stopped during the push. It tries again when it starts."),
    "paused": (lambda p: p.sql("INSERT INTO dispatch_state (project_id, paused_at) VALUES ('p', 't')"),
               f"a person paused the project. {LATER}"),
    "held": (lambda p: p.sql("INSERT INTO dispatch_hold VALUES ('p','T-1','po','why','t')"),
             f"a person holds this task. {LATER}"),
    "task stopped": (lambda p: (stops.stop_work(p.conn, "p", "T-1"), p.conn.commit()),
                     "a person stopped this task. moshpit opens the pull request when a person starts it again."),
    "task done": (lambda p: p.sql("UPDATE task SET status = 'done'"), None),
    "supervised": (OFF["supervised"], None),
}


@pytest.mark.parametrize("when", ["before", "after the search"])
@pytest.mark.parametrize("why", STOPS)
def test_after_a_stop_nothing_is_created(p, why, when):
    stop, says = STOPS[why]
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
    assert held(p.conn) == ([["p", "T-1", "R-1", p.sha]] if why in ("kill", "server stops", "task stopped") else [])
    if says and when != "before":
        assert [n["text"] for n in p.notes()] == [f"No pull request yet: {says}"]


def test_after_the_stop_of_the_task_the_stored_push_opens_the_pull_request(p):
    STOPS["task stopped"][0](p)
    assert p.open() is None and held(p.conn)
    stops.lift_work(p.conn, "p", "T-1")
    p.conn.commit()
    assert p.push()["code"] == "NO_NEW_COMMITS" and p.open()["ok"] and len(p.gh.prs) == 1


def test_only_the_commit_on_the_server_waits_for_a_stopped_task(p):
    waits = lambda sha: task_push.waits_for_task(p.conn, "p", "T-1", sha)  # noqa: E731
    assert not waits(p.sha)
    STOPS["task stopped"][0](p)
    assert waits(p.sha) and not waits("a" * 40)  # another commit still has to be pushed


# ---------------------------------------------------------------- in the app


@needs_sandbox
def test_a_run_that_ends_opens_the_pull_request_and_a_kill_only_delays_it(forge, monkeypatch):  # noqa: F811
    f, gh = forge.f, FakeGh()
    flow, killed, events = f.c.app.state.flow, [], []
    publish = flow.bus.publish
    monkeypatch.setattr(flow.bus, "publish", lambda e: (events.append(e["kind"]), publish(e)))

    def runner(argv, **k):
        if not killed:
            killed.append("push" in events)
            with flow.conn() as c:
                stops.stop(c, "demo", stops.PROJECT)
                c.commit()
        return gh(argv, **k)
    flow.pr_runner = runner
    # The review is posted beside the push, with the same `gh`: it could make the first call and stop the project.
    configure(forge.data, "demo", forge.key, review_posting=False)
    f.ok(f.c.put("/v1/projects/demo/autonomy", json={"autonomy": "autonomous"}))
    tid = build_one(f)[0]
    f.until(lambda: forge.held(), "the step waits")
    assert gh.prs == [] and forge.branch(tid) == forge.head(tid)
    assert killed == [True]  # the page knows of the push before the first call to GitHub
    with flow.conn() as c:
        stops.lift(c, "demo")
        c.commit()
    f.c.portal.call(flow.push_held, *json.loads(forge.held()[0]["args"]))
    f.until(lambda: gh.prs, "the pull request")
    f.until(lambda: f.sql("SELECT pr_number FROM task WHERE id = ?", tid)[0]["pr_number"], "it is noted")
    assert [pr["head"] for pr in gh.prs] == [f"task/{tid}"] and f.get("/next").json()["not_pushed"] == []


@needs_sandbox
def test_a_stop_of_the_task_delays_its_pull_request_and_replays_write_nothing(forge):  # noqa: F811
    f, gh = forge.f, FakeGh()
    flow, stopped = f.c.app.state.flow, []

    def runner(argv, **k):
        if not stopped and argv[1:3] != ["pr", "list"]:
            stopped.append(f.sql("SELECT id FROM task")[0]["id"])
            with flow.conn() as c:
                stops.stop_work(c, "demo", stopped[0])
                c.commit()
        return gh(argv, **k)
    flow.pr_runner = runner
    configure(forge.data, "demo", forge.key)
    f.ok(f.c.put("/v1/projects/demo/autonomy", json={"autonomy": "autonomous"}))
    tid = build_one(f)[0]
    f.until(lambda: forge.held(), "the step waits")

    def replay():
        f.c.portal.call(flow._replay_held)
        f.until(lambda: not flow.background, "the steps are over")
    f.until(lambda: not flow.background, "the steps are over")
    rows, step = len(forge.rows()), forge.held()
    replay()
    replay()
    assert stopped == [tid] and gh.prs == [] and len(forge.rows()) == rows and forge.held() == step
    with flow.conn() as c:
        stops.lift_work(c, "demo", tid)
        c.commit()
    replay()
    replay()
    assert [pr["head"] for pr in gh.prs] == [f"task/{tid}"] and forge.held() == []


@needs_sandbox
def test_an_open_page_hears_of_a_run_without_a_commit(forge, monkeypatch):  # noqa: F811
    """After the event of the push the page shows the task; the next event takes it away."""
    f, gh, seen = forge.f, FakeGh(), []
    flow = f.c.app.state.flow
    publish = flow.bus.publish

    def told(e):
        if e["kind"] == "push" or "push" in [k for k, _ in seen]:
            seen.append((e["kind"], bool(f.sql("SELECT 1 FROM audit_event WHERE action = 'forge pr'"))))
        publish(e)
    monkeypatch.setattr(flow.bus, "publish", told)
    flow.pr_runner = gh
    configure(forge.data, "demo", forge.key)
    f.ok(f.c.put("/v1/projects/demo/autonomy", json={"autonomy": "autonomous"}))

    async def nothing(client, text, tools):
        await tools.done("nothing to change", [])
    f.script.on["backend-dev"] = nothing
    tid = f.plan_and_approve_specs()[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: ("task", True) in seen, "the task is told after the step was skipped")
    assert [c for c, _, _ in gh.calls if c[1] == "api"] == []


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
    assert forge.rows()[0]["code"] == "HOST_NOT_CONFIRMED"
    assert [c for c, _, _ in gh.calls if c[1] == "api"] == []  # `gh pr list` is the review's own search
