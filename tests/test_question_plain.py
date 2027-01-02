"""A question a person can understand: the plain fields (question, why, options, option_effects, recommendation)
that moshpit_escalate and the direct asks carry, the person route that requires them, and the texts that name them.
One test per row of the task's 24-case table."""
import asyncio
from pathlib import Path

import pytest

from moshpit import db
from moshpit.digest import LEAD_INTRO, approval_message
from moshpit.events import EventBus
from moshpit.gates import approvals, questions, routing
from moshpit.gates.client import EngineGate
from moshpit.gates.errors import GateError
from moshpit.gates.questions import QuestionError, check_plain
from moshpit.runs.manager import RULES_FOOTER
from moshpit.sync import sync_project
from moshpit.template import write_template
from moshpit.workers.base import Decision
from moshpit.workers.mcp import build_tools
from tests.fakes import init_msg, result_msg
from tests.run_env import Env
from tests.test_approvals import LEAD, set_rules

DEV = "A-05"
AGENT_Q = "Acceptance tests R-2 and R-4 assert the exact old usage line, but R-7 requires `search WORD`."
PLAIN_Q = "May we change the app's help text? It should now also list the new search command."
PLAIN_WHY = "About 20 older tests check the old text word for word, so they must change too."
PLAIN_REC = "Yes, list search in the help"
PLAIN_OPTS = [PLAIN_REC, "No, leave the help as it is"]
PLAIN_EFFECTS = ["The crew changes that one line in the tests.", "Search works, but the help does not mention it."]
PLAIN4 = {"question": PLAIN_Q, "why": PLAIN_WHY, "options": PLAIN_OPTS, "option_effects": PLAIN_EFFECTS}
PLAIN = {**PLAIN4, "recommendation": PLAIN_REC}
ASK_PAYLOAD = {"question": AGENT_Q, "options": ["rewrite the tests", "leave them as they are"],
               "recommendation": "rewrite the tests", "kind": "how"}

RULE_TEXT = "A person who has not read the code or the plan reads this question"
OWN_WORDS = "write it again in your own words"
PERSON_RULE = "a question a person decides"


@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    return "demo"


def autonomous(conn, pid):
    set_rules(conn, pid, ("stuck", "human", None, None), ("question", "human", None, None), autonomy="autonomous")


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    """The run manager with the fake gate: a test reads the action the tool handed to the gate."""
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


@pytest.fixture
def engine(tmp_path, repo, monkeypatch):
    """The run manager with the real gate engine: an escalation reaches the approval rows."""
    e = Env(tmp_path, repo, monkeypatch)
    e.mgr.gate = EngineGate(e.db_path, e.bus)
    yield e
    e.close()


def crew_question(conn, pid, gate="stuck", payload=None):
    """raise_gate does not commit: the run manager reads the approval on its own connection."""
    payload = ASK_PAYLOAD if payload is None else payload
    a = approvals.raise_gate(conn, EventBus(), pid, gate, "Q", agent_id=DEV, role="backend-dev",
                             payload=payload).approval
    conn.commit()
    return a


# the plain fields ------------------------------------------------------------------------------

def without(name):
    return {k: v for k, v in PLAIN4.items() if k != name}


def with_(name, value):
    return {**PLAIN4, name: value}


def test_check_plain_accepts_the_four_fields_and_the_recommendation():
    assert check_plain(PLAIN4, PLAIN_REC) == PLAIN


def test_check_plain_accepts_texts_at_the_limits():
    fields = {"question": "q" * 300, "why": "w" * 300, "options": ["o" * 100, "b", "c", "d"],
              "option_effects": ["e" * 300, "f", "g", "h"]}
    assert check_plain(fields, "d") == {**fields, "recommendation": "d"}


