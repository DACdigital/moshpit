"""The merge step runs by itself: after the merge gate and then on a timer. After two hours of waiting, and at a stop, the
project page says why. The repository on the server is a real bare one; `gh` is fake. No network, no wall clock."""

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from moshpit import audit, stops
from moshpit.flow import github_merge, github_wait, merge, plan_run
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.test_flow import build_flow  # noqa: F401  (build_flow is a fixture)
from tests.test_github_merge import Server, said
from tests.test_push_task import run_git
from tests.test_merge_on_github import SUPERVISED, approved_at_the_gate
from tests.test_open_pr import FORGE, configure
from tests.test_pr_ready import app  # noqa: F401  (app is a fixture)
from tests.test_push_caller import forge, needs_sandbox  # noqa: F401  (forge is a fixture)
from tests.waiting import WAIT_S

pytestmark = needs_sandbox

HOUR = 3600


def waiting_task(app, plan_merged=True):  # noqa: F811
    """A task built to merge on GitHub at its open gate, moshpit's review posted. `decide` approves the gate.
    `plan_merged`: the first plan pull request is behind the project, as the audit log says."""
    tid, gate_id = approved_at_the_gate(app, on=True)
    if plan_merged:
        with app.flow.conn() as c:
            audit.record(c, "demo", plan_run.ACTION, "project", "demo", {"repo": "acme/repo", "first": True},
                         actor_type="moshpit", actor_id="moshpit")
            c.commit()
    server = Server(app, tid)
    server.runs = [said("queued", None)]
    seconds, later = [1000.0], [timedelta()]
    flow = app.flow
    flow.pr_runner = server
    flow.github_clock = lambda: seconds[0]
    flow.github_now = lambda: datetime.now(UTC) + later[0]
    with flow.conn() as c:
        c.execute("INSERT INTO review_post (project_id, review_uid, task_id, pr, github_review_id, created_at)"
                  " SELECT r.project_id, r.uid, r.task_id, t.pr_number, 99, r.created_at FROM review r JOIN task t"
                  " ON t.project_id = r.project_id AND t.id = r.task_id WHERE r.task_id = ?", (tid,))
        c.commit()

    def look(after=0):
        seconds[0] += after
        later[0] += timedelta(seconds=after)
        app.f.c.portal.call(flow.github_pass)
        app.idle()

    def decide():
        out = app.f.ok(app.f.decide(gate_id))
        app.idle()
        return out

    server.look, server.decide, server.tid, server.gate_id = look, decide, tid, gate_id
    server.page = lambda: [e["text"] for e in app.f.ok(app.f.c.get("/v1/projects/demo/next"))["merge_waits"]
                           if e["id"] == tid]
    server.status = lambda: app.f.sql("SELECT status FROM task WHERE id = ?", tid)[0]["status"]
    return server


@pytest.fixture
def m(app):  # noqa: F811
    return waiting_task(app)


def test_the_approval_starts_the_merge_and_the_timer_finishes_it(m):
    out = m.decide()
    assert out["effects"]["merge"] == {"outcome": "github"}
    assert [end for end, _ in m.calls]  # the first look went without a timer
    assert not m.app.f.sql("SELECT 1 FROM audit_event WHERE action = ?", approvals.STEP_FAILED)
    m.runs = [said()]
    m.look()
    assert m.status() == "review"  # green has to last
    m.look(after=120)
    assert m.status() == "done" and m.merge_calls() == [{"sha": m.sha, "merge_method": "merge"}]
    assert m.page() == []
    kept = m.app.f.sql("SELECT json_extract(detail, '$.outcome') AS o FROM audit_event WHERE action = ?",
                       github_wait.ACTION)
    assert {r["o"] for r in kept} == {"wait"}  # what is done is not kept as a wait
    m.look()
    assert [end for end, _ in m.calls][-1] == "branch"  # the phase ended: GitHub's main lacks no plan change, read once
    calls = len(m.calls)
    m.look(after=3 * HOUR)
    assert len(m.calls) == calls and m.page() == []  # a task that is done waits for nothing


def test_nothing_is_read_before_the_gate_is_approved(m):
    m.look(after=3 * HOUR)
    assert not m.calls and m.page() == []


def test_the_first_look_after_a_long_gap_does_not_tell_that_checks_just_settle(m):
    m.app.flow.merge_on_github = False
    m.app.f.c.portal.call(m.app.flow.stop_github_timer)
    m.runs = [said()]
    m.app.flow.github_now = lambda: datetime.now(UTC) + timedelta(hours=3)
    m.app.flow.merge_on_github = True
    m.decide()
    assert m.page() == [] and not m.merge_calls()


