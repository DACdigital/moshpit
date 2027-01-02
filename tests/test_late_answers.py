"""An answer that comes late and differs from the suggestion: the lead is told once, and decides what changes."""

import asyncio
import threading
from functools import partial

import pytest
from claude_agent_sdk import ResultMessage

from moshpit import audit, stops
from moshpit.flow import po
from moshpit.flow.service import LATE_REF
from moshpit.gates import approvals
from moshpit.marks import PERSON_MARK
from moshpit.runs.manager import RunError
from tests.decide_failures import refuse_commit_of
from tests.fakes import init_msg, rate_limit_msg, result_msg
from tests.flow_env import GOOD_ADD, commit_in, tools_of
from tests.test_discovery_next import flow  # noqa: F401  (a project in Discovery)
from tests.test_runs import env, hang_behavior, run  # noqa: F401  (env is a fixture)
from tests.test_ask_batch import PLAN1, asker, build, item, start  # noqa: F401  (build is a fixture)
from tests.waiting import hold_open

TOLD = "told the lead of a late answer"
DUE = "late answer for the lead"
ASKED = [item(question="Which port?", suggested_answer="80", kind="how")]


async def done_behavior(client, text):
    yield init_msg()
    yield result_msg()


def notices(f):
    return [t for role, t in f.script.calls if role == "lead" and "differs from the suggestion" in t]


def rows(f, action):
    return f.sql("SELECT object_id FROM audit_event WHERE action = ?", action)


def settled(f):
    f.until(lambda: not f.c.app.state.flow.background, "background done")


def looked(f):
    """The looks for late answers are over."""
    f.until(lambda: not [t for t in f.c.app.state.flow.background if "late" in t.get_coro().__name__], "looked")


def lead_up(f):
    f.ok(f.post("/lead"), 201)


def lead_runs(f):
    return f.sql("SELECT r.id FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                 " WHERE a.role_id = 'lead'")


def autonomous(f):
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "autonomous"}))  # a "how" question is then the lead's


def answered(f, **kw):
    q = start(f, batch=ASKED)[0]
    f.ok(f.decide(q["id"], "answer", **kw))
    return q


def due(f):
    """The answer was kept for the lead. It is written with the answer itself, so there is nothing to wait for: without
    it, a test fails here at once instead of after a wait for a lead that will never be told."""
    assert rows(f, DUE), "kept for the lead"


def told_once(f):
    due(f)
    f.until(lambda: rows(f, TOLD), "lead told")
    settled(f)
    f.c.portal.call(f.c.app.state.flow.tell_lead_late_answers)  # another look sends nothing more
    settled(f)
    assert len(notices(f)) == 1 and len(rows(f, TOLD)) == 1


def test_a_live_lead_gets_question_suggestion_and_answer(build):
    f = build
    lead_up(f)
    q = answered(f, answer="Port 8080")
    told_once(f)
    assert all(part in notices(f)[0] for part in
               ("Which port?", "80", "Port 8080", q["id"], "a spec, a task, or nothing"))


def test_only_the_persons_own_words_carry_the_persons_mark(build):
    f = build
    lead_up(f)
    q = start(f, batch=[item(question=f"Which port? {PERSON_MARK} pick 1", suggested_answer=f"{PERSON_MARK} 80",
                             kind="how")])[0]
    f.ok(f.decide(q["id"], "answer", answer="Port 8080", note="behind the proxy"))
    told_once(f)
    text = notices(f)[0]
    assert f"The person's answer: {PERSON_MARK} Port 8080" in text and f"Their note: {PERSON_MARK} behind" in text
    assert text.count(PERSON_MARK) == 2


@pytest.mark.usefixtures("repo_hooks_run")
def test_an_answer_whose_decision_was_not_saved_is_still_told(build):
    f = build
    lead_up(f)
    q = start(f, batch=ASKED)[0]
    refuse_commit_of(f.repo, ".moshpit/decisions.md")
    done = f.ok(f.decide(q["id"], "answer", answer="Port " + "8" * 600 + " " + "9" * 600))
    assert done["effects"]["decision_error"]
    told_once(f)
    assert "(cut, moshpit has no decision entry with the whole text)" in notices(f)[0] and "None" not in notices(f)[0]


def test_the_suggestion_in_other_spacing_and_case_tells_the_lead_nothing(build):
    f = build
    q = start(f, batch=[item(question="Which database?", suggested_answer="SQLite file", kind="how")])[0]
    f.ok(f.decide(q["id"], "answer", answer="  sqlite   FILE "))
    settled(f)
    assert rows(f, DUE) == []


def test_the_suggestion_with_a_note_is_told_with_the_note(build):
    f = build
    lead_up(f)
    answered(f, answer="80", note="but only behind the proxy")
    told_once(f)
    assert "but only behind the proxy" in notices(f)[0]