BAD_PLAIN = [
    ("the plain fields are not an object", ["question"], PLAIN_REC, "the plain fields are not an object"),
    ("question missing", without("question"), PLAIN_REC, "question is missing"),
    ("question not a string", with_("question", 7), PLAIN_REC, "question is not a string"),
    ("question blank", with_("question", "   "), PLAIN_REC, "question is empty"),
    ("question over the limit", with_("question", "q" * 301), PLAIN_REC, "question is over 300 characters"),
    ("why missing", without("why"), PLAIN_REC, "why is missing"),
    ("why not a string", with_("why", 7), PLAIN_REC, "why is not a string"),
    ("why blank", with_("why", ""), PLAIN_REC, "why is empty"),
    ("why over the limit", with_("why", "w" * 301), PLAIN_REC, "why is over 300 characters"),
    ("options missing", without("options"), PLAIN_REC, "options is missing"),
    ("options not a list", with_("options", PLAIN_OPTS[0]), PLAIN_REC, "options is not a list"),
    ("one option", with_("options", [PLAIN_OPTS[0]]), PLAIN_REC, "options has fewer than 2 entries"),
    ("five options", with_("options", ["a", "b", "c", "d", "e"]), PLAIN_REC, "options has more than 4 entries"),
    ("an option is not a string", with_("options", [PLAIN_OPTS[0], 5]), PLAIN_REC, "options entry 2 is not a string"),
    ("an option is blank", with_("options", [PLAIN_OPTS[0], "  "]), PLAIN_REC, "options entry 2 is empty"),
    ("an option is over the limit", with_("options", [PLAIN_OPTS[0], "o" * 101]), PLAIN_REC,
     "options entry 2 is over 100 characters"),
    ("option_effects missing", without("option_effects"), PLAIN_REC, "option_effects is missing"),
    ("option_effects not a list", with_("option_effects", PLAIN_EFFECTS[0]), PLAIN_REC, "option_effects is not a list"),
    ("option_effects count differs", with_("option_effects", [PLAIN_EFFECTS[0]]), PLAIN_REC,
     "option_effects does not match options"),
    ("an effect is not a string", with_("option_effects", [PLAIN_EFFECTS[0], 5]), PLAIN_REC,
     "option_effects entry 2 is not a string"),
    ("an effect is blank", with_("option_effects", [PLAIN_EFFECTS[0], "  "]), PLAIN_REC, "option_effects entry 2 is empty"),
    ("an effect is over the limit", with_("option_effects", [PLAIN_EFFECTS[0], "e" * 301]), PLAIN_REC,
     "option_effects entry 2 is over 300 characters"),
    ("no recommendation", PLAIN4, None, "recommendation is missing"),
    ("the recommendation is not a string", PLAIN4, 7, "recommendation is not one of the options"),
    ("the recommendation is not an option", PLAIN4, "something else", "recommendation is not one of the options"),
]


@pytest.mark.parametrize("name, fields, rec, expected", BAD_PLAIN, ids=[row[0] for row in BAD_PLAIN])
def test_a_bad_plain_question_is_refused_by_name(name, fields, rec, expected):
    with pytest.raises(QuestionError) as err:
        check_plain(fields, rec)
    assert expected in str(err.value)


def test_a_refusal_never_repeats_the_text_it_was_given():
    marker = "MK-ECHO-9f3"
    fields = {**PLAIN4, "question": f"{marker} {PLAIN_Q}", "why": f"{marker} {PLAIN_WHY}",
              "options": [f"{marker} {PLAIN_OPTS[0]}", PLAIN_OPTS[1]],
              "option_effects": [PLAIN_EFFECTS[0]]}  # one effect for two options
    with pytest.raises(QuestionError) as err:
        check_plain(fields, f"{marker} {PLAIN_REC}")
    assert "option_effects does not match options" in str(err.value)
    assert marker not in str(err.value)


# the person route ------------------------------------------------------------------------------

def goes(conn, pid, kind="how", role="backend-dev", autonomy="autonomous"):
    return routing.goes_to_person(conn, pid, kind=kind, role=role, lead_role="lead", autonomy=autonomy)


def test_a_how_question_in_an_autonomous_project_goes_to_the_lead_seat(conn, pid):
    assert goes(conn, pid) is False


PERSON_ROWS = [
    ("crowd control decides every gate", "supervised", "how", "backend-dev", True),
    ("a kind only a person decides", "autonomous", "outward", "backend-dev", True),
    ("legal is a kind only a person decides", "autonomous", "legal", "backend-dev", True),
    ("no kind at all", "autonomous", None, "backend-dev", True),
    ("an unknown kind", "autonomous", "maybe", "backend-dev", True),
    ("the lead's own question", "autonomous", "how", "lead", True),
]