def test_one_step_at_a_time_for_a_project(m):
    hold, reading = threading.Event(), threading.Event()
    m.before["pull"] = lambda: (reading.set(), hold.wait(WAIT_S))
    m.app.f.ok(m.app.f.decide(m.gate_id))
    assert reading.wait(WAIT_S)
    m.app.f.c.portal.call(m.app.flow.github_pass)
    hold.set()
    m.app.idle()
    assert [end for end, _ in m.calls].count("pull") == 1


def test_the_person_is_told_after_two_hours_and_once(m):
    m.decide()
    m.look(after=2 * HOUR - 60)
    assert m.page() == []
    m.look(after=60)
    [text] = m.page()
    assert "2 hours" in text and "test" in text
    m.look(after=60)
    told = m.app.f.sql("SELECT json_extract(detail, '$.told') AS told FROM audit_event WHERE action = ?",
                       github_wait.ACTION)
    assert sum(r["told"] for r in told) == 1 and m.page() == [text]


def test_a_failed_check_is_told_at_once_and_is_not_asked_again(m):
    m.runs = [said(conclusion="failure")]
    m.decide()
    [text] = m.page()
    assert "failed" in text and "test" in text
    asked = len(m.calls)
    m.look(after=HOUR)
    assert [end for end, _ in m.calls[asked:]] == ["pull"]  # only to see if a person merged it
    assert m.page() == [text]


def test_a_refused_merge_is_read_again_before_the_person_is_told(m):
    m.runs, m.merge_answer = [said()], "gh: Head branch was modified (HTTP 405)"
    m.decide()
    m.look(after=120)
    assert len(m.merge_calls()) == 1 and m.page() == []
    m.look(after=60)
    assert len(m.merge_calls()) == 2
    [text] = m.page()
    assert "refused" in text
    m.look(after=60)
    assert len(m.merge_calls()) == 2


def test_a_refusal_because_a_person_merged_it_takes_the_merge_over(m):
    m.runs, m.merge_answer, m.merges_anyway = [said()], "gh: not mergeable (HTTP 405)", True
    m.decide()
    m.look(after=120)
    m.look(after=60)
    assert m.status() == "done" and m.page() == [] and len(m.merge_calls()) == 1


def test_a_stopped_task_is_left_alone(m):
    m.decide()
    with m.app.flow.conn() as c:
        stops.stop(c, "demo", stops.PROJECT)
        c.commit()
    calls = len(m.calls)
    m.look(after=3 * HOUR)
    assert len(m.calls) == calls and m.page() == []


def test_switched_off_the_timer_does_nothing(m):
    m.decide()
    m.app.flow.merge_on_github = False
    calls = len(m.calls)
    m.look(after=3 * HOUR)
    assert len(m.calls) == calls


def test_a_local_rule_that_refuses_is_on_the_gate_card_and_stops_the_timer(m):
    m.decide()
    with m.app.flow.conn() as c:
        c.execute("UPDATE review SET verdict = 'changes' WHERE task_id = ?", (m.tid,))
        c.commit()
    m.look(after=60)
    [text] = m.page()
    assert "review" in text and text.endswith(".") and not text.endswith("..")
    assert m.app.f.sql("SELECT 1 FROM audit_event WHERE action = ? AND object_id = ?", approvals.STEP_FAILED, m.gate_id)
    calls = len(m.calls)
    m.look(after=60)
    assert [end for end, _ in m.calls[calls:]] == ["pull"]


def test_the_timer_of_the_server_looks_by_itself(m):
    flow = m.app.flow
    m.app.f.c.portal.call(flow.stop_github_timer)
    m.decide()
    m.calls.clear()
    m.app.f.c.portal.call(flow.start_github_timer)
    m.app.f.until(lambda: m.calls, "the timer read GitHub")
    m.app.idle()
    m.app.f.c.portal.call(flow.stop_github_timer)


def test_a_step_that_breaks_is_tried_again_at_the_next_look(m, caplog):
    memory, m.app.flow.github_memory, m.runs = m.app.flow.github_memory, None, [said()]
    m.decide()
    assert "on GitHub did not run" in caplog.text
    m.app.flow.github_memory = memory
    m.look()
    m.look(after=120)
    assert m.status() == "done"