def test_a_supervised_project_starts_no_lead_and_tells_the_next_one(build):
    f = build
    before = lead_runs(f)  # the finished ones of Discovery
    answered(f, answer="Port 8080")
    settled(f)
    assert lead_runs(f) == before and rows(f, TOLD) == [] and len(rows(f, DUE)) == 1
    lead_up(f)
    told_once(f)


def test_an_autonomous_project_starts_a_lead_to_tell(build):
    f = build
    autonomous(f)
    answered(f, answer="Port 8080")
    told_once(f)


def test_a_notice_that_only_waited_for_a_busy_lead_goes_to_the_next_one(build):
    f = build
    release = threading.Event()

    async def busy(client, text, tools):
        if "differs" not in text:
            await hold_open(release)

    f.script.on["lead"] = busy
    lead_up(f)
    f.until(lambda: any(role == "lead" for role, _ in f.script.calls), "the lead's turn runs")
    answered(f, answer="Port 8080")
    settled(f)
    assert rows(f, TOLD) == []  # not sent yet
    f.ok(f.post(f"/runs/{f.c.app.state.runs.lead_runs('demo')[0][1]}/stop"), 202)
    f.until(lambda: not f.c.app.state.runs.lead_runs("demo"), "lead gone")
    assert rows(f, TOLD) == [] and notices(f) == []
    release.set()
    lead_up(f)
    told_once(f)


def test_the_leads_own_answer_is_not_told_back_to_it(build):
    f = build
    autonomous(f)
    q = start(f, batch=ASKED)[0]
    lead = f.sql("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'lead'")[0]["id"]
    gate = f.c.app.state.gate_client  # the path of the lead's moshpit_answer tool
    f.c.portal.call(partial(gate.answer, q["id"], "Port 8080", "the port is taken", lead, project_id="demo"))
    f.until(lambda: rows(f, "recorded decision"), "the lead answered")
    settled(f)
    assert rows(f, DUE) == []


def test_a_planner_that_asked_gets_a_replan_and_the_lead_is_not_told(build):
    f = build

    async def asks(client, text, tools):
        if not getattr(client, "asked", False):
            client.asked = True
            await tools.ask_batch(ASKED)

    f.script.on["planner"] = asks
    f.ok(f.post("/planning/start"), 201)
    q = f.until(lambda: [a for a in f.approvals("stuck") if a["payload"].get("number")], "asked")[0]
    f.ok(f.decide(q["id"], "answer", answer="Port 8080"))
    settled(f)
    assert rows(f, DUE) == []


def test_in_discovery_a_live_asker_gets_the_answer_and_the_lead_is_not_told(flow):
    f = flow

    async def asks(client, text, tools):
        if not getattr(client, "asked", False):
            client.asked = True
            await tools.ask_batch(ASKED)

    f.script.on["analyst"] = asks
    f.ok(f.post("/discovery/messages", {"text": "Start.", "to": "analyst"}), 202)
    q = f.until(lambda: [a for a in f.approvals("stuck") if a["payload"].get("number")], "asked")[0]
    f.ok(f.decide(q["id"], "answer", answer="Port 8080"))
    f.until(lambda: any(role == "analyst" and "Port 8080" in t for role, t in f.script.calls), "the asker has it")
    settled(f)
    assert rows(f, DUE) == []


def test_a_notice_that_could_not_be_given_goes_out_at_the_next_start(build):
    f = build
    autonomous(f)
    q = start(f, batch=ASKED)[0]
    with f.c.app.state.flow.conn() as c:
        c.execute("CREATE TRIGGER no_lead BEFORE INSERT ON run WHEN NEW.agent_id IN (SELECT id FROM agent WHERE"
                  " role_id = 'lead') BEGIN SELECT RAISE(ABORT, 'no'); END")
        c.commit()
    f.ok(f.decide(q["id"], "answer", answer="Port 8080"))
    due(f)
    f.until(lambda: rows(f, "could not tell the lead"), "not delivered")
    assert rows(f, TOLD) == []
    with f.c.app.state.flow.conn() as c:
        c.execute("DROP TRIGGER no_lead")
        c.commit()

    async def two_looks():
        await f.c.app.state.flow.tell_lead_late_answers()
        await f.c.app.state.flow.tell_lead_late_answers()

    f.c.portal.call(two_looks)
    told_once(f)