@pytest.mark.parametrize("name, autonomy, kind, role, expected", PERSON_ROWS,
                         ids=[row[0] for row in PERSON_ROWS])
def test_a_question_that_goes_straight_to_a_person(name, conn, pid, autonomy, kind, role, expected):
    assert goes(conn, pid, kind=kind, role=role, autonomy=autonomy) is expected


def test_a_question_goes_to_the_person_when_no_agent_holds_the_lead_seat(conn, pid):
    conn.execute("UPDATE agent SET def_status = 'retired' WHERE project_id = ? AND role_id = "
                 "(SELECT lead_role FROM project WHERE id = ?)", (pid, pid))
    conn.commit()
    assert goes(conn, pid) is True


# a batch question carries option_effects (row 17) ----------------------------------------------

def batch_item(**extra):
    raw = {"question": "Which index should the search use?", "why": "It decides the speed.",
           "suggested_answer": "btree", "kind": "how"}
    raw.update(extra)
    return questions.check_batch([raw])[0]


def test_a_batch_item_carries_option_effects(conn, pid):
    item = batch_item(options=["btree", "hash"], option_effects=["Searches get faster.", "Hash needs no order."])
    a = questions.raise_batch(conn, EventBus(), pid, [item], role="backend-dev", agent_id=DEV,
                              run_id=None, task_id=None)[0]
    assert a["payload"]["option_effects"] == ["Searches get faster.", "Hash needs no order."]
    assert a["payload"]["question"] == "Which index should the search use?"


def test_a_batch_item_without_option_effects_is_still_accepted(conn, pid):
    a = questions.raise_batch(conn, EventBus(), pid, [batch_item()], role="backend-dev", agent_id=DEV,
                              run_id=None, task_id=None)[0]
    assert "option_effects" not in a["payload"]


def test_option_effects_of_a_batch_item_must_match_its_options(conn, pid):
    with pytest.raises(QuestionError, match=r"question 1: option_effects does not match options"):
        batch_item(options=["btree", "hash"], option_effects=["one effect"])


def test_an_option_effect_of_a_batch_item_is_checked_like_the_rest(conn, pid):
    with pytest.raises(QuestionError, match=r"question 1: option_effects entry 2 is over 300 characters"):
        batch_item(options=["btree", "hash"], option_effects=["short", "e" * 301])


# the stored approval ------------------------------------------------------------------------------

def test_escalating_a_question_stores_the_plain_fields_and_keeps_the_agents_own(conn, pid):
    autonomous(conn, pid)
    a = crew_question(conn, pid)
    approvals.escalate(conn, EventBus(), pid, a["id"], decider_id=LEAD, note=PLAIN_REC, plain=PLAIN)
    row = approvals.get(conn, pid, a["id"])
    assert row["mode"] == "human" and row["escalated"] == 1 and row["status"] == "open"
    assert row["decision_note"] == PLAIN_REC
    assert row["payload"]["plain"] == PLAIN
    assert row["payload"]["question"] == AGENT_Q
    assert row["payload"]["options"] == ASK_PAYLOAD["options"]
    assert row["payload"]["recommendation"] == ASK_PAYLOAD["recommendation"]


def test_a_po_question_stores_the_plain_fields_too(conn, pid):
    autonomous(conn, pid)
    a = crew_question(conn, pid, gate="question",
                      payload={"question": AGENT_Q, "context": "", "options": ASK_PAYLOAD["options"],
                               "recommendation": PLAIN_REC, "blocking": True, "kind": "how"})
    approvals.escalate(conn, EventBus(), pid, a["id"], decider_id=LEAD, note=PLAIN_REC, plain=PLAIN)
    assert approvals.get(conn, pid, a["id"])["payload"]["plain"] == PLAIN


def test_a_second_escalation_is_refused_and_the_first_plain_is_kept(conn, pid):
    autonomous(conn, pid)
    a = crew_question(conn, pid)
    approvals.escalate(conn, EventBus(), pid, a["id"], decider_id=LEAD, note=PLAIN_REC, plain=PLAIN)
    with pytest.raises(GateError):
        approvals.escalate(conn, EventBus(), pid, a["id"], decider_id=LEAD, note="a second thought",
                           plain={**PLAIN4, "question": "changed"})
    row = approvals.get(conn, pid, a["id"])
    assert row["payload"]["plain"] == PLAIN and row["decision_note"] == PLAIN_REC