@pytest.mark.parametrize("merged", [True, False], ids=["merged", "waiting"])
def test_builders_that_wait_for_tests_go_on_only_when_the_tests_are_merged(m, monkeypatch, merged):
    told, publish = [], m.app.flow.bus.publish
    monkeypatch.setattr(m.app.flow.bus, "publish", lambda e: (told.append(e["kind"]), publish(e)))
    with m.app.flow.conn() as c:
        c.execute("UPDATE task SET role_id = 'test-agent', item_id = 'R-1' WHERE id = ?", (m.tid,))
        c.commit()
    if merged:
        m.runs = [said()]
    m.decide()
    m.look(after=120)
    assert ("acceptance" in told) is merged


PASSING = ("REPO_DIRTY", "WRONG_BRANCH", "GIT_FAILED", "MERGE_SCAN_FAILED", "MERGE_CHECK_ERROR")


@pytest.mark.parametrize(("code", "outcome"), [*((c, "wait") for c in PASSING), ("REVIEW_CHANGES", "stop"),
                                               ("GIT_COMMONDIR", "stop")])
def test_which_local_refusals_are_tried_again(code, outcome):
    assert github_wait.refusal(code) == outcome


@pytest.mark.parametrize(("why", "names", "outcome"), [("merge_check", ("error",), "wait"),
                                                       ("merge_check", ("tests_fail",), "stop"),
                                                       ("failed", ("error",), "stop")])
def test_a_merge_check_that_could_not_run_is_tried_again(why, names, outcome):
    assert github_wait.settled(github_merge.Step("stop", why, names)).outcome == outcome


def test_a_passing_refusal_is_told_at_once_and_merged_once_it_is_over(m):
    m.decide()
    tracked = m.app.f.repo / "README.md"
    was = tracked.read_text()
    tracked.write_text("changed by hand\n")
    m.runs = [said()]
    m.look()
    [text] = m.page()
    assert "uncommitted changes" in text and "tries again" in text and "2 hours" not in text
    assert not m.app.f.sql("SELECT 1 FROM audit_event WHERE action = ?", approvals.STEP_FAILED)
    tracked.write_text(was)
    m.look()
    assert m.page() == []  # no longer waiting on the person, and not yet two hours
    m.look(after=120)
    assert m.status() == "done"


def test_a_task_whose_gate_was_replaced_meanwhile_is_not_stepped(m, caplog):
    with m.app.flow.conn() as c:
        for table, key, new in (("task", "id", "T-99"), ("approval", "id", "AP-99")):
            old = m.tid if table == "task" else m.gate_id
            c.execute(f"CREATE TEMP TABLE copy AS SELECT * FROM {table} WHERE {key} = ?", (old,))
            c.execute(f"UPDATE copy SET {key} = ?, uid = 'u99'", (new,))
            if table == "approval":
                c.execute("UPDATE copy SET task_id = 'T-99', status = 'approved', decided_at = created_at")
            c.execute(f"INSERT INTO {table} SELECT * FROM copy")
            c.execute("DROP TABLE copy")
        c.commit()

    def withdraw():
        with m.app.flow.conn() as c:
            c.execute("UPDATE approval SET status = 'withdrawn' WHERE id = 'AP-99'")
            c.commit()

    m.before["pull"] = withdraw
    m.decide()
    assert not m.app.f.sql("SELECT 1 FROM audit_event WHERE action = ? AND object_id = 'T-99'", github_wait.ACTION)
    assert "on GitHub did not run" not in caplog.text  # left out, not broken on


UI = {"origin": "http://127.0.0.1"}  # as moshpit's own page sends it


def try_again(m, headers=UI):
    out = m.app.f.c.post(f"/v1/projects/demo/tasks/{m.tid}/merge/try-again", headers=headers)
    m.app.idle()
    return out


def cards(m):
    items = m.app.f.ok(m.app.f.c.get("/v1/projects/demo/approvals"))["items"]
    return [(a["merge_wait"], a["merge_retry"]) for a in items if a["id"] == m.gate_id and a.get("merge_wait")]


def test_try_again_reads_a_stopped_merge_again(m):
    m.runs = [said(conclusion="failure")]
    m.decide()
    [(wait, retry)] = cards(m)
    assert wait["try_again"] and "failed" in wait["text"] and retry
    assert m.app.f.ok(m.app.f.c.get("/v1/projects/demo/next"))["merge_waits"][0]["try_again"]
    m.runs = [said()]  # a person ran the check again on GitHub
    assert try_again(m).status_code == 200
    m.look(after=120)
    assert m.status() == "done"