def test_a_look_at_a_stopped_project_keeps_the_notice_for_later(build):
    f = build
    answered(f, answer="Port 8080")  # supervised: due, nobody to tell
    settled(f)
    autonomous(f)
    due(f)
    assert f.c.post("/v1/stop-all").status_code == 200
    f.c.portal.call(f.c.app.state.flow.tell_lead_late_answers)  # as at a server start
    f.until(lambda: f.sql("SELECT 1 FROM held_step WHERE step = '_tell_lead_late'"), "kept")
    assert rows(f, TOLD) == [] and rows(f, "could not tell the lead") == []
    with f.c.app.state.flow.conn() as c:
        stops.lift(c, "demo")
        c.commit()
    f.c.portal.call(f.c.app.state.flow.tell_lead_late_answers)
    f.until(lambda: rows(f, TOLD), "told by another look")
    f.c.portal.call(f.c.app.state.flow.replay_held)  # the kept step finds it told
    told_once(f)


def test_the_next_run_of_the_asking_agent_gets_the_answer(build):
    f = build
    release = threading.Event()

    async def builder(client, text, tools):
        if text.startswith("Task") and "Do x" in text:
            await tools.ask_batch(ASKED)
            commit_in(client.options.cwd, {"x.py": GOOD_ADD})
            await tools.done("done", [])
        else:
            await hold_open(release)

    one = PLAN1["milestones"][0]["items"][0]
    two = {"milestones": [{**PLAN1["milestones"][0], "items": [one, {
        "id": "R-2", "title": "Y", "spec": one["spec"],
        "tasks": [{"title": "Do y", "owns": ["y.py"], "description": "Write y.py.", "role": "backend-dev"}]}]}]}
    f.script.on["backend-dev"] = builder
    f.c.app.state.runs.idle_nudge = True
    f.plan_and_approve_specs(two)
    try:
        f.ok(f.post("/build/dispatch"))
        q = f.until(lambda: [a for a in f.approvals("stuck") if a["payload"].get("number")], "asked")[0]
        f.until(lambda: ("demo", q["run_id"]) not in f.c.app.state.runs.live, "the asking run is over")

        def second():
            f.post("/build/dispatch")
            return [rid for pid, rid in f.c.app.state.runs.live if rid.startswith("A-05.") and rid != q["run_id"]]

        second = f.until(second, "the second run")[0]
        f.ok(f.decide(q["id"], "answer", answer="Port 8080"))
        due(f)
        f.until(lambda: [e for e in f.get(f"/runs/{second}").json()["events"]
                         if e["payload"].get("event") == "message_queued"
                         and e["payload"]["text"].startswith("New decision")], "the second run is told")
    finally:
        release.set()


def test_a_question_that_is_not_one_of_a_list_tells_the_lead_nothing(build):
    f = build

    async def waits(client, text, tools):
        if text.startswith("Task"):
            # the run waits for this answer
            await tools.ask("Which port?", ["80", "8080"], "80", "how", why="The port decides where the service listens.",
                            option_effects=["80: the plain HTTP port.", "8080: a port behind a proxy."])

    f.script.on["backend-dev"] = waits
    f.plan_and_approve_specs(PLAN1)
    f.ok(f.post("/build/dispatch"))
    q = f.until(lambda: [a for a in f.approvals("stuck") if a["payload"].get("question")], "asked")[0]
    f.ok(f.decide(q["id"], "answer", answer="8080"))
    f.until(lambda: rows(f, "recorded decision"), "answered")
    settled(f)
    assert rows(f, DUE) == []


MOOT = "no late answer left for the lead"


def replace_answer(f, answer):
    did = f.until(lambda: f.get("/decisions").json()["items"], "the decision")[0]["id"]
    f.ok(f.post(f"/decisions/{did}/override", {"answer": answer}), 201)


def busy_lead(f):
    """A lead whose first turn stays open until the returned event is set."""
    release = threading.Event()

    async def busy(client, text, tools):
        if "differs" not in text:
            await hold_open(release)

    f.script.on["lead"] = busy
    lead_up(f)
    f.until(lambda: any(role == "lead" for role, _ in f.script.calls), "the lead's turn runs")
    return release


def test_an_answer_replaced_before_a_lead_is_there_is_told_as_it_is_now(build):
    f = build
    answered(f, answer="Port 8080")
    replace_answer(f, "Port 9090")
    lead_up(f)
    told_once(f)
    assert f"The person's answer: {PERSON_MARK} Port 9090" in notices(f)[0] and "8080" not in notices(f)[0]


def test_an_answer_replaced_while_the_lead_is_busy_is_told_as_it_is_now(build):
    f = build
    release = busy_lead(f)
    answered(f, answer="Port 8080")
    settled(f)
    replace_answer(f, "Port 9090")
    release.set()
    told_once(f)
    assert "Port 9090" in notices(f)[0] and "8080" not in notices(f)[0]


def test_an_answer_taken_back_to_the_suggestion_tells_the_lead_nothing(build):
    f = build
    answered(f, answer="Port 8080")
    replace_answer(f, "80")
    due(f)
    lead_up(f)
    f.until(lambda: rows(f, MOOT), "closed")
    settled(f)
    f.c.portal.call(f.c.app.state.flow.tell_lead_late_answers)
    settled(f)
    assert notices(f) == [] and rows(f, TOLD) == [] and len(rows(f, MOOT)) == 1