def test_the_plain_fields_survive_a_new_connection(conn, pid):
    autonomous(conn, pid)
    a = crew_question(conn, pid)
    approvals.escalate(conn, EventBus(), pid, a["id"], decider_id=LEAD, note=PLAIN_REC, plain=PLAIN)
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    fresh = db.connect(path)
    try:
        assert approvals.get(fresh, pid, a["id"])["payload"]["plain"] == PLAIN
    finally:
        fresh.close()


def test_a_run_the_lead_ended_keeps_the_agents_own_text(conn, pid):
    """Row 14: moshpit escalates by itself. The agent's text and the reason stay, no plain fields are added."""
    autonomous(conn, pid)
    a = crew_question(conn, pid)
    assert approvals.escalate_unanswered(conn, EventBus(), pid, a["id"], "the lead ended without an answer")
    p = approvals.get(conn, pid, a["id"])["payload"]
    assert p["question"] == AGENT_Q and p["human_reason"] == "the lead ended without an answer"
    assert "plain" not in p


# the tool the lead calls -----------------------------------------------------------------------------

def tools_of(client):
    return client.options.mcp_servers["moshpit"]["tools"]


def lead_escalates(env, aid, recommendation=PLAIN_REC, **fields):
    """Run a lead session whose model calls moshpit_escalate for `aid` with `fields`; return the handler's reply."""
    out: list = []

    async def behavior(client, text):
        yield init_msg()
        tools = {t.name: t for t in build_tools(tools_of(client), lead=True)}
        out.append(await tools["moshpit_escalate"].handler(
            {"approval_id": aid, "recommendation": recommendation, **fields}))
        yield result_msg()

    env.sdk.behavior = behavior

    async def go():
        await env.mgr.start_run("demo", "A-01", env.task())
        await env.until(lambda: out, what="the lead escalated")
        return out[0]

    return asyncio.run(go())


def test_the_lead_escalates_a_crew_question_with_all_fields(engine):
    autonomous(engine.conn, "demo")
    a = crew_question(engine.conn, "demo")
    said = lead_escalates(engine, a["id"], PLAIN_REC, question=PLAIN_Q, why=PLAIN_WHY, options=PLAIN_OPTS,
                          option_effects=PLAIN_EFFECTS)
    assert "is_error" not in said
    row = approvals.get(engine.conn, "demo", a["id"])
    assert row["mode"] == "human" and row["escalated"] == 1
    assert row["payload"]["plain"] == PLAIN
    assert row["payload"]["question"] == AGENT_Q


def test_the_lead_escalates_a_po_question_with_all_fields(engine):
    autonomous(engine.conn, "demo")
    a = crew_question(engine.conn, "demo", gate="question",
                      payload={"question": AGENT_Q, "context": "", "options": ASK_PAYLOAD["options"],
                               "recommendation": PLAIN_REC, "blocking": True, "kind": "how"})
    said = lead_escalates(engine, a["id"], PLAIN_REC, question=PLAIN_Q, why=PLAIN_WHY, options=PLAIN_OPTS,
                          option_effects=PLAIN_EFFECTS)
    assert "is_error" not in said
    row = approvals.get(engine.conn, "demo", a["id"])
    assert row["mode"] == "human" and row["escalated"] == 1
    assert row["payload"]["plain"] == PLAIN


PLAIN4_KEYS = {"question": PLAIN_Q, "why": PLAIN_WHY, "options": PLAIN_OPTS, "option_effects": PLAIN_EFFECTS}

BAD_ESCALATE = [
    ("nothing but the recommendation", {}, "question is missing"),
    ("the why is missing", {"question": PLAIN_Q, "options": PLAIN_OPTS, "option_effects": PLAIN_EFFECTS},
     "why is missing"),
    ("the effects are missing", {"question": PLAIN_Q, "why": PLAIN_WHY, "options": PLAIN_OPTS},
     "option_effects is missing"),
    ("the question is over the limit", {"question": "q" * 301, "why": PLAIN_WHY, "options": PLAIN_OPTS,
                                        "option_effects": PLAIN_EFFECTS}, "question is over 300 characters"),
    ("the recommendation is not an option", PLAIN4_KEYS, "recommendation is not one of the options"),
]