@pytest.mark.parametrize(("headers", "code"), [({}, "FOREIGN_ORIGIN"),
                                               ({"origin": "http://evil.example"}, "FOREIGN_ORIGIN")],
                         ids=["no page", "another page"])
def test_only_moshpits_own_page_on_this_computer_tries_again(m, headers, code):
    m.runs = [said(conclusion="failure")]
    m.decide()
    calls = len(m.calls)
    out = try_again(m, headers)
    assert out.status_code == 403 and out.json()["error"]["code"] == code and len(m.calls) == calls


def test_a_phone_does_not_try_again(m):
    from starlette.testclient import TestClient

    from tests.test_phone_gate import LAN, sign_in

    m.runs = [said(conclusion="failure")]
    m.decide()
    phone = sign_in(m.app.f.c.app)
    client = TestClient(m.app.f.c.app, base_url=LAN)
    out = client.post(f"/v1/projects/demo/tasks/{m.tid}/merge/try-again",
                      headers={**phone["write"], "host": "192.168.1.20:8765", "origin": "http://192.168.1.20:8765"})
    assert out.status_code == 403 and out.json()["error"]["code"] == "COMPUTER_ONLY"


def test_there_is_nothing_to_try_again_while_the_merge_only_waits(m):
    m.decide()
    out = try_again(m)
    assert out.status_code == 409 and out.json()["error"]["code"] == "NOTHING_TO_TRY"


def test_a_stopped_project_does_not_try_again(m):
    m.runs = [said(conclusion="failure")]
    m.decide()
    with m.app.flow.conn() as c:
        stops.stop(c, "demo", stops.PROJECT)
        c.commit()
    out = try_again(m)
    assert out.status_code == 409 and out.json()["error"]["code"] == stops.STOPPED


def test_review_posting_that_is_off_is_named_as_a_missing_setup_step(m):
    configure(m.app.data, "demo", m.app.key, review_posting=False)
    m.reviews.clear()
    m.decide()
    entries = m.app.f.ok(m.app.f.c.get("/v1/projects/demo/next"))["merge_waits"]
    assert [e["title"] for e in entries] == ["Review posting is off"] and "review_posting" in entries[0]["text"]


def test_a_file_in_the_way_stops_and_try_again_merges_once_it_is_gone(m):
    m.decide()
    in_the_way = m.app.f.repo / "add.py"
    in_the_way.write_text("mine\n")
    m.runs = [said()]
    m.look(after=120)
    m.look(after=120)
    [(wait, retry)] = cards(m)
    assert wait["try_again"] and retry and not m.merge_calls()
    in_the_way.unlink()
    assert try_again(m).status_code == 200
    m.look(after=120)
    assert m.status() == "done"


def test_with_the_merge_on_github_switched_off_there_is_nothing_to_try_again(m):
    m.runs = [said(conclusion="failure")]
    m.decide()
    m.app.flow.merge_on_github = False
    assert try_again(m).json()["error"]["code"] == "NOTHING_TO_TRY"


def test_a_review_posting_setting_nobody_can_read_counts_as_off(m):
    m.decide()
    path = m.app.data / "integrations.yaml"
    path.write_text(path.read_text() + "  review_posting: nonsense\n")
    entries = m.app.f.ok(m.app.f.c.get("/v1/projects/demo/next"))["merge_waits"]
    assert [e["title"] for e in entries] == ["Review posting is off"]


def test_the_setup_step_is_named_only_while_a_task_waits(m):
    configure(m.app.data, "demo", m.app.key, review_posting=False)
    assert m.app.f.ok(m.app.f.c.get("/v1/projects/demo/next"))["merge_waits"] == []


def test_a_merge_a_person_made_after_a_stop_is_taken_over_by_try_again(m):
    m.runs = [said(conclusion="failure")]
    m.decide()
    assert m.page()
    m.merge()  # a person merged the pull request on GitHub all the same
    assert try_again(m).status_code == 200
    assert m.status() == "done" and m.page() == [] and not m.merge_calls()


