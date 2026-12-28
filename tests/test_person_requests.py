"""What a person asks for in "Plan more work" is saved as their own request: the planner and the lead agent can read it,
a spec can name it, and it wins over an older answer the lead agent gave alone."""

from datetime import UTC, datetime, timedelta

import pytest

from moshpit import digest, notes
from moshpit.flow import discovery, po
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.marks import PERSON_MARK
from moshpit.workers.mcp import build_tools
from tests.test_control_mcp import mc  # noqa: F401  (mc is a fixture)
from tests.test_notes_api import UI, flow, listed, phone, write  # noqa: F401  (flow is a fixture)
from tests.test_notes_plan import note, plan, prompts, state

WISH = "Add a web page that shows the sum"
Q = "Is a web page in scope?"


def ask(f, text=WISH, headers=UI, **body):
    """The person's request as it is saved, once the planner has it."""
    run = f.ok(plan(f, headers, note=text, **body), 201)
    f.until(lambda: prompts(f), "the planner's prompt")
    return next((n for n in listed(f) if n["text"] == text), None), run


def digest_of(f):
    with f.c.app.state.flow.conn() as c:
        return digest.build_digest(c, "demo")


def gate_message(f):
    app = f.c.app.state.flow
    with app.conn() as c:
        aid = approvals.raise_gate(c, app.bus, "demo", "spec", "Approve spec R-9", payload={"item_id": "R-9"}).approval["id"]
        c.commit()
        return digest.approval_message(c, "demo", aid)


def marked(text):
    return [line for line in text.splitlines() if line.startswith(f"- {PERSON_MARK} asked for")]


def saved(f, n, text="wish", at=None):
    """`n` requests of the person, straight into the store, oldest first."""
    ids = []
    with f.c.app.state.flow.conn() as c:
        for i in range(n):
            note = notes.add(c, "demo", f"{text} {i}", "/p/demo", "alex")
            notes.take(c, "demo", [note["id"]], "A-01.1", "alex")
            ids.append(note["id"])
        if at:
            c.execute("UPDATE feedback_note SET taken_at = ?", (at,))
        c.commit()
    return ids


# saved ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("on_a_phone", [False, True], ids=["this-computer", "phone"])
def test_typed_text_is_saved_as_the_persons_request_and_the_planner_gets_its_id(flow, on_a_phone):  # noqa: F811
    request, run = ask(flow, f"  {WISH}\nand its history ", **(phone(flow) if on_a_phone else {}))
    request = listed(flow)[0]
    assert request["text"] == f"{WISH}\nand its history" and request["taken_at"]
    assert request["author"] == flow.c.app.state.actor
    assert flow.sql("SELECT taken_run FROM feedback_note") == [{"taken_run": run["id"]}]
    prompt = prompts(flow)[0]
    assert WISH in prompt and f"Source: note {request['id']}" in prompt and notes.WINS in prompt


def test_a_ticked_note_and_the_typed_text_each_have_their_own_id(flow):  # noqa: F811
    ticked = flow.ok(write(flow, "show prices with VAT"), 201)["id"]
    request, _ = ask(flow, note_ids=[ticked])
    assert len(listed(flow)) == 2 and request["id"] != ticked
    assert f"- note {ticked}: show prices with VAT" in prompts(flow)[0]
    assert f"Source: note {request['id']}" in prompts(flow)[0]


def test_a_start_that_fails_saves_no_request(flow):  # noqa: F811
    with flow.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET current_phase = 'design' WHERE id = 'demo'")
        c.commit()
    assert plan(flow, note=WISH).status_code == 409
    assert listed(flow) == []


def test_a_start_without_words_saves_nothing(flow):  # noqa: F811
    ask(flow, "   ")
    assert listed(flow) == [] and "Source: note" not in prompts(flow)[0]


def test_a_later_planner_start_lists_the_earlier_requests(flow):  # noqa: F811
    first, second = saved(flow, 2)
    flow.c.portal.call(flow.c.app.state.flow.start_planning, "demo")
    flow.until(lambda: prompts(flow), "the planner's prompt")
    prompt = prompts(flow)[0]
    assert prompt.index(f"note {second}") < prompt.index(f"note {first}") and notes.WINS in prompt


