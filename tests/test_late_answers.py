"""An answer that comes late and differs from the suggestion: the lead is told once, and decides what changes."""

import re

from moshpit import stops
from tests.test_ask_batch import PLAN1, asker, build, item, start  # noqa: F401  (build is a fixture)

TOLD = "told the lead of a late answer"
DUE = "late answer for the lead"
ASKED = [item(question="Which port?", suggested_answer="80", kind="how")]


def notices(f):
    return [t for role, t in f.script.calls if role == "lead" and "differs from the suggestion" in t]


def rows(f, action):
    return f.sql("SELECT object_id FROM audit_event WHERE action = ?", action)


def settled(f):
    f.until(lambda: not f.c.app.state.flow.background, "background done")


def answered(f, **kw):
    q = start(f, batch=ASKED)[0]
    f.ok(f.decide(q["id"], "answer", **kw))
    return q


def test_a_different_answer_reaches_the_lead_with_question_suggestion_and_answer(build):
    f = build
    q = answered(f, answer="Port 8080")
    f.until(lambda: rows(f, TOLD), "lead told")
    [text] = notices(f)
    assert all(part in text for part in ("Which port?", "80", "Port 8080", q["id"], "a spec, a task, or nothing"))
    f.c.portal.call(f.c.app.state.flow.tell_lead_late_answers)  # as at a server start
    settled(f)
    assert len(notices(f)) == 1 and len(rows(f, TOLD)) == 1


def test_the_suggestion_in_other_spacing_and_case_tells_the_lead_nothing(build):
    f = build
    q = start(f, batch=[item(question="Which database?", suggested_answer="SQLite file", kind="how")])[0]
    f.ok(f.decide(q["id"], "answer", answer="  sqlite   FILE "))
    settled(f)
    assert rows(f, DUE) == [] and notices(f) == []


def test_the_suggestion_with_a_note_is_told_with_the_note(build):
    f = build
    answered(f, answer="80", note="but only behind the proxy")
    f.until(lambda: rows(f, TOLD), "lead told")
    assert "but only behind the proxy" in notices(f)[0]


def test_the_leads_own_answer_is_not_told_back_to_it(build):
    f = build
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "autonomous"}))  # a "how" question is then the lead's

    async def answers(client, text, tools):
        if found := re.search(r"moshpit_answer\((AP-\d+)", text):
            await tools.answer(found[1], "Port 8080", "the port is taken")

    f.script.on["lead"] = answers
    f.script.on["backend-dev"] = asker(ASKED)
    f.c.app.state.runs.idle_nudge = True
    f.plan_and_approve_specs(PLAN1)
    f.ok(f.post("/build/dispatch"))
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


def test_a_notice_that_could_not_be_given_goes_out_at_the_next_start(build):
    f = build
    start_q = start(f, batch=ASKED)[0]
    with f.c.app.state.flow.conn() as c:
        c.execute("CREATE TRIGGER no_lead BEFORE INSERT ON run WHEN NEW.agent_id IN (SELECT id FROM agent WHERE"
                  " role_id = 'lead') BEGIN SELECT RAISE(ABORT, 'no'); END")
        c.commit()
    f.ok(f.decide(start_q["id"], "answer", answer="Port 8080"))
    f.until(lambda: rows(f, "could not tell the lead"), "not delivered")
    assert rows(f, TOLD) == [] and notices(f) == []
    with f.c.app.state.flow.conn() as c:
        c.execute("DROP TRIGGER no_lead")
        c.commit()

    async def two_starts():  # a second look before the first notice is out sends nothing more
        await f.c.app.state.flow.tell_lead_late_answers()
        await f.c.app.state.flow.tell_lead_late_answers()

    f.c.portal.call(two_starts)
    f.until(lambda: rows(f, TOLD), "told after the start")
    settled(f)
    assert len(notices(f)) == 1 and len(rows(f, TOLD)) == 1


def test_a_stopped_project_keeps_the_notice_for_later(build):
    f = build
    q = start(f, batch=ASKED)[0]
    assert f.c.post("/v1/stop-all").status_code == 200
    f.ok(f.decide(q["id"], "answer", answer="Port 8080"))
    f.until(lambda: f.sql("SELECT 1 FROM held_step WHERE step = '_tell_lead_late'"), "kept")
    assert rows(f, TOLD) == [] and rows(f, "could not tell the lead") == [] and notices(f) == []
    with f.c.app.state.flow.conn() as c:
        stops.lift(c, "demo")
        c.commit()
    f.c.portal.call(f.c.app.state.flow.replay_held)
    f.until(lambda: rows(f, TOLD), "told after the stop")
    assert len(notices(f)) == 1


def test_a_question_that_is_not_one_of_a_list_tells_the_lead_nothing(build):
    f = build

    async def waits(client, text, tools):
        if text.startswith("Task"):
            await tools.ask("Which port?", ["80", "8080"], "80", "how")  # the run waits for this answer

    f.script.on["backend-dev"] = waits
    f.plan_and_approve_specs(PLAN1)
    f.ok(f.post("/build/dispatch"))
    q = f.until(lambda: [a for a in f.approvals("stuck") if a["payload"].get("question")], "asked")[0]
    f.ok(f.decide(q["id"], "answer", answer="8080"))
    f.until(lambda: rows(f, "recorded decision"), "answered")
    settled(f)
    assert rows(f, DUE) == []