def test_retry_merge_clears_the_stop_for_every_code_it_is_offered_for(m):
    m.decide()
    for n, code in enumerate(approvals.MERGE_RETRY_CODES):
        if github_wait.refusal(code) == "wait":
            continue  # never a stop: the timer tries again by itself
        with m.app.flow.conn() as c:
            [task] = github_wait.due(c, "demo")
            github_wait.record(c, task, "stop", "rule", (f"{code} {n}.",), datetime.now(UTC))
            c.commit()
        [(wait, retry)] = cards(m)
        assert retry and wait["try_again"], code
        out = m.app.f.c.post(f"/v1/projects/demo/tasks/{m.tid}/merge", headers=UI)
        m.app.idle()
        assert out.status_code == 200, (code, out.text)
        with m.app.flow.conn() as c:
            assert github_wait.last(c, "demo", m.tid, m.gate_id)["outcome"] == "wait", code


@pytest.mark.parametrize("headers", [{}, {"origin": "http://evil.example"}], ids=["no page", "another page"])
def test_retry_merge_clears_a_stop_only_from_moshpits_own_page(m, headers):
    m.runs = [said(conclusion="failure")]
    m.decide()
    out = m.app.f.c.post(f"/v1/projects/demo/tasks/{m.tid}/merge", headers=headers)
    assert out.status_code == 403 and m.page()


def test_a_merge_a_person_made_after_a_stop_is_noticed_by_the_timer(m):
    m.runs = [said(conclusion="failure")]
    m.decide()
    assert m.page()
    m.merge()  # a person merged the pull request on GitHub all the same
    m.look(after=60)
    assert m.status() == "done" and m.page() == [] and not m.merge_calls()


def test_a_merge_on_github_that_cannot_be_taken_over_is_looked_at_once(m):
    m.runs = [said(conclusion="failure")]
    m.decide()
    m.merge()
    m.pull["base"] = {"ref": "release"}
    m.look(after=60)
    [text] = m.page()
    assert "main branch" in text
    calls = len(m.calls)
    m.look(after=60)
    assert m.calls[calls:] == [] and m.page() == [text]  # noticed once: not asked again
    rows = m.app.f.sql("SELECT 1 FROM audit_event WHERE action = ?", github_wait.ACTION)
    m.look(after=60)
    assert len(m.app.f.sql("SELECT 1 FROM audit_event WHERE action = ?", github_wait.ACTION)) == len(rows)


def test_a_look_at_a_stopped_merge_that_github_does_not_answer_is_quiet(m, caplog):
    m.runs = [said(conclusion="failure")]
    m.decide()
    [text] = m.page()
    m.fail["pull"] = "gh: no (HTTP 502)"
    m.look(after=60)
    assert "on GitHub did not run" not in caplog.text and m.page() == [text]


def test_a_restart_keeps_the_approval_of_a_waiting_merge(m):
    m.decide()
    m.app.f.c.portal.call(m.app.flow._after_boot)
    m.app.idle()
    assert [r["status"] for r in m.app.f.sql("SELECT status FROM approval WHERE gate = 'merge'")] == ["approved"]


def test_a_restart_asks_again_for_a_commit_made_after_the_approval(m):
    m.decide()
    with m.app.flow.conn() as c:
        work = c.execute("SELECT worktree_path FROM task WHERE id = ?", (m.tid,)).fetchone()[0]
    (Path(work) / "later.txt").write_text("later\n")
    run_git(work, "add", "later.txt")
    run_git(work, "-c", "user.name=a", "-c", "user.email=a@localhost", "commit", "-qm", "later")
    m.app.f.c.portal.call(m.app.flow._after_boot)
    m.app.idle()
    assert len(m.app.f.sql("SELECT 1 FROM approval WHERE gate = 'merge'")) == 2


def test_two_projects_with_the_same_task_id_each_have_their_own_quiet_time(m):
    now = [0.0]
    m.app.flow.github_clock = lambda: now[0]
    for project, snapshot in (("a", ("one",)), ("b", ("two",))):
        assert m.app.flow.github_memory(project).unchanged_for("T-1", snapshot) == 0
    now[0] = 120
    for project, snapshot in (("a", ("one",)), ("b", ("two",))):
        assert m.app.flow.github_memory(project).unchanged_for("T-1", snapshot) == 120


# what the task and a newer gate say -> is the task waited for
DUE = {
    "built to merge there, no pull request yet": ("UPDATE task SET pr_number = NULL, merges_on_github = 1", True),
    "has a pull request only": ("UPDATE task SET merges_on_github = 0", True),
    "neither": ("UPDATE task SET pr_number = NULL, merges_on_github = 0", False),
    "a newer gate is open": ("INSERT INTO approval (project_id, id, uid, gate, title, task_id, payload, configured_mode,"
                             " mode, status, created_at) SELECT project_id, 'AP-98', 'u98', gate, title, task_id, payload,"
                             " configured_mode, mode, 'open', created_at FROM approval WHERE gate = 'merge'", False),
}