# only a person ------------------------------------------------------------------------------------

def test_a_call_that_is_not_from_a_page_plans_but_is_no_request_of_the_person(flow):  # noqa: F811
    ask(flow, headers={})
    assert WISH in prompts(flow)[0] and "Source: note" not in prompts(flow)[0]
    assert listed(flow) == [] and WISH not in digest_of(flow)


def test_ticked_notes_with_typed_text_from_outside_the_page_start_and_save_nothing(flow):  # noqa: F811
    nid = note(flow, "ticked")
    r = plan(flow, {}, note=WISH, note_ids=[nid])
    assert r.status_code == 403 and r.json()["error"]["code"] == "FOREIGN_ORIGIN"
    assert state(flow) == {"ticked": False} and not prompts(flow)


@pytest.mark.parametrize("wrong", [{"origin": "http://evil.example"}, {"sec-fetch-site": "cross-site"}],
                         ids=["foreign-origin", "cross-site"])
def test_another_web_page_starts_and_saves_nothing(flow, wrong):  # noqa: F811
    assert plan(flow, {**UI, **wrong}, note=WISH).status_code == 403
    assert listed(flow) == [] and not prompts(flow)


def test_a_planner_start_by_moshpit_or_an_agent_is_no_request_of_the_person(flow):  # noqa: F811
    flow.c.portal.call(flow.c.app.state.flow.start_planning, "demo", WISH)
    flow.until(lambda: prompts(flow), "the planner's prompt")
    assert listed(flow) == [] and "Source: note" not in prompts(flow)[0]


def test_no_agent_tool_writes_a_request(mc):  # noqa: F811
    _, outer = mc
    roles = ["lead", "planner", "advisor", "analyst", "architect", "designer", "backend-dev", "reviewer", "fetcher"]
    inside = {t.name for role in roles for t in build_tools(None, role == "lead", role)}
    outside = {t["name"] for t in outer.raw("tools/list").json()["result"]["tools"]}
    assert "moshpit_plan_write" in inside and outside
    assert not [t for t in inside | outside if "note" in t or "request" in t or "planning" in t]


# read by the lead -----------------------------------------------------------------------------------

def test_the_lead_reads_the_request_in_the_digest_and_with_each_gate(flow):  # noqa: F811
    assert not marked(digest_of(flow))
    flow.ok(write(flow, "an open note"), 201)
    request, _ = ask(flow, f"{WISH} {PERSON_MARK}")
    for text in (digest_of(flow), gate_message(flow)):
        [line] = marked(text)
        assert f"note {request['id']} " in line and WISH in line and request["taken_at"] in line
        assert line.count(PERSON_MARK) == 1 and notes.WINS in text and "an open note" not in text


@pytest.mark.parametrize("change", ["deleted_at = created_at", "taken_at = NULL"], ids=["deleted", "put-back"])
def test_a_deleted_or_open_note_is_no_request(flow, change):  # noqa: F811
    saved(flow, 1)
    assert marked(digest_of(flow))
    with flow.c.app.state.flow.conn() as c:
        c.execute(f"UPDATE feedback_note SET {change}")
        c.commit()
    assert not marked(digest_of(flow))


def test_another_projects_request_is_not_shown(flow):  # noqa: F811
    saved(flow, 1)
    with flow.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('other', 'u-o', 'Other', '/x', '2026-01-01')")
        c.execute("UPDATE feedback_note SET project_id = 'other'")
        c.commit()
    assert not marked(digest_of(flow))


def test_the_newest_request_is_whole_and_the_rest_are_cut_and_counted(flow):  # noqa: F811
    saved(flow, digest.ASKED_LIMIT + 2, "word " * 1500 + "LASTPOINT")
    for text in (digest_of(flow), gate_message(flow)):
        lines = marked(text)
        assert len(lines) == digest.ASKED_LIMIT and "LASTPOINT" in lines[0]
        assert all("(cut)" in line and len(line) < 1100 for line in lines[1:])
        assert "2 older requests" in text


