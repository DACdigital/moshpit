"""PO inbox (M5): business questions from Build agents, answers as decisions. Fake SDK, scripted agents."""

import threading
from functools import partial

import pytest

from moshpit.flow import po
from moshpit.gates.errors import GateError
from tests.flow_env import GOOD_ADD, commit_in
from tests.waiting import hold_open

Q = "Should a cancelled booking free the slot at once?"
LONGQ = ("Should a cancelled booking free the slot at once, or should the slot stay reserved until the original "
         "guest's payment window closes, because a freed slot can be booked again by a waiting guest?")
PLAN2 = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "Cancel", "spec": "Context: an invented booking toy.\n\n1. A booking can be cancelled.",
     "tasks": [{"title": "Cancel a booking", "owns": ["cancel_a_booking.py"], "description": "Write cancel.py.", "role": "backend-dev"}]},
    {"id": "R-2", "title": "List", "spec": "Context: an invented booking toy.\n\n1. Bookings are listed.",
     "tasks": [{"title": "List bookings", "owns": ["list_bookings.py"], "description": "Write list.py.", "role": "frontend-dev"}]},
]}]}


@pytest.fixture
def build(build_api):
    client, f = build_api(auto_review=False)
    with client:
        yield f


def asker(blocking: bool, question: str = Q, kind: str = "legal"):
    async def fn(client, text, tools):
        if text.startswith("Task"):
            client.reply = await tools.ask_po(question, "The cancel flow of the invented toy.", ["Yes", "No"],
                                              "Yes, a free slot can be booked again.", blocking, kind,
                                              why="The answer decides whether the slot is booked again.",
                                              option_effects=["Yes: the slot is booked again.", "No: the slot stays free."])
            if not blocking:
                commit_in(client.options.cwd, {"cancel.py": GOOD_ADD})
                await tools.done("cancel done", [])
        elif text.startswith("The PO answered"):
            client.answer_text = text
            commit_in(client.options.cwd, {"cancel.py": GOOD_ADD})
            await tools.done("cancel done", [])
    return fn


async def lister(client, text, tools):
    if text.startswith("Task"):
        commit_in(client.options.cwd, {"list.py": GOOD_ADD})
        await tools.done("list done", [])


def start_build(f, backend, autonomy="supervised"):
    f.script.on.update({"backend-dev": backend, "frontend-dev": lister})
    f.c.app.state.runs.idle_nudge = True  # a blocked run must not be nudged or sent to the stuck gate
    ids = f.plan_and_approve_specs(PLAN2)
    if autonomy != "supervised":
        f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": autonomy}))
    f.ok(f.post("/build/dispatch"))
    return ids


def test_blocking_question_pauses_only_its_task_and_the_answer_becomes_a_decision(build):
    f = build
    cancel, listing = start_build(f, asker(True), autonomy="autonomous")
    q = f.until(lambda: f.get("/inbox").json()["questions"], "question raised")[0]
    assert q["gate"] == "question" and q["status"] == "open" and q["payload"]["blocking"] is True
    assert q["mode"] == "human"                                # an owner-only kind, so the PO answers
    assert q["task_id"] == cancel and q["payload"]["options"] == ["Yes", "No"]
    f.until(lambda: f.sql("SELECT status, step FROM agent WHERE id = 'A-05'")[0]["status"] == "paused", "paused")
    assert q["id"] in f.sql("SELECT step FROM agent WHERE id = 'A-05'")[0]["step"]
    f.wait_task(listing, "review")                             # the other task goes on
    assert f.task(cancel)["status"] == "building"
    assert not f.approvals("stuck")                            # no idle stuck gate for the waiting run
    assert all(a["gate"] != "question" for a in f.get("/approvals", params={"inbox": "false"}).json()["items"])
    assert f.get("/inbox").json()["blocking"] == 1

    a = f.ok(f.decide(q["id"], "answer", answer="Yes, at once"))
    assert a["status"] == "answered" and a["effects"]["decision"] == "D-1"
    f.wait_task(cancel, "review")
    backend = next(c for c in f.sdk.clients if getattr(c, "answer_text", None))
    assert "Yes, at once" in backend.answer_text and "blocks this task" in backend.reply

    d = po.list_decisions(f.repo)[0]
    assert d["id"] == "D-1" and d["question"] == Q and d["answer"] == "Yes, at once" and d["by"].startswith("human")
    assert "blocking" in d["asked_by"] and d["approval_id"] == q["id"]
    assert "Record decision D-1" in f.git("log", "--format=%s", "-3")
    assert f.get("/decisions").json()["items"][0]["id"] == "D-1"

    # asked again (other words in case and spacing): the saved answer, no new approval
    out = f.c.app.state.flow.ask_po("demo", "A-06", "x", listing, "frontend-dev", "  should a CANCELLED booking "
                                    "free the slot at once ", "", [], None, True)
    assert out["known"]["id"] == "D-1"
    assert len(f.get("/inbox").json()["questions"]) == 1
    # every new task prompt and the lead digest carry the decisions
    assert "D-1 (question, by human): " + Q in f.get("/lead/digest").json()["digest"]


