"""A milestone round when things fail or overlap: a start that fails, an answer to something that has changed, a session
handed on, and two writers of the database."""

import asyncio
import re
import threading

from moshpit import db
from moshpit.flow import discovery, rounds as round_store
from moshpit.gates.errors import GateError
from moshpit.workers.base import AuthStatus
from tests.test_flow import build_flow  # noqa: F401
from tests.test_plan_kept_now import set_slots
from tests.test_rounds import (ARCH_CHANGE, CHANGE, refused, round_, rounds, start, started, to_architect,  # noqa: F401
                               write)
from tests.waiting import WAIT_S, until

QUESTION = {"question": "Which columns?", "why": "x", "suggested_answer": "All", "kind": "legal"}


def login_expires(f, monkeypatch):
    """The adapter is the boundary: the run is written as failed and nothing is raised."""
    mgr = f.service.get_mgr()

    async def check(seat):
        return AuthStatus(False, detail="login expired")

    mgr.auth_check = True
    monkeypatch.setattr(mgr.adapter, "check", check)


def test_an_analyst_that_cannot_sign_in_leaves_no_round(round_, monkeypatch):
    f = round_
    login_expires(f, monkeypatch)
    refused(lambda: start(f), "START_FAILED")
    assert rounds(f) == []
    f.ok(f.c.delete(f"{f.p}/roadmap/future/{f.mid}"))


def test_an_architect_that_cannot_sign_in_is_started_by_the_next_write(round_, monkeypatch):
    f = round_
    start(f)
    started(f)
    login_expires(f, monkeypatch)
    assert "could not start" in write(f, "analyst", **CHANGE)
    assert rounds(f)[0]["architect_run"] is None
    f.service.get_mgr().auth_check = False  # signed in again
    write(f, "analyst", **CHANGE)
    started(f, "architect")


def turn_held(f):
    """The architect's first turn stays open until `go` is set, then writes."""
    go, said = threading.Event(), []

    async def architect(client, text, tools):
        f.crew.told["architect"].append(text)
        f.crew.tools["architect"] = tools
        if len(f.crew.told["architect"]) > 1:
            return
        while not go.is_set():
            await asyncio.sleep(0.01)
        try:
            said.append(await tools.change_write(**ARCH_CHANGE))
        except GateError as e:
            said.append(f"{e.code} {e.message}")

    f.script.on["architect"] = architect
    return go, said


def test_a_new_proposal_during_the_architects_turn_refuses_its_write(round_):
    f = round_
    go, said = turn_held(f)
    to_architect(f)
    write(f, "analyst", **{**CHANGE, "delivers": "A PDF instead."})
    go.set()
    until(lambda: said, "the architect wrote")
    assert said[0].startswith("PROPOSAL_CHANGED") and "A PDF instead." in said[0]
    assert rounds(f)[0]["status"] == "questions"
    until(lambda: len(f.crew.told["architect"]) > 1, "the queued message arrived")
    write(f, "architect", **ARCH_CHANGE)
    assert rounds(f)[0]["status"] == "sign"


def test_a_question_asked_after_the_proposal_holds_the_architects_write(round_):
    f = round_
    go, said = turn_held(f)
    to_architect(f)
    f.c.portal.call(f.crew.tools["analyst"].ask_batch, [QUESTION])
    go.set()
    until(lambda: said, "the architect wrote")
    assert said[0].startswith("QUESTIONS_OPEN") and rounds(f)[0]["status"] == "questions"


def test_the_architect_gets_the_answer_to_its_own_question(round_):
    f = round_
    to_architect(f)
    f.c.portal.call(f.crew.tools["architect"].ask_batch, [QUESTION])
    refused(lambda: write(f, "architect", **ARCH_CHANGE), "QUESTIONS_OPEN")
    [q] = f.approvals("stuck")
    f.ok(f.decide(q["id"], "answer", answer="Only the names."))
    until(lambda: any("Only the names." in t for t in f.crew.told["architect"]), "architect told")
    write(f, "architect", **ARCH_CHANGE)


def test_a_handed_off_architect_gets_the_new_proposal_and_may_write(round_):
    f = round_
    to_architect(f)
    mgr = f.service.get_mgr()
    old = rounds(f)[0]["architect_run"]

    async def architect(client, text, tools):
        f.crew.told["architect"].append(text)
        f.crew.tools["architect"] = tools
        if tools.lv.run_id == old:
            await tools.handoff("goal: x. done: nothing. next: write the change.")

    f.script.on["architect"] = architect
    f.c.portal.call(mgr.request_handoff, "demo", old)
    until(lambda: f.crew.tools["architect"].lv.run_id != old, "handed off")
    said = write(f, "analyst", **{**CHANGE, "delivers": "A PDF instead."})
    assert said == "ok. The architect has your new proposal."
    until(lambda: any("A PDF instead." in t for t in f.crew.told["architect"]), "the successor told")
    assert rounds(f)[0]["architect_run"] == old
    write(f, "architect", **ARCH_CHANGE)
    assert rounds(f)[0]["status"] == "sign"


def test_a_section_taken_out_of_the_file_is_refused_once(round_):
    f = round_
    start(f)
    started(f)
    brief = discovery.ddir(f.repo) / "brief.md"  # a person edits the file by hand
    title = discovery.DOCS["brief"]["scope"][0]
    brief.write_text(re.sub(rf"## {re.escape(title)}\n.*?(?=\n## |\Z)", "", brief.read_text(), flags=re.S))
    assert "scope" not in discovery.read_sections(f.repo, "brief")
    refused(lambda: write(f, "analyst", **CHANGE), "TEXT_CHANGED")
    write(f, "analyst", **CHANGE)