def test_which_tasks_are_waited_for(m):
    m.decide()
    with m.app.flow.conn() as c:
        assert [t["id"] for t in github_wait.due(c)] == [m.tid]
        assert github_wait.due(c, "another") == []
        for name, (change, waited) in DUE.items():
            c.execute(change)
            assert bool(github_wait.due(c, "demo")) is waited, name
            c.rollback()


def test_a_person_who_was_told_still_sees_it_while_the_checks_settle(m):
    m.decide()
    m.look(after=2 * HOUR)
    assert m.page()
    m.runs = [said()]
    m.look(after=60)
    [text] = m.page()
    assert "unchanged for two minutes" in text


@pytest.mark.parametrize(("outcome", "why", "merged"), [
    *(("wait", why, False) for why in ("off", "no_pull_request", "main", "review", "unreadable", "running", "empty",
                                       "settling", "draft", "changed", "github", "no_answer", "refused_once")),
    *(("stop", why, False) for why in ("failed", "merge_check", "refused", "head_moved", "base", "closed",
                                       "not_in_review", "rule")),
    ("wait", "take_back", True), ("stop", "newer_work", True), ("stop", "merged_base", True), ("stop", "merged_head", True),
    ("stop", "merged_rule", True), ("wait", "merged_rule", True)])
def test_no_text_says_not_merged_of_what_github_has_merged(outcome, why, merged):
    text = github_wait.text({"outcome": outcome, "why": why, "names": []})
    assert ("Not merged" in text) is not merged and ("merged on GitHub" in text) if merged else "Not merged" in text


INTO_ANOTHER = "It is merged on GitHub, but into another branch than the project's main branch."
ANOTHER_COMMIT = "It is merged on GitHub, but at another commit than the approved one."


@pytest.mark.parametrize(("change", "text"), [
    ({"base": {"ref": "other"}}, INTO_ANOTHER), ({"head": {"sha": "0" * 40}}, ANOTHER_COMMIT)], ids=["base", "head"])
def test_a_person_merged_something_else_than_was_approved(m, change, text):
    m.decide()
    m.merge()
    m.pull |= change
    m.look(after=60)
    assert m.page() == [text]


def test_the_merge_call_happened_and_the_pull_request_is_at_another_commit(m):
    m.decide()
    m.runs, m.merge_answer = [said()], "gh: Bad gateway (HTTP 502)"
    m.look()
    m.look(after=120)
    assert m.merge_calls()
    m.merge()
    m.pull["head"] = {"sha": "0" * 40}
    m.look(after=60)
    assert m.page() == [ANOTHER_COMMIT]


@pytest.mark.parametrize(("code", "text"), [
    ("REPO_DIRTY", "It is merged on GitHub. FAKE reason. moshpit tries again every minute."),
    ("REVIEW_CHANGES", "It is merged on GitHub, but a rule of moshpit refuses to finish the task: FAKE reason.")])
def test_a_rule_refuses_to_take_over_what_a_person_merged(m, monkeypatch, code, text):
    def refuse(*a, **kw):
        raise GateError(409, code, "FAKE reason.")

    m.decide()
    m.merge()
    monkeypatch.setattr(merge, "require_review", refuse)
    m.look(after=60)
    assert m.page() == [text]
    card = m.app.f.sql("SELECT json_extract(detail, '$.message') AS m FROM audit_event WHERE action = ?",
                       approvals.STEP_FAILED)
    assert not any("not merged" in r["m"] for r in card)
    assert bool(card) is (code == "REVIEW_CHANGES")


def test_git_failing_right_after_the_merge_call_does_not_say_not_merged(m, monkeypatch):
    def fail(*a, **kw):
        raise GateError(409, "GIT_FAILED", "FAKE reason.")

    m.decide()
    m.runs = [said()]
    m.look()
    monkeypatch.setattr(github_merge, "git", fail)
    m.look(after=120)
    assert m.merge_calls() and m.page() == ["It is merged on GitHub. FAKE reason. moshpit tries again every minute."]


def _copy_to(c, table, where, project):
    for row in c.execute(f"SELECT * FROM {table} WHERE {where}").fetchall():
        new = {**dict(row), ("id" if table == "project" else "project_id"): project}
        if "uid" in new:
            new["uid"] = f"{new['uid']}-{project}"
        c.execute(f"INSERT INTO {table} ({', '.join(new)}) VALUES ({', '.join('?' * len(new))})", list(new.values()))