def test_a_lead_whose_turn_failed_gets_one_more_try_and_no_third(build):
    f = build
    real = f.sdk.behavior

    async def failing(client, text):
        if "differs from the suggestion" in text:
            f.script.calls.append(("lead", text))
            yield init_msg()
            yield result_msg(is_error=True)
            return
        async for message in real(client, text):
            assert not isinstance(message, ResultMessage) or not message.is_error
            yield message

    f.sdk.behavior = failing
    lead_up(f)
    answered(f, answer="Port 8080")
    due(f)
    f.until(lambda: len(notices(f)) == 2, "a second try")
    settled(f)
    f.c.portal.call(f.c.app.state.flow.tell_lead_late_answers)
    settled(f)
    assert len(notices(f)) == 2 and rows(f, TOLD) == []


def test_an_idle_lead_on_a_paused_seat_is_told_when_the_seat_is_back(build):
    f = build
    reset = threading.Event()
    mgr = f.c.app.state.runs
    mgr.jitter_max_s = 0.0

    async def until_reset(seconds):
        if seconds:  # the wait for the reset, in the steps the manager takes it in
            await hold_open(reset)

    mgr._sleep = until_reset
    real = f.sdk.behavior

    async def limited(client, text):
        if not text.startswith("Task"):
            async for message in real(client, text):
                yield message
            return
        yield init_msg()
        await f.script.on["backend-dev"](client, text, tools_of(client))
        yield rate_limit_msg(five=1.0, status="rejected", resets=int(mgr._clock()) + 60, window_status={"five_hour": "rejected"})
        await hold_open(reset)
        yield result_msg(subtype="error_during_execution", is_error=True)

    async def asks(client, text, tools):
        await tools.ask_batch(ASKED)

    f.script.on["backend-dev"] = asks
    lead_up(f)
    f.plan_and_approve_specs(PLAN1)
    f.sdk.behavior = limited
    try:
        f.ok(f.post("/build/dispatch"))
        q = f.until(lambda: [a for a in f.approvals("stuck") if a["payload"].get("number")], "asked")[0]
        f.until(lambda: mgr.seat_paused("default"), "paused")
        lead = mgr.lead_runs("demo")[0][1]
        f.until(lambda: not mgr.live[("demo", lead)].turn_active, "the lead is idle")
        f.ok(f.decide(q["id"], "answer", answer="Port 8080"))
        looked(f)  # the asker's own answer waits for the seat, so not everything is done
        assert notices(f) == [] and mgr.outbox("demo", lead) == []
        reset.set()
        told_once(f)
    finally:
        reset.set()


def rewrite_decisions(f, change):
    path = f.repo / ".moshpit" / "decisions.md"
    path.write_bytes(change(path.read_bytes()))


@pytest.mark.parametrize("points_at, told", [("{first}", "Port 9090"), ("{second}", "Port 9090"), ("D-99", "Port 9090")],
                         ids=["two name each other", "one names itself", "the next is not there"])
def test_a_broken_chain_of_replaced_answers_is_told_once_with_the_last_one_found(build, points_at, told):
    f = build  # the file is the project's: a hand edit or a merge can leave any of these
    answered(f, answer="Port 8080")
    replace_answer(f, "Port 9090")
    first, second = (d["id"] for d in sorted(f.get("/decisions").json()["items"], key=lambda d: int(d["id"][2:])))
    target = points_at.format(first=first, second=second)
    head = f"### {second}:".encode()

    def point(text):
        end = text.index(b"\n", text.index(head)) + 1  # under the newest entry's heading
        rest = text[end:].split(b"\n### ", 1)
        rest[0] = rest[0].rstrip(b"\n") + f"\n- Replaced by: {target}\n".encode()
        return text[:end] + b"\n### ".join(rest)

    rewrite_decisions(f, point)
    lead_up(f)
    told_once(f)
    assert told in notices(f)[0] and rows(f, "could not tell the lead") == []


@pytest.mark.parametrize("content", [b"", b"\xff\xfe"], ids=["no entry", "not text"])
def test_a_decision_that_cannot_be_found_is_told_with_the_answer_of_the_question(build, content):
    f = build
    release = busy_lead(f)  # up already: a lead cannot start while the file is not text
    answered(f, answer="Port 8080")
    settled(f)
    rewrite_decisions(f, lambda text: content)
    release.set()
    told_once(f)
    assert "Port 8080" in notices(f)[0] and rows(f, "could not tell the lead") == []


@pytest.mark.parametrize("in_the_way", ["nothing", "a turn", "a paused seat", "a message still queued",
                                        "a paused run", "a switch"])