def stop_run(f, run_id):
    mgr = f.service.get_mgr()
    f.c.portal.call(mgr.stop, "demo", run_id)
    until(lambda: ("demo", run_id) not in mgr.live, "stopped")


def test_the_analyst_may_write_while_the_architect_has_a_question(round_):
    f = round_
    to_architect(f)
    f.c.portal.call(f.crew.tools["architect"].ask_batch, [QUESTION])
    write(f, "analyst", **{**CHANGE, "delivers": "A PDF instead."})
    assert rounds(f)[0]["delivers"] == "A PDF instead."
    [q] = f.approvals("stuck")
    f.ok(f.decide(q["id"], "answer", answer="Only the names."))
    until(lambda: any("Only the names." in t for t in f.crew.told["architect"]), "architect told")
    until(lambda: any("A PDF instead." in t for t in f.crew.told["architect"]), "the new proposal arrived")
    write(f, "architect", **ARCH_CHANGE)
    assert (rounds(f)[0]["status"], rounds(f)[0]["delivers"]) == ("sign", "A PDF instead.")


def test_a_failed_architect_start_leaves_the_earlier_run_and_what_it_was_shown(round_, monkeypatch):
    f = round_
    to_architect(f)
    mgr = f.service.get_mgr()
    old = rounds(f)[0]["architect_run"]
    stop_run(f, old)
    login_expires(f, monkeypatch)
    assert "could not start" in write(f, "analyst", **{**CHANGE, "delivers": "A PDF instead."})
    assert rounds(f)[0]["architect_run"] == old
    mgr.auth_check = False
    f.crew.tools.pop("architect")
    f.c.portal.call(lambda: mgr.resume_run("demo", old, manual=True))
    until(lambda: "architect" in f.crew.tools, "resumed")
    refused(lambda: write(f, "architect", **ARCH_CHANGE), "PROPOSAL_CHANGED")


def test_a_queued_architect_is_not_started_again_and_is_shown_the_new_proposal_by_its_write(round_):
    f = round_
    start(f)
    started(f)
    set_slots(f, 1)  # the analyst holds the only one
    write(f, "analyst", **CHANGE)
    assert write(f, "analyst", **{**CHANGE, "delivers": "A PDF instead."}) == "ok. The architect has your new proposal."
    set_slots(f, 5)
    started(f, "architect")
    refused(lambda: write(f, "architect", **ARCH_CHANGE), "PROPOSAL_CHANGED")


def test_an_architect_that_is_stopping_is_not_sent_the_new_proposal(round_):
    f = round_
    release = threading.Event()
    clients = []

    async def architect(client, text, tools):
        f.crew.told["architect"].append(text)
        f.crew.tools["architect"] = tools

        async def disconnect():  # a session that takes its time to end
            while not release.is_set():
                await asyncio.sleep(0.01)
        client.disconnect = disconnect
        clients.append(client)

    f.script.on["architect"] = architect
    to_architect(f)
    mgr = f.service.get_mgr()
    run = rounds(f)[0]["architect_run"]
    stopping = f.c.portal.start_task_soon(mgr.stop, "demo", run)
    try:
        until(lambda: mgr.going("demo", run), "stopping")
        assert "could not start" in write(f, "analyst", **{**CHANGE, "delivers": "A PDF instead."})
    finally:
        release.set()
        stopping.result(WAIT_S)


def database(f):
    with f.service.conn() as c:
        return c.execute("PRAGMA database_list").fetchone()["file"]


def raced(f, somebody_else: str, call) -> list:
    """`call(conn)` while another writer holds the lock with `somebody_else` not committed yet. What came of it."""
    other, mine = db.connect(database(f)), db.connect(database(f))
    waiting, got = threading.Event(), []
    mine.set_trace_callback(lambda sql: sql.startswith(("BEGIN IMMEDIATE", "INSERT", "UPDATE")) and waiting.set())

    def run():
        try:
            call(mine)
        except Exception as e:
            got.append(getattr(e, "code", repr(e)))

    db.begin_write(other)
    other.execute(somebody_else)
    thread = threading.Thread(target=run)
    thread.start()
    assert waiting.wait(10)
    other.commit()
    thread.join(WAIT_S)
    other.close()
    mine.close()
    return got


def test_a_start_waits_for_the_write_lock_before_it_looks_for_an_open_round(round_):
    f = round_
    opened = ("INSERT INTO milestone_round (project_id, milestone_id, number, status, seen, created_at, updated_at)"
              " VALUES ('demo', 'M9', 1, 'questions', '{}', '', '')")
    assert raced(f, opened, lambda c: f.service.open_milestone(c, "demo", f.mid)) == ["ROUND_OPEN"]


def test_a_write_waits_for_the_write_lock_before_it_reads_the_round(round_):
    f = round_
    start(f)
    started(f)
    with f.service.conn() as c:
        project = f.service.project(c, "demo")
        run = rounds(f)[0]["analyst_run"]
    got = raced(f, "UPDATE milestone_round SET status = 'dropped'",
                lambda c: round_store.write(c, project, "analyst", run, dict(CHANGE), actor_id="A-1"))
    assert got == ["NO_ROUND"]