def test_the_pass_gives_two_projects_with_the_same_task_id_their_own_quiet_time(m, monkeypatch):
    m.decide()
    with m.app.flow.conn() as c:
        _copy_to(c, "project", "id = 'demo'", "other")
        _copy_to(c, "task", f"project_id = 'demo' AND id = '{m.tid}'", "other")
        _copy_to(c, "approval", f"project_id = 'demo' AND id = '{m.gate_id}'", "other")
        c.commit()
    seen: dict[str, float] = {}

    def step(conn, project, tid, *, memory, **kw):
        seen[project["id"]] = memory.unchanged_for(tid, (project["id"],))
        return github_merge.Step("wait", "running")

    monkeypatch.setattr(github_merge, "step", step)
    m.look()
    m.look(after=120)
    assert seen == {"demo": 120, "other": 120}


def _stopped_then_merged_by_a_person(m):
    m.runs = [said(conclusion="failure")]
    m.decide()
    m.merge()


def _change(m, sql):
    with m.app.flow.conn() as c:
        c.execute(sql)
        c.commit()


def test_a_stopped_merge_is_not_looked_at_while_the_forge_section_is_not_approved(m):
    _stopped_then_merged_by_a_person(m)
    unapproved = {k: v for k, v in FORGE.items() if k != "approved"}
    configure(m.app.data, "demo", m.app.key, forge=unapproved)
    calls = len(m.calls)
    m.look(after=60)
    assert m.calls[calls:] == [] and m.status() == "review"


def test_a_stopped_merge_of_a_task_without_a_pull_request_is_not_looked_up(m, caplog):
    _stopped_then_merged_by_a_person(m)
    _change(m, "UPDATE task SET pr_number = NULL")
    calls = len(m.calls)
    m.look(after=60)
    assert m.calls[calls:] == [] and "on GitHub did not run" not in caplog.text


def test_a_server_that_is_ending_does_not_look_at_a_stopped_merge(m):
    _stopped_then_merged_by_a_person(m)
    ending = threading.Event()
    ending.set()
    calls = len(m.calls)
    with m.app.flow.conn() as c:
        project = m.app.flow.project(c, "demo")
        assert not github_merge.merged_there(c, project, m.tid, runner=m, stopping=ending)
    assert m.calls[calls:] == []


def test_retry_merge_switched_off_is_the_plain_merge_for_any_caller(m):
    m.runs = [said(conclusion="failure")]
    m.decide()
    m.app.flow.merge_on_github = False
    out = m.app.f.c.post(f"/v1/projects/demo/tasks/{m.tid}/merge")
    assert out.status_code == 200 and m.status() == "done"  # no stopped merge on GitHub to guard


def test_a_phone_does_not_clear_a_stop_with_retry_merge(m):  # noqa: F811
    from starlette.testclient import TestClient

    from tests.test_phone_gate import LAN, sign_in

    m.runs = [said(conclusion="failure")]
    m.decide()
    [text] = m.page()
    phone = sign_in(m.app.f.c.app)
    client = TestClient(m.app.f.c.app, base_url=LAN)
    out = client.post(f"/v1/projects/demo/tasks/{m.tid}/merge",
                      headers={**phone["write"], "host": "192.168.1.20:8765", "origin": "http://192.168.1.20:8765"})
    assert out.status_code == 403 and out.json()["error"]["code"] == "COMPUTER_ONLY" and m.page() == [text]


def test_a_stopped_project_does_not_look_at_a_stopped_merge(m):  # noqa: F811
    _stopped_then_merged_by_a_person(m)
    calls = len(m.calls)
    with m.app.flow.conn() as c:
        stops.stop(c, "demo", stops.PROJECT)
        c.commit()
        assert not github_merge.merged_there(c, m.app.flow.project(c, "demo"), m.tid, runner=m)
    assert m.calls[calls:] == []


def _listed(f, gate_id, query=""):
    items = f.ok(f.c.get("/v1/projects/demo/approvals" + query))["items"]
    return next((a for a in items if a["id"] == gate_id), None)


def _count(app):  # noqa: F811
    [project] = [p for p in app.f.ok(app.f.c.get("/v1/overview"))["projects"] if p["id"] == "demo"]
    return project["waiting_approvals"]


def _mcp_retry(f, gate_id):
    from tests.test_control_mcp import Mcp

    items = Mcp(f).ok("list_approvals", project_id="demo")["items"]
    return next(a["merge_retry"] for a in items if a["id"] == gate_id)