@pytest.mark.parametrize("name, fields, expected", BAD_ESCALATE, ids=[row[0] for row in BAD_ESCALATE])
def test_a_question_the_lead_escalates_badly_is_refused_and_stays_with_the_lead(engine, name, fields, expected):
    autonomous(engine.conn, "demo")
    a = crew_question(engine.conn, "demo")
    if name == "the recommendation is not an option":
        said = lead_escalates(engine, a["id"], "something else", **fields)
    else:
        said = lead_escalates(engine, a["id"], PLAIN_REC, **fields)
    text = said["content"][0]["text"]
    assert expected in text
    assert "is_error" not in said  # a plain message saying what is missing, not a crashed session
    row = approvals.get(engine.conn, "demo", a["id"])
    assert row["mode"] == "lead" and row["escalated"] == 0 and "plain" not in row["payload"]


def test_an_approval_that_is_not_a_question_escalates_with_the_recommendation_alone(engine):
    """Row 7: a gave-up run. The lead's plain fields are kept, so the card can show them."""
    set_rules(engine.conn, "demo", ("stuck", "lead", None, None), ("question", "lead", None, None),
              autonomy="autonomous")
    a = crew_question(engine.conn, "demo", payload={"reason": "ended without done", "last_message": "I cannot."})
    said = lead_escalates(engine, a["id"], PLAIN_REC, question=PLAIN_Q, why=PLAIN_WHY, options=PLAIN_OPTS,
                          option_effects=PLAIN_EFFECTS)
    assert "is_error" not in said
    row = approvals.get(engine.conn, "demo", a["id"])
    assert row["mode"] == "human" and row["escalated"] == 1
    assert row["payload"]["plain"] == PLAIN
    assert row["decision_note"] == PLAIN_REC


def test_an_unknown_approval_is_reported_by_the_gate_and_stores_nothing(engine):
    """The plain-field check must not crash on a row that does not exist: the gate reports the unknown id."""
    said = lead_escalates(engine, "A-99", PLAIN_REC, question=PLAIN_Q, why=PLAIN_WHY, options=PLAIN_OPTS,
                          option_effects=PLAIN_EFFECTS)
    assert "is_error" in said
    assert "not found" in said["content"][0]["text"]
    assert engine.conn.execute("SELECT COUNT(*) FROM approval WHERE project_id = 'demo'").fetchone()[0] == 0


# the texts ------------------------------------------------------------------------------------------

def test_the_tool_schemas_and_descriptions_name_the_fields_and_the_rule():
    lead = {t.name: t for t in build_tools(None, True, "lead")}
    crew = {t.name: t for t in build_tools(None, False, "backend-dev")}
    for name in ("moshpit_ask", "moshpit_ask_po", "moshpit_ask_batch"):
        assert RULE_TEXT in crew[name].description
    for name in ("moshpit_ask", "moshpit_ask_po"):  # the two single asks carry why and the effects themselves
        assert "why" in crew[name].input_schema["properties"]
        assert "option_effects" in crew[name].input_schema["properties"]
    item = crew["moshpit_ask_batch"].input_schema["properties"]["questions"]["items"]["properties"]
    assert "option_effects" in item  # a batch item carries them per question; why is already required there
    assert RULE_TEXT in lead["moshpit_escalate"].description
    assert OWN_WORDS in lead["moshpit_escalate"].description
    for field in ("question", "why", "options", "option_effects"):
        assert field in lead["moshpit_escalate"].input_schema["properties"]
    assert RULE_TEXT in RULES_FOOTER