def test_autonomous_lead_answers_non_blocking_and_the_po_can_override(build):
    f = build
    cancel, _ = start_build(f, asker(False, kind="how"), autonomy="autonomous")
    q = f.until(lambda: f.get("/inbox").json()["questions"], "question raised")[0]
    assert q["mode"] == "lead" and q["payload"]["blocking"] is False
    f.wait_task(cancel, "review")                              # non-blocking: the run went on
    gate = f.c.app.state.gate_client
    with pytest.raises(GateError) as e:                        # a question is answered, not approved
        f.c.portal.call(partial(gate.decide, q["id"], "approve", "fine", "A-01", project_id="demo"))
    assert e.value.code == "ANSWER_OR_REJECT"
    a = f.c.portal.call(partial(gate.answer, q["id"], "No, keep it for 10 minutes", "short cancels are often mistakes", "A-01", project_id="demo"))
    assert a["status"] == "answered" and a["decider_kind"] == "lead" and a["effects"]["decision"] == "D-1"
    d1 = po.list_decisions(f.repo)[0]
    assert d1["by"].startswith("lead (autonomous)") and d1["lead"] is True
    audit = f.get("/audit").json()["items"]
    assert any(x["action"] == "answered approval" and x["actor_id"] == "A-01" for x in audit)

    d2 = f.ok(f.post("/decisions/D-1/override", {"answer": "Yes, at once", "note": "the PO decides this"}), 201)
    assert d2["id"] == "D-2" and d2["replaces"] == "D-1"
    items = {d["id"]: d for d in f.get("/decisions").json()["items"]}
    assert items["D-1"]["replaced_by"] == "D-2" and items["D-2"]["answer"] == "Yes, at once"
    assert po.find_answer(f.repo, Q)["id"] == "D-2"
    assert "D-1" not in po.prompt_block(f.repo)
    assert f.post("/decisions/D-1/override", {"answer": "x"}).status_code == 409
    assert f.post("/decisions/D-9/override", {"answer": "x"}).status_code == 404


def test_supervised_returns_open_lead_questions_to_the_po(build):
    f = build
    start_build(f, asker(False, kind="how"), autonomy="autonomous")
    q = f.until(lambda: f.get("/inbox").json()["questions"], "question raised")[0]
    assert q["mode"] == "lead"
    out = f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": "supervised"}))
    assert q["id"] in out["returned_to_human"]
    assert f.get(f"/approvals/{q['id']}").json()["mode"] == "human"
    # rejected by the PO: the agent goes with its recommendation, and that is saved too
    a = f.ok(f.decide(q["id"], "reject", note="your call"))
    assert a["effects"]["decision"] == "D-1"
    assert po.list_decisions(f.repo)[0]["answer"].startswith("Not answered: your call")