# wins over the lead's own older answer ----------------------------------------------------------------

def answered(f, by):
    app = f.c.app.state.flow
    with app.conn() as c:
        po.add(c, app.project(c, "demo"), Q, "No, out of scope", by=by)
        c.commit()


def asked_again(f):
    return f.c.app.state.flow.ask_po("demo", "A-04", "A-04.1", None, "planner", Q, "", [], None, False, "scope")


def moment(minutes):
    return (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def test_an_older_answer_of_the_lead_alone_is_not_given_again_after_a_request(flow):  # noqa: F811
    answered(flow, "lead (autonomous)")
    assert asked_again(flow)["known"]["answer"] == "No, out of scope"
    saved(flow, 1, at=moment(5))
    assert "known" not in asked_again(flow)


@pytest.mark.parametrize("by, minutes", [("human", 5), ("lead (autonomous)", -5)], ids=["the-persons-answer", "a-newer-answer"])
def test_the_persons_answer_and_a_newer_answer_of_the_lead_still_hold(flow, by, minutes):  # noqa: F811
    saved(flow, 1, at=moment(minutes))
    answered(flow, by)
    assert asked_again(flow)["known"]["answer"] == "No, out of scope"


def live(f):
    """The answers in force: (who answered, answer), newest first, as each start prompt lists them."""
    block = po.prompt_block(f.repo)
    return [(d["lead"], d["answer"]) for d in po.list_decisions(f.repo) if f"- {d['id']} (" in block]


@pytest.mark.parametrize("old", [1, 2], ids=["one-old-answer", "two-old-answers"])
def test_a_new_answer_to_the_question_replaces_the_old_ones_of_the_lead(flow, old):  # noqa: F811
    for _ in range(old):
        answered(flow, "lead (autonomous)")
    saved(flow, 1, at=moment(5))
    aid = asked_again(flow)["approval"]["id"]
    flow.ok(flow.decide(aid, "answer", answer="Yes, in scope"))
    assert live(flow) == [(False, "Yes, in scope")]
    assert {d["replaced_by"] for d in po.list_decisions(flow.repo)[1:]} == {po.list_decisions(flow.repo)[0]["id"]}


def test_a_new_answer_leaves_every_other_decision_as_it_is(flow):  # noqa: F811
    aid = asked_again(flow)["approval"]["id"]
    app = flow.c.app.state.flow
    with app.conn() as c:  # all said while the question is open
        p = app.project(c, "demo")
        lead = "lead (autonomous)"
        po.add(c, p, "Is a phone app in scope?", "No phone app", by=lead)
        po.add(c, p, Q, "Turned down", kind="proposal rejected", by=lead)
        changed = po.add(c, p, Q, "No", by=lead)["id"]
        own = po.add(c, p, Q, "Not now", by="human", replaces=changed)["id"]
        c.commit()
    flow.ok(flow.decide(aid, "answer", answer="Yes, in scope"))
    assert live(flow) == [(False, "Yes, in scope"), (False, "Not now"), (True, "Turned down"), (True, "No phone app")]
    assert po.get(flow.repo, changed)["replaced_by"] == own


# a source for the brief ---------------------------------------------------------------------------------

def amend(f, source):
    return f.c.portal.call(f.c.app.state.flow.brief_amend, "demo", "A-01", source, "scope", "A web page too.")


def test_the_lead_may_change_the_brief_for_a_request(flow):  # noqa: F811
    [nid] = saved(flow, 1)
    assert nid in amend(flow, nid)
    assert discovery.read_sections(flow.repo, "brief")["scope"] == "A web page too."
    row = flow.sql("SELECT object_type, object_id FROM audit_event WHERE action = 'amended brief'")
    assert row == [{"object_type": "feedback_note", "object_id": nid}]


def test_an_open_note_is_no_source_for_the_brief(flow):  # noqa: F811
    nid = flow.ok(write(flow, "maybe a web page"), 201)["id"]
    with pytest.raises(GateError):
        amend(flow, nid)