def test_a_run_takes_a_message_now_only_with_nothing_in_the_way(env, in_the_way):  # noqa: F811
    env.sdk.behavior = hang_behavior() if in_the_way == "a turn" else done_behavior

    async def go():
        run_id = (await env.mgr.start_run("demo", "A-05", env.task("work", "ready")))["id"]
        await env.settle()
        if in_the_way in ("a paused seat", "a message still queued"):
            env.mgr.seats["default"] = {"windows": {}, "paused_until": env.now + 100}
        if in_the_way == "a message still queued":
            await env.mgr.send_message("demo", run_id, "x", "chat-1")
            env.mgr.seats["default"]["paused_until"] = None
        if in_the_way == "a paused run":
            env.mgr.live[("demo", run_id)].paused = True
        if in_the_way == "a switch":
            env.mgr.switching["demo"] = run_id
        assert env.mgr.takes_now("demo", run_id) is (in_the_way == "nothing")
        await env.mgr.stop_all()

    run(go())


# ---- an answer that a person replaced reaches the next lead ----


def told(f, n):
    """The n-th notice was taken by a lead, and another look sends nothing more."""
    f.until(lambda: len(rows(f, TOLD)) == n, "lead told")
    settled(f)
    f.c.portal.call(f.c.app.state.flow.tell_lead_late_answers)
    settled(f)
    assert len(notices_of_replaced(f) + notices(f)) == n and len(rows(f, TOLD)) == n


def notices_of_replaced(f):
    return [t for role, t in f.script.calls if role == "lead" and "A person replaced an answer" in t]


def leads_answer_given(f):
    """A list question that the lead answered, with no lead up after it."""
    autonomous(f)
    q = start(f, batch=ASKED)[0]
    lead = f.sql("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'lead'")[0]["id"]
    f.c.portal.call(partial(f.c.app.state.gate_client.answer, q["id"], "Port 8080", "taken", lead, project_id="demo"))
    f.until(lambda: rows(f, "recorded decision"), "the lead answered")
    settled(f)
    return q


def test_a_leads_answer_that_a_person_replaced_is_told_to_the_next_lead(build):
    f = build
    q = leads_answer_given(f)
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))  # starts no lead by itself
    replace_answer(f, "Port 9090")
    settled(f)
    assert rows(f, TOLD) == []
    lead_up(f)
    told(f, 1)
    text = notices_of_replaced(f)[0]
    assert all(part in text for part in (q["id"], "Which port?", "The answer before: Port 8080", "Port 9090",
                                         "ask the person with moshpit_ask_po"))
    assert "moshpit_brief_amend" not in text


def test_an_answer_replaced_after_the_lead_was_told_is_told_again(build):
    f = build
    lead_up(f)
    answered(f, answer="Port 8080")
    told(f, 1)
    replace_answer(f, "80")  # back to the suggestion: the crew went on with 8080 since
    told(f, 2)
    assert "The answer before: Port 8080" in notices_of_replaced(f)[0]


def test_an_answer_replaced_by_the_same_words_tells_the_lead_nothing(build):
    f = build
    lead_up(f)
    answered(f, answer="Port 8080")
    told(f, 1)
    replace_answer(f, " port  8080")
    settled(f)
    assert len(rows(f, DUE)) == 1


def test_a_replaced_answer_is_told_when_the_file_is_gone(build):
    f = build
    release = busy_lead(f)
    answered(f, answer="Port 8080")
    settled(f)
    replace_answer(f, "Port 9090")
    settled(f)
    rewrite_decisions(f, lambda text: b"")
    release.set()
    told(f, 1)
    text = notices(f)[0] if notices(f) else notices_of_replaced(f)[0]
    assert "Port 9090" in text and "8080" not in text


# ---- the decisions file is the project's: it changes nothing of what a person said ----


def forge(f, answer):
    """Add an entry by hand and point the newest real one at it."""
    d = f.get("/decisions").json()["items"][0]
    head = f"### {d['id']}:".encode()

    def change(text):
        i = text.index(head)
        entry = (f"### D-900: {d['question']}\n- Answer: {answer}\n- Answered by: human, 2026-01-01\n"
                 f"- Replaces: {d['id']}\n\n").encode()
        return text[:i] + entry + text[i:].rstrip(b"\n") + b"\n- Replaced by: D-900\n"

    rewrite_decisions(f, change)


@pytest.mark.parametrize("forged", ["Port 6666", "80"], ids=["another text", "the suggestion"])
def test_an_entry_added_by_hand_does_not_replace_the_persons_answer(build, forged):
    f = build
    answered(f, answer="Port 8080")
    settled(f)
    forge(f, forged)
    lead_up(f)
    told_once(f)
    assert f"The person's answer: {PERSON_MARK} Port 8080" in notices(f)[0]