def test_the_tool_texts_say_when_the_plain_fields_are_required():
    """The schema must not present `why` or `option_effects` as optional: a question a person decides is refused
    without them (gates.questions.check_ask, needs_effects). One row per tool whose fields carry descriptions."""
    crew = {t.name: t for t in build_tools(None, False, "backend-dev")}
    lead = {t.name: t for t in build_tools(None, True, "lead")}
    rows = [("ask", crew["moshpit_ask"].input_schema["properties"]),
            ("ask_po", crew["moshpit_ask_po"].input_schema["properties"]),
            ("escalate", lead["moshpit_escalate"].input_schema["properties"])]
    for name, props in rows:
        assert f"Required for {PERSON_RULE}." in props["why"]["description"], name
        assert f"Required for {PERSON_RULE} that lists options." in props["option_effects"]["description"], name
    text = crew["moshpit_ask_batch"].description  # a batch item has no field descriptions: the tool text says it
    assert f"(required for {PERSON_RULE} that lists options" in text
    assert "option_effects (optional" not in text


def test_the_lead_role_text_and_the_digest_carry_the_rule():
    role_text = (Path(__file__).resolve().parent.parent
                 / "src/moshpit/template/default/roles/lead.md").read_text()
    assert OWN_WORDS in role_text
    assert "option_effects" in LEAD_INTRO


def test_the_message_to_the_lead_names_the_new_fields(conn, pid):
    autonomous(conn, pid)
    a = crew_question(conn, pid)
    msg = approval_message(conn, pid, a["id"])
    assert msg.startswith("Crew question waiting for you")
    assert f"moshpit_answer({a['id']}" in msg and "moshpit_escalate" in msg
    assert "option_effects" in msg


# a question asked straight to a person -----------------------------------------------------------------

def agent_call(env, tool, question=AGENT_Q, kind="legal", **fields):
    """Run a crew session whose model calls one of the ask tools; return the reply the tool gives."""

    async def behavior(client, text):
        yield init_msg()
        tools = tools_of(client)
        if tool == "ask":
            out.append(await tools.ask(question, PLAIN_OPTS, PLAIN_REC, kind, **fields))
        else:
            out.append(await tools.ask_po(question, "", PLAIN_OPTS, PLAIN_REC, False, kind, **fields))
        yield result_msg()

    out: list = []
    env.sdk.behavior = behavior

    async def go():
        await env.mgr.start_run("demo", DEV, env.task())
        await env.until(lambda: out, what="the agent asked")
        return out[0]

    return asyncio.run(go())


def test_a_direct_ask_carries_why_and_the_effects_to_the_card(env):
    env.gate.decisions = {"stuck": Decision(True, updated_input={"answer": PLAIN_REC})}
    agent_call(env, "ask", why=PLAIN_WHY, option_effects=PLAIN_EFFECTS)
    action = env.gate.calls[0][2]
    assert action["question"] == AGENT_Q and action["kind"] == "legal"
    assert action["why"] == PLAIN_WHY and action["option_effects"] == PLAIN_EFFECTS


def test_the_person_picks_an_option_and_the_waiting_agent_gets_that_option(env):
    """Row 9: the answer is the option text, as today."""
    env.gate.decisions = {"stuck": Decision(True, updated_input={"answer": PLAIN_OPTS[1]})}
    assert agent_call(env, "ask", why=PLAIN_WHY, option_effects=PLAIN_EFFECTS) == PLAIN_OPTS[1]


def test_an_answer_that_arrives_after_the_ask_timed_out_quotes_the_agents_own_question(env):
    """Row 10: the late message names the agent's question and the answer, not the plain fields."""
    env.mgr.ask_wait_s = 0.05
    sent: list = []

    async def deliver(pid, run_id, text, **kw):
        sent.append((run_id, text))
        return True

    env.mgr.deliver = deliver

    async def behavior(client, text):
        yield init_msg()
        await tools_of(client).ask(AGENT_Q, PLAIN_OPTS, PLAIN_REC, "legal", why=PLAIN_WHY,
                                   option_effects=PLAIN_EFFECTS)
        env.gate.hold.set()
        await env.until(lambda: sent, what="the answer was sent as a message")
        yield result_msg()

    env.sdk.behavior = behavior
    env.gate.hold = asyncio.Event()
    env.gate.decisions = {"stuck": Decision(True, updated_input={"answer": PLAIN_REC})}

    async def go():
        await env.mgr.start_run("demo", DEV, env.task())
        await env.until(lambda: sent)

    asyncio.run(go())
    assert sent == [(f"{DEV}.1", f'Answer to your question "{AGENT_Q}": {PLAIN_REC}')]