def test_blocking_questions_never_move_to_the_lead(build):
    f = build
    start_build(f, asker(True))
    q = f.until(lambda: f.get("/inbox").json()["questions"], "question raised")[0]
    out = f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": "autonomous"}))
    assert q["id"] not in out["moved_to_lead"]
    assert f.get(f"/approvals/{q['id']}").json()["mode"] == "human"


def test_question_checks_and_decisions_file_round_trip(tmp_path):
    with pytest.raises(ValueError):
        po.check_question("", "", [])
    with pytest.raises(ValueError):
        po.check_question("x" * 501, "", [])
    with pytest.raises(ValueError):
        po.check_question("ok?", "", [str(i) for i in range(7)])
    assert po.norm("  Free the SLOT?  ") == po.norm("free the slot")
    text = po.HEAD + "\n### D-2: B?\n- Answer: two\n- Kind: question\n- Answered by: lead (autonomous), t\n" \
        "\n### D-1: A?\n- Answer: one\n- Kind: question\n- Answered by: human, t\n- Replaced by: D-2\n"
    items = po.parse(text)
    assert [(d["id"], d["answer"], d["lead"], d["replaced_by"]) for d in items] == [
        ("D-2", "two", True, None), ("D-1", "one", False, "D-2")]
    assert po.answer_text(["a", "b"]) == "a, b" and po.answer_text({"q": "yes"}) == "yes"


def test_decision_numbers_follow_hand_written_entries(tmp_path, repo):
    """A decision written into the file by hand must not get its number reused."""
    from moshpit import db
    from moshpit.sync import sync_project
    from moshpit.template import write_template
    write_template(repo, "Demo", "demo")
    path = tmp_path / "db" / "po.db"
    db.init_db(path)
    c = db.connect(path)
    sync_project(c, repo)
    project = {"id": "demo", "repo_path": str(repo)}
    first = po.add(c, project, "First?", "one", by="human")
    f = po.path(repo)
    f.write_text(f.read_text().replace(f"### {first['id']}:", f"### D-7: By hand?\n- Answer: yes\n- Kind: question\n"
                                       f"- Answered by: PO, t\n\n### {first['id']}:", 1))
    assert po.add(c, project, "Next?", "two", by="human")["id"] == "D-8"
    assert po.add(c, project, "Then?", "three", by="human")["id"] == "D-9"
    assert [d["id"] for d in po.list_decisions(repo)] == ["D-9", "D-8", "D-7", first["id"]]
    c.close()


def test_a_new_decision_is_sent_to_the_other_live_runs_of_the_project(build):
    """A live run is told about D-n while its turn runs (queued); the asking run is not told twice."""
    f = build

    release = threading.Event()

    async def slow(client, text, tools):
        if text.startswith("Task"):
            await hold_open(release)                           # the turn is running when the decision comes

    f.script.on.update({"backend-dev": asker(True), "frontend-dev": slow})
    f.c.app.state.runs.idle_nudge = True
    f.plan_and_approve_specs(PLAN2)
    try:
        f.ok(f.post("/build/dispatch"))
        q = f.until(lambda: f.get("/inbox").json()["questions"], "question raised")[0]
        f.ok(f.decide(q["id"], "answer", answer="Yes, at once"))

        def sent(run_id):
            evs = f.get(f"/runs/{run_id}").json()["events"]
            return [e for e in evs if e["payload"].get("event") == "message_queued"
                    and e["payload"]["text"].startswith("New decision D-1: " + Q[:20])]

        runs = {r["agent_id"]: r["id"] for r in f.get("/runs").json()["items"]}
        f.until(lambda: sent(runs["A-06"]), "frontend run told")
        assert ". Answer (a decision of the person): Yes, at once. Check" in sent(runs["A-06"])[0]["payload"]["text"]
        assert not sent(runs["A-05"])                              # the asker has its own answer message
    finally:
        release.set()