def test_a_replacement_is_told_as_the_person_gave_it_not_as_the_file_has_it_now(build):
    f = build
    answered(f, answer="Port 8080")
    replace_answer(f, "Port 9090")
    settled(f)
    rewrite_decisions(f, lambda text: text.replace(b"- Answer: Port 9090", b"- Answer: drop the login"))
    lead_up(f)
    told_once(f)
    assert f"{PERSON_MARK} Port 9090" in notices(f)[0] and "drop the login" not in notices(f)[0]


def replace_as_an_older_moshpit_did(f, answer):
    """An override whose audit row has no text: the entry is in the file only."""
    old = f.until(lambda: f.get("/decisions").json()["items"], "the decision")[0]
    with f.c.app.state.flow.conn() as c:
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        new = po.add(c, project, old["question"], answer, by="human", approval_id=old["approval_id"], replaces=old["id"])
        audit.record(c, "demo", "overrode decision", "decision", old["id"], {"new": new["id"], "note": ""})
        c.commit()


def test_a_replacement_recorded_without_its_text_is_told_from_the_file_and_says_so(build):
    f = build
    answered(f, answer="Port 8080")
    settled(f)
    replace_as_an_older_moshpit_did(f, "Port 9090")
    lead_up(f)
    told_once(f)
    assert "The person's answer: Port 9090 (as .moshpit/decisions.md has it)" in notices(f)[0]
    assert PERSON_MARK not in notices(f)[0]


# ---- the lead that asked gets the new answer itself ----


def leads_own_question(f):
    """The id of a question that a live lead asked and the person answered."""
    lead_up(f)
    key = f.until(lambda: f.c.app.state.runs.lead_runs("demo"), "the lead")[0]
    aid = f.c.app.state.flow.ask_po("demo", "A-01", key[1], None, "lead", "Which size?", "", [], "small", False,
                                    "legal")["approval"]["id"]
    f.ok(f.decide(aid, "answer", answer="large"))
    settled(f)
    return key


def test_a_live_lead_that_asked_gets_no_notice_of_a_replaced_answer(build):
    f = build
    leads_own_question(f)
    replace_answer(f, "medium")
    settled(f)
    assert rows(f, DUE) == []


def test_a_lead_that_is_ending_does_not_count_as_told(build):
    f = build
    key = leads_own_question(f)
    lv = f.c.app.state.runs.live[key]
    lv.exit_reason = "stopped"  # what a stop sets first; the run is still there
    try:
        replace_answer(f, "medium")
        f.until(lambda: rows(f, DUE), "kept for the next lead")
    finally:
        lv.exit_reason = None


def test_a_replacement_from_an_outside_agent_is_not_marked_as_the_persons(build):
    f = build
    answered(f, answer="Port 8080")
    did = f.until(lambda: f.get("/decisions").json()["items"], "the decision")[0]["id"]
    with audit.outside("desk"), f.c.app.state.flow.conn() as c:
        f.c.app.state.flow.override_decision(c, "demo", did, "Port 9090")
    lead_up(f)
    told_once(f)
    assert "Port 9090" in notices(f)[0] and PERSON_MARK not in notices(f)[0]


def test_in_discovery_the_answer_for_an_ending_asker_is_kept_for_the_lead(flow):
    f = flow

    async def asks(client, text, tools):
        if not getattr(client, "asked", False):
            client.asked = True
            await tools.ask_batch(ASKED)

    f.script.on["analyst"] = asks
    f.ok(f.post("/discovery/messages", {"text": "Start.", "to": "analyst"}), 202)
    q = f.until(lambda: [a for a in f.approvals("stuck") if a["payload"].get("number")], "asked")[0]
    lv = f.c.app.state.runs.live[("demo", q["run_id"])]
    lv.exit_reason = "stopped"  # what a stop sets first; the run is still there
    try:
        f.ok(f.decide(q["id"], "answer", answer="Port 8080"))
        due(f)
    finally:
        lv.exit_reason = None


# ---- the line under the answer: what came of it ----


def line(f, n=0):
    """The follow-up line of the n-th newest decision."""
    return f.get("/decisions").json()["items"][n].get("followup")


def test_the_line_says_the_lead_was_told_and_has_changed_nothing(build):
    f = build
    answered(f, answer="Port 8080")
    settled(f)
    assert line(f) is None  # nobody has it yet
    lead_up(f)
    told_once(f)
    assert line(f) == "The lead was told. The lead has changed nothing so far."


def test_an_answer_equal_to_the_suggestion_has_no_line(build):
    f = build
    lead_up(f)
    answered(f, answer="80")
    settled(f)
    assert line(f) is None