EFFECTS_ROWS = [
    ("no options", PLAIN_WHY, None, [], True, ""),
    ("options that are not a list", PLAIN_WHY, None, "btree", True, ""),
    ("options and no effects", PLAIN_WHY, None, PLAIN_OPTS, True, "option_effects is missing"),
    ("a seat decides", PLAIN_WHY, None, PLAIN_OPTS, False, ""),
    ("effects a seat does not need", PLAIN_WHY, PLAIN_EFFECTS, PLAIN_OPTS, False, ""),
    ("effects of a question with no options", PLAIN_WHY, PLAIN_EFFECTS, [], True, "option_effects does not match options"),
]


@pytest.mark.parametrize("name, why, effects, options, to_person, expected", EFFECTS_ROWS,
                         ids=[row[0] for row in EFFECTS_ROWS])
def test_effects_are_required_only_when_a_person_reads_a_list_of_options(name, why, effects, options, to_person,
                                                                        expected):
    """The rule behind `and listed` in check_ask: an effect describes an option, so a question with no options has
    nothing to describe and is not refused for missing effects. A question a person decides is refused with them."""
    assert questions.check_ask(why, effects, options, to_person=to_person) == expected


BAD_ASK = [
    ("ask", {}, "why is missing"),
    ("ask", {"why": PLAIN_WHY}, "option_effects is missing"),
    ("ask", {"why": PLAIN_WHY, "option_effects": [PLAIN_EFFECTS[0]]}, "option_effects does not match options"),
    ("ask", {"why": "w" * 301, "option_effects": PLAIN_EFFECTS}, "why is over 300 characters"),
    ("ask_po", {}, "why is missing"),
    ("ask_po", {"why": PLAIN_WHY}, "option_effects is missing"),
]


@pytest.mark.parametrize("tool, fields, expected", BAD_ASK,
                         ids=[f"{row[0]}: {row[2]}" for row in BAD_ASK])
def test_a_question_that_goes_straight_to_a_person_is_refused_without_its_fields(env, tool, fields, expected):
    """The lead's rule: a question a person decides carries why and what each option does, or moshpit refuses it."""
    env.gate.decisions = {"stuck": Decision(True, updated_input={"answer": PLAIN_REC})}
    reply = agent_call(env, tool, kind="legal", **fields)
    assert expected in reply
    assert AGENT_Q not in reply
    assert env.gate.calls == []  # nothing was written: the agent may send it again


def test_a_refused_direct_ask_does_not_repeat_the_text_it_was_given(env):
    reply = agent_call(env, "ask", why="MK-ECHO-9f3 " + PLAIN_WHY, option_effects=[PLAIN_EFFECTS[0]])
    assert "option_effects does not match options" in reply
    assert "MK-ECHO" not in reply


def test_a_question_that_goes_to_the_lead_seat_keeps_the_fields_optional(env):
    """Autonomous, kind how, a lead seat: the lead decides, so why and the effects stay optional."""
    set_rules(env.conn, "demo", ("stuck", "lead", None, None), ("question", "lead", None, None),
              autonomy="autonomous")
    env.gate.decisions = {"stuck": Decision(True, updated_input={"answer": PLAIN_REC})}
    assert agent_call(env, "ask", kind="how") == PLAIN_REC


# a batch of questions ---------------------------------------------------------------------------------

BATCH_PERSONAL = {"question": "Which index should the search use?", "why": "It decides the speed.",
                  "suggested_answer": "btree", "kind": "legal", "options": ["btree", "hash"]}
BATCH_COMPLETE = {"question": "Which search word does the help list?", "why": "The help still names the old one.",
                  "suggested_answer": PLAIN_REC, "kind": "legal", "options": PLAIN_OPTS,
                  "option_effects": PLAIN_EFFECTS}


def agent_batch(env, items):
    """Run a crew session whose model calls moshpit_ask_batch with `items`; return the reply the tool gives."""
    out: list = []

    async def behavior(client, text):
        yield init_msg()
        out.append(await tools_of(client).ask_batch(items))
        yield result_msg()

    env.sdk.behavior = behavior

    async def go():
        await env.mgr.start_run("demo", DEV, env.task())
        await env.until(lambda: out, what="the agent asked in a batch")
        return out[0]

    return asyncio.run(go())