@pytest.mark.parametrize("posting", [True, False], ids=["posting on", "posting off"])
def test_switched_off_a_failed_local_merge_reads_as_it_always_did(app, posting):  # noqa: F811
    tid, gate_id = approved_at_the_gate(app, on=False)
    if not posting:
        configure(app.data, "demo", app.key, review_posting=False)
    app.f.repo.joinpath("README.md").write_text("dirty\n")
    app.f.ok(app.f.decide(gate_id))
    app.idle()
    card = _listed(app.f, gate_id)
    assert card["merge_retry"] and "merge_wait" not in card and "not merged" in card["decision_warning"]
    assert _listed(app.f, gate_id, "?waiting=true") and _count(app) == 1 and _mcp_retry(app.f, gate_id)
    for nxt in (app.f.ok(app.f.c.get("/v1/projects/demo/next")), _mcp_next(app.f)):
        assert nxt["merge_waits"] == []


def _mcp_one(f, gate_id):
    from tests.test_control_mcp import Mcp

    return Mcp(f).ok("get_approval", project_id="demo", approval_id=gate_id)


def _mcp_next(f):
    from tests.test_control_mcp import Mcp

    return Mcp(f).ok("status", project_id="demo")["next"]


def _forge_off(m):
    configure(m.app.data, "demo", m.app.key, forge={k: v for k, v in FORGE.items() if k != "approved"})


@pytest.mark.parametrize("leave", [lambda m: _change(m, SUPERVISED), _forge_off], ids=["supervised", "forge not approved"])
def test_a_project_that_no_longer_merges_on_github_offers_no_try_again(m, leave):
    m.runs = [said(conclusion="failure")]
    m.decide()
    leave(m)
    [(wait, retry)] = cards(m)
    assert not wait["try_again"] and not retry and "does not merge on GitHub" in wait["text"]
    [entry] = m.app.f.ok(m.app.f.c.get("/v1/projects/demo/next"))["merge_waits"]
    assert entry["id"] == m.tid and not entry["try_again"] and entry["text"] == wait["text"]
    assert _mcp_next(m.app.f)["merge_waits"] == [entry]
    assert _listed(m.app.f, m.gate_id, "?waiting=true") is None and _count(m.app) == 0
    assert try_again(m).status_code == 409


@pytest.mark.parametrize("why, start", [("failed", "Not merged on GitHub. "), ("merged_head", "It is merged on GitHub, but")])
def test_what_is_said_of_a_stop_once_the_project_no_longer_merges_on_github(why, start):
    said_ = {"outcome": "stop", "why": why, "names": [], "told": False}
    shown = github_wait.shown(said_, False)
    assert shown["text"].startswith(start) and "does not merge on GitHub" in shown["text"] and not shown["try_again"]


def test_a_stop_is_listed_as_waiting_for_the_person_and_counted(m):
    m.runs = [said(conclusion="failure")]
    m.decide()
    assert _listed(m.app.f, m.gate_id, "?waiting=true")["merge_retry"] and _count(m.app) == 1
    assert _mcp_retry(m.app.f, m.gate_id) and _mcp_one(m.app.f, m.gate_id)["merge_retry"]


def test_after_try_again_nothing_waits_for_the_person(m):
    m.decide()
    (m.app.f.repo / "add.py").write_text("mine\n")
    m.runs = [said()]
    m.look(after=120)
    m.look(after=120)
    assert _count(m.app) == 1 and "not merged" in _listed(m.app.f, m.gate_id)["decision_warning"]
    (m.app.f.repo / "add.py").unlink()
    m.runs = [said("queued", None)]
    assert try_again(m).status_code == 200
    card = _listed(m.app.f, m.gate_id)
    assert card["decision_warning"] is None and not card["merge_retry"]
    assert _listed(m.app.f, m.gate_id, "?waiting=true") is None and _count(m.app) == 0


def test_a_gate_approved_after_the_project_left_github_keeps_why_it_was_not_merged(m):
    _change(m, SUPERVISED)
    m.decide()
    card = _listed(m.app.f, m.gate_id)
    assert "not merged" in card["decision_warning"] and not card["merge_retry"]


def test_review_posting_is_not_named_once_the_project_left_github(m):
    configure(m.app.data, "demo", m.app.key, review_posting=False)
    _change(m, SUPERVISED)
    m.decide()
    assert m.app.f.ok(m.app.f.c.get("/v1/projects/demo/next"))["merge_waits"] == []