def test_a_decision_with_a_long_question_is_announced_cut_at_a_word(build):
    """The broadcast title is cut at a word and names the decision; a mid-word slice hides the question."""
    f = build
    release = threading.Event()

    async def slow(client, text, tools):
        if text.startswith("Task"):
            await hold_open(release)                           # the turn is running when the decision comes

    f.script.on.update({"backend-dev": asker(True, question=LONGQ), "frontend-dev": slow})
    f.c.app.state.runs.idle_nudge = True
    f.plan_and_approve_specs(PLAN2)
    try:
        f.ok(f.post("/build/dispatch"))
        q = f.until(lambda: f.get("/inbox").json()["questions"], "question raised")[0]
        f.ok(f.decide(q["id"], "answer", answer="Yes, at once. " + "and more " * 200))

        def told(run_id):
            evs = f.get(f"/runs/{run_id}").json()["events"]
            return [e for e in evs if e["payload"].get("event") == "message_queued"
                    and e["payload"]["text"].startswith("New decision D-1: ")]

        runs = {r["agent_id"]: r["id"] for r in f.get("/runs").json()["items"]}
        f.until(lambda: told(runs["A-06"]), "frontend run told")
        text = told(runs["A-06"])[0]["payload"]["text"]
        assert text.endswith(". Check whether it changes your task.")
        answer = text[text.index(". Answer (a decision of the person): "):]
        assert "(cut, read the decision D-1" in answer and len(answer) < 1200
        title = text[len("New decision D-1: "):text.index(". Answer (")]
        assert title.endswith("(cut, see D-1)")
        assert len(title) <= 120
        kept = title[:-len(" (cut, see D-1)")]
        assert LONGQ.startswith(kept) and LONGQ[len(kept)] == " "     # the cut lands on a word boundary
        assert LONGQ not in text                                      # the question is not repeated whole
    finally:
        release.set()


def test_a_repeated_open_question_is_folded_into_the_open_gate(build):
    f = build
    cancel, listing = start_build(f, asker(True), autonomy="autonomous")
    q = f.until(lambda: f.get("/inbox").json()["questions"], "question raised")[0]
    flow = f.c.app.state.flow
    again = flow.ask_po("demo", "A-06", "x", listing, "frontend-dev", f"  {Q.upper()} ", "Still waiting on it.", [],
                        None, True)
    assert again["approval"]["id"] == q["id"] and again["folded"] is True
    qs = f.get("/inbox").json()["questions"]
    assert len(qs) == 1                                                # no second gate
    assert qs[0]["payload"]["reminders"] == 1 and "Still waiting on it." in qs[0]["payload"]["reminder_notes"][0]
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'folded reminder' AND object_id = ?", q["id"])
    other = flow.ask_po("demo", "A-06", "x", listing, "frontend-dev", "Another subject?", "", [], None, False)
    assert other["approval"]["id"] != q["id"]                          # a different subject is a new gate


def test_a_folded_question_from_another_run_is_told_the_answer(build):
    f = build
    f.script.on.update({"backend-dev": asker(True), "frontend-dev": asker(True)})
    f.c.app.state.runs.idle_nudge = True
    f.plan_and_approve_specs(PLAN2)
    f.ok(f.post("/build/dispatch"))
    q = f.until(lambda: f.get("/inbox").json()["questions"], "question raised")[0]
    f.until(lambda: f.get("/inbox").json()["questions"][0]["payload"].get("reminders"), "second asker folded")
    assert len(f.get("/inbox").json()["questions"]) == 1
    assert len(f.get("/inbox").json()["questions"][0]["payload"]["folded_runs"]) == 1
    f.ok(f.decide(q["id"], "answer", answer="Yes, at once"))

    def told():
        return [c for c in f.sdk.clients if "Yes, at once" in (getattr(c, "answer_text", None) or "")]

    f.until(lambda: len(told()) == 2, "both askers told")