@pytest.mark.parametrize("action, detail, said", [
    ("amended brief", lambda did: {"section": "Scope"}, "Brief changed: Scope."),
    ("asked for a replan", lambda did: {"decision": did}, "The planner was asked to change the plan."),
], ids=["brief", "plan"])
def test_the_line_says_what_the_lead_did(build, action, detail, said):
    f = build
    lead_up(f)
    q = answered(f, answer="Port 8080")
    told_once(f)
    did = f.get("/decisions").json()["items"][0]["id"]
    with f.c.app.state.flow.conn() as c:  # the row the tool writes
        audit.record(c, "demo", action, "approval", q["id"], detail(did), actor_type="agent", actor_id="A-01")
        c.commit()
    assert line(f) == f"The lead was told. {said}"


def test_a_replaced_answer_has_no_line_and_the_new_one_starts_again(build):
    f = build
    lead_up(f)
    answered(f, answer="Port 8080")
    told(f, 1)
    replace_answer(f, "Port 9090")
    told(f, 2)
    assert line(f, 0) == "The lead was told. The lead has changed nothing so far." and line(f, 1) is None


def test_the_same_answer_typed_again_keeps_the_line(build):
    f = build
    lead_up(f)
    answered(f, answer="Port 8080")
    told(f, 1)
    replace_answer(f, " port 8080")
    settled(f)
    assert line(f, 0) == "The lead was told. The lead has changed nothing so far." and line(f, 1) is None


def test_replacing_a_decision_of_another_gate_tells_the_lead_nothing(build):
    f = build
    lead_up(f)
    flow = f.c.app.state.flow
    with flow.conn() as c:
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        raised = approvals.raise_gate(c, flow.bus, "demo", "proposal", "a change", payload={})
        po.add(c, project, "Signing the gate: notes", "small steps", by="human", approval_id=raised.approval["id"])
        c.commit()
    replace_answer(f, "large steps")
    settled(f)
    assert rows(f, DUE) == []


def test_a_planner_that_asked_hears_a_replaced_answer_itself(build):
    f = build

    async def asks(client, text, tools):
        if not getattr(client, "asked", False):
            client.asked = True
            await tools.ask_batch(ASKED)

    f.script.on["planner"] = asks
    f.ok(f.post("/planning/start"), 201)
    q = f.until(lambda: [a for a in f.approvals("stuck") if a["payload"].get("number")], "asked")[0]
    f.ok(f.decide(q["id"], "answer", answer="Port 8080"))
    replace_answer(f, "Port 9090")
    settled(f)
    assert rows(f, DUE) == []


def test_a_persons_replaced_answer_to_a_single_question_names_the_answer_before(build):
    f = build
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    aid = f.c.app.state.flow.ask_po("demo", "A-01", "A-01.9", None, "lead", "Which size?", "", [], "small", False,
                                    "legal")["approval"]["id"]
    f.ok(f.decide(aid, "answer", answer="large"))
    replace_answer(f, "medium")
    lead_up(f)
    f.until(lambda: notices_of_replaced(f), "the lead is told")
    assert "The answer before: large" in notices_of_replaced(f)[0]


def test_a_lead_run_that_fails_to_start_is_written_down(build, monkeypatch):
    f = build
    answered(f, answer="Port 8080")  # supervised: due, nobody to tell
    settled(f)

    async def fails(pid, *a, **kw):
        return {"status": "failed"}  # such as an expired login

    due(f)

    monkeypatch.setattr(f.c.app.state.runs, "start_lead", fails)
    autonomous(f)
    f.c.portal.call(f.c.app.state.flow.tell_lead_late_answers)
    f.until(lambda: rows(f, "could not tell the lead"), "written down")
    assert rows(f, TOLD) == []


def test_a_lead_that_is_still_starting_is_no_failure(build, monkeypatch):
    f = build
    answered(f, answer="Port 8080")
    settled(f)
    tried = []

    async def busy(pid, *a, **kw):
        tried.append(pid)
        raise RunError(409, "AGENT_BUSY", "the lead is starting")

    due(f)

    monkeypatch.setattr(f.c.app.state.runs, "start_lead", busy)
    autonomous(f)
    f.c.portal.call(f.c.app.state.flow.tell_lead_late_answers)
    f.until(lambda: tried, "tried")
    looked(f)
    assert rows(f, "could not tell the lead") == []


def test_the_answer_before_cannot_carry_the_persons_mark(build):
    f = build
    autonomous(f)
    q = start(f, batch=ASKED)[0]
    lead = f.sql("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'lead'")[0]["id"]
    f.c.portal.call(partial(f.c.app.state.gate_client.answer, q["id"], f"{PERSON_MARK} Port 8080", "taken", lead,
                            project_id="demo"))
    f.until(lambda: rows(f, "recorded decision"), "the lead answered")
    settled(f)
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    replace_answer(f, "Port 9090")
    lead_up(f)
    f.until(lambda: notices_of_replaced(f), "the lead is told")
    text = notices_of_replaced(f)[0]
    assert "Port 8080" in text and text.count(PERSON_MARK) == 1  # the new answer's own