def test_a_batch_item_that_goes_to_a_person_is_handed_back_without_its_effects(env):
    """The rule of a direct ask in a batch: an item a person decides with options but without effects is not filed.
    It goes back by number, as a missing kind does, and the reply names the field to add."""
    reply = agent_batch(env, [BATCH_PERSONAL, BATCH_COMPLETE])
    assert "question 1" in reply, "the item is not handed back by number"
    assert "option_effects" in reply, "the reply does not name the field the item is missing"
    assert BATCH_PERSONAL["question"] not in reply
    filed = approvals.list_approvals(env.conn, "demo", "open")
    assert [a["payload"]["question"] for a in filed] == [BATCH_COMPLETE["question"]]
    assert filed[0]["payload"]["option_effects"] == PLAIN_EFFECTS


def test_a_batch_item_that_an_agent_seat_decides_keeps_its_effects_optional(env):
    """The rule follows the route: an item of kind how is decided by an agent seat, so its effects stay optional there
    too and it is filed without them."""
    set_rules(env.conn, "demo", ("stuck", "lead", None, None), ("question", "lead", None, None),
              autonomy="autonomous")
    reply = agent_batch(env, [{**BATCH_PERSONAL, "kind": "how"}])
    assert "Not filed" not in reply and "Q-1" in reply, reply


def test_a_batch_item_that_goes_to_a_person_with_no_options_is_filed(env):
    """An effect describes an option: this item goes to a person, but it lists no options, so there is nothing for
    an effect to describe and the call is not held back."""
    reply = agent_batch(env, [{"question": "Which index should the search use?", "why": "It decides the speed.",
                               "suggested_answer": "btree", "kind": "legal"}])
    assert "Not filed" not in reply and "Q-1" in reply, reply


# the PO question -------------------------------------------------------------------------------------

@pytest.fixture
def flow_app(build_api):
    client, f = build_api(auto_review=False)
    with client:
        f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": "autonomous"}))
        yield f


def po_ask(f, options=PLAIN_OPTS, **fields):
    return f.c.app.state.flow.ask_po("demo", "A-06", "x", None, "frontend-dev", AGENT_Q, "", options, PLAIN_REC,
                                     False, "how", **fields)


def test_a_direct_po_question_stores_why_and_the_effects(flow_app):
    payload = po_ask(flow_app, why=PLAIN_WHY, option_effects=PLAIN_EFFECTS)["approval"]["payload"]
    assert payload["question"] == AGENT_Q and payload["why"] == PLAIN_WHY
    assert payload["option_effects"] == PLAIN_EFFECTS and payload["kind"] == "how"


def test_a_po_question_without_the_fields_is_still_accepted(flow_app):
    assert "why" not in po_ask(flow_app)["approval"]["payload"]


def test_a_blank_option_is_dropped_with_the_effect_that_described_it(flow_app):
    """An effect stays with the option it describes. A blank option is dropped, and its effect goes with it: the
    effects do not move to the option that follows."""
    p = po_ask(flow_app, options=[PLAIN_OPTS[0], "", PLAIN_OPTS[1]],
               option_effects=["The help changes.", "nothing to describe", "Search works, but the help does not."])
    p = p["approval"]["payload"]
    assert p["options"] == PLAIN_OPTS
    assert p["option_effects"] == ["The help changes.", "Search works, but the help does not."]


def test_the_same_question_asked_again_folds_into_the_open_one_and_keeps_the_plain_fields(flow_app):
    """Row 11: no second gate, and the plain fields the lead wrote stay."""
    f = flow_app
    a = po_ask(f, why=PLAIN_WHY, option_effects=PLAIN_EFFECTS)["approval"]
    with f.c.app.state.flow.conn() as c:
        approvals.escalate(c, f.c.app.state.flow.bus, "demo", a["id"], decider_id=LEAD, note=PLAIN_REC, plain=PLAIN)
    again = po_ask(f, why=PLAIN_WHY, option_effects=PLAIN_EFFECTS)
    assert again["folded"] is True and again["approval"]["id"] == a["id"]
    assert again["approval"]["payload"]["plain"] == PLAIN
    assert len([x for x in f.approvals("question") if x["id"] == a["id"]]) == 1