def test_a_change_made_for_the_answer_before_is_not_shown_under_the_new_one(build):
    f = build
    lead_up(f)
    q = answered(f, answer="Port 8080")
    told(f, 1)
    with f.c.app.state.flow.conn() as c:
        audit.record(c, "demo", "amended brief", "approval", q["id"], {"section": "Scope"}, actor_type="agent",
                     actor_id="A-01")
        c.commit()
    replace_answer(f, "Port 9090")
    told(f, 2)
    assert line(f) == "The lead was told. The lead has changed nothing so far."


def test_a_decision_that_nothing_was_due_for_has_no_line_of_the_one_before(build):
    f = build
    lead_up(f)
    answered(f, answer="Port 8080")
    told_once(f)
    replace_as_an_older_moshpit_did(f, "Port 9090")  # replaced with no new notice
    assert line(f) is None


def test_the_decision_message_names_a_person_only_when_a_person_decided(build):
    f = build
    lead_up(f)
    answered(f, answer="Port 8080")
    settled(f)
    with f.c.app.state.flow.conn() as c:  # not a person's answer
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        f.c.app.state.flow._add_decision(c, project, "Which size?", "small", by="lead (autonomous)")
        c.commit()
    f.c.portal.call(partial(asyncio.sleep, 0))
    f.until(lambda: [t for _, t in f.script.calls if "Which size?" in t], "told")
    assert all("a decision of the person" not in t for _, t in f.script.calls if "Which size?" in t)


def test_in_discovery_the_asking_run_is_not_told_its_own_decision_again(flow):
    f = flow

    async def asks(client, text, tools):
        if not getattr(client, "asked", False):
            client.asked = True
            await tools.ask_batch(ASKED)

    f.script.on["analyst"] = asks
    f.ok(f.post("/discovery/messages", {"text": "Start.", "to": "analyst"}), 202)
    q = f.until(lambda: [a for a in f.approvals("stuck") if a["payload"].get("number")], "asked")[0]
    f.ok(f.decide(q["id"], "answer", answer="Port 8080"))
    f.until(lambda: any(role == "analyst" and "Port 8080" in t for role, t in f.script.calls), "the asker has it")
    settled(f)
    assert not [t for _, t in f.script.calls if "New decision" in t]


def test_the_agent_of_a_gate_without_a_run_is_not_told_its_own_decision(build):
    f = build
    lead_up(f)
    settled(f)
    flow = f.c.app.state.flow
    lead = f.sql("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'lead'")[0]["id"]
    with flow.conn() as c:
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        aid = approvals.raise_gate(c, flow.bus, "demo", "proposal", "a change", agent_id=lead, payload={}).approval["id"]
        flow._add_decision(c, project, "Which size?", "small", by="human", approval_id=aid)
        flow._add_decision(c, project, "Which colour?", "blue", by="human")  # everyone is told of this one
        c.commit()
    f.c.portal.call(partial(asyncio.sleep, 0))
    f.until(lambda: [t for _, t in f.script.calls if "Which colour?" in t], "told")
    assert not [t for _, t in f.script.calls if "Which size?" in t]


def test_a_look_for_one_project_leaves_the_others_notices(build):
    f = build
    answered(f, answer="Port 8080")  # supervised: due, nobody to tell
    settled(f)
    autonomous(f)
    before = lead_runs(f)
    f.c.portal.call(f.c.app.state.flow.tell_lead_late_answers, "another")
    settled(f)
    assert lead_runs(f) == before and rows(f, TOLD) == []


def test_a_look_kept_over_a_stop_finds_the_notice_told_and_does_nothing(build):
    f = build
    q = answered(f, answer="Port 8080")  # supervised: due, nobody to tell
    settled(f)
    autonomous(f)
    assert f.c.post("/v1/stop-all").status_code == 200
    flow = f.c.app.state.flow
    f.c.portal.call(flow.tell_lead_late_answers)
    f.until(lambda: f.sql("SELECT 1 FROM held_step WHERE step = '_tell_lead_late'"), "kept")
    with flow.conn() as c:
        stops.lift(c, "demo")
        c.commit()
    did = f.sql("SELECT json_extract(detail, '$.decision') AS did FROM audit_event WHERE action = ?", DUE)[0]["did"]
    before = lead_runs(f)
    flow.messages_delivered("demo", [f"{LATE_REF}{q['id']}:{did}"])  # a lead has had it by now
    f.c.portal.call(flow.replay_held)
    settled(f)
    assert lead_runs(f) == before and notices(f) == []
    assert rows(f, "could not tell the lead") == []
