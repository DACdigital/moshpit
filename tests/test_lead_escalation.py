"""A question routed to the lead that the lead never answers goes to the human: after the project's timeout, and
at a restart for the ones already overdue. Real gate engine, real database, a clock the test moves: no run, no SDK
and no real sleep."""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals, questions
from moshpit.gates.errors import GateError
from moshpit.lead import LeadAgent
from moshpit.loader import DEFAULT_ANSWER_TIMEOUT_MIN
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.test_approvals import DEV, LEAD, set_rules

RAISED = "2024-01-01T12:00:00+00:00"
RAISED_AT = datetime.fromisoformat(RAISED).timestamp()
QUESTION = "Which index should the search use?"


def iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, tz=UTC).isoformat(timespec="seconds")


class World:
    """A demo project in a temp database with one crew question routed to the lead, and a lead agent on a clock the
    test moves. `ask()` raises a question and stamps it at the clock's current time."""

    def __init__(self, tmp_path: Path, repo: Path):
        self.db_path = tmp_path / "db" / "m.db"
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        write_template(repo, "Demo", "demo")
        sync_project(self.conn, repo)
        self.repo, self.bus, self.at = repo, EventBus(), RAISED_AT
        # the timeout rule never looks at a run, so there is no run manager here
        self.lead = LeadAgent(lambda: None, self.db_path, self.bus, clock=self.clock)
        set_rules(self.conn, "demo", ("stuck", "human", None, None), ("question", "human", None, None),
                  autonomy="autonomous")

    def clock(self) -> float:
        return self.at

    def minutes_after(self, minutes: float) -> None:
        """Move the clock on, so time passes without waiting."""
        self.at = RAISED_AT + minutes * 60

    def ask(self, gate: str = "stuck", kind: str = "how", text: str = QUESTION) -> dict:
        role = self.conn.execute("SELECT role_id FROM agent WHERE project_id = 'demo' AND id = ?", (DEV,)).fetchone()[0]
        if gate == "question":
            a = approvals.raise_gate(self.conn, self.bus, "demo", "question", "Q", agent_id=DEV, role=role,
                                     payload={"question": text, "kind": kind}).approval
        else:
            a = questions.raise_batch(self.conn, self.bus, "demo",
                                      questions.check_batch([{"question": text, "why": "It decides the speed.",
                                                              "suggested_answer": "btree", "kind": kind}]),
                                      role=role, agent_id=DEV, run_id=None, task_id=None)[0]
        self.conn.execute("UPDATE approval SET created_at = ? WHERE id = ?", (iso(self.at), a["id"]))
        self.conn.commit()
        assert a["mode"] == "lead" and a["status"] == "open", f"the question did not go to the lead: {a}"
        return a

    def lead_section(self, **fields) -> None:
        """Rewrite the `lead` section of the project definition: the file the timeout is read from."""
        path = self.repo / ".moshpit" / "project.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["lead"] = fields
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    def row(self, approval_id: str) -> dict:
        return approvals.get(self.conn, "demo", approval_id)

    def rows(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM approval WHERE project_id = 'demo'").fetchone()[0]

    def audit(self) -> list[tuple[str, str]]:
        found = self.conn.execute("SELECT action, detail FROM audit_event ORDER BY id")
        return [(r["action"], r["detail"]) for r in found]

    def close(self) -> None:
        self.conn.close()


@pytest.fixture
def world(tmp_path, repo):
    w = World(tmp_path, repo)
    yield w
    w.close()


# the timeout -----------------------------------------------------------------------------------

def test_a_question_the_lead_never_answered_goes_to_the_human_after_the_timeout(world):
    a = world.ask()
    world.minutes_after(DEFAULT_ANSWER_TIMEOUT_MIN - 1)
    assert world.lead.escalate_unanswered() == []  # one minute left: the lead may still answer
    world.minutes_after(DEFAULT_ANSWER_TIMEOUT_MIN)
    reason = f"the lead did not answer in {DEFAULT_ANSWER_TIMEOUT_MIN} min"
    assert world.lead.escalate_unanswered() == [a["id"]]
    row = world.row(a["id"])
    assert row["mode"] == "human" and row["escalated"] == 1 and row["status"] == "open"
    assert row["payload"]["human_reason"] == reason
    assert row["payload"]["question"] == QUESTION and row["payload"]["number"] == a["payload"]["number"]
    assert world.rows() == 1  # the same question, not a second one
    assert [json.loads(detail) for action, detail in world.audit() if action == "escalated approval"] == [
        {"reason": reason}]


def test_a_project_can_set_its_own_timeout(world):
    world.lead_section(answer_timeout_min=5)
    a = world.ask()
    world.minutes_after(4)
    assert world.lead.escalate_unanswered() == []
    world.minutes_after(5)
    assert world.lead.escalate_unanswered() == [a["id"]]
    assert world.row(a["id"])["payload"]["human_reason"] == "the lead did not answer in 5 min"


@pytest.mark.parametrize("fields", [{"answer_timeout_min": 0}, {"answer_timeout_min": -5},
                                    {"answer_timeout_min": 1441}, {"answer_timeout_min": "half an hour"},
                                    {"answer_timeout_min": None}, {"answer_timeout_hours": 1}])
def test_a_bad_per_project_value_falls_back_to_the_default(world, fields):
    world.lead_section(**fields)
    a = world.ask()
    world.minutes_after(DEFAULT_ANSWER_TIMEOUT_MIN)
    assert world.lead.escalate_unanswered() == [a["id"]]
    assert world.row(a["id"])["payload"]["human_reason"] == f"the lead did not answer in {DEFAULT_ANSWER_TIMEOUT_MIN} min"
    defaults = [(action, json.loads(detail)) for action, detail in world.audit()
                if action == "defaulted lead answer timeout"]
    assert defaults == [("defaulted lead answer timeout",
                         {"outcome": "invalid_config", "error": "LoadError",
                          "minutes": DEFAULT_ANSWER_TIMEOUT_MIN})]  # the error type only: no path, no file content
    assert str(world.repo) not in json.dumps(defaults)


@pytest.mark.parametrize("broken", ["missing", "a folder", "not utf-8"])
def test_a_project_definition_that_cannot_be_read_falls_back_to_the_default(world, broken):
    path = world.repo / ".moshpit" / "project.yaml"
    if broken == "missing":
        path.unlink()
    elif broken == "a folder":
        path.unlink()
        path.mkdir()
    else:
        path.write_bytes(b"\xff\xfe\x00 not utf-8\n")
    a = world.ask()
    world.minutes_after(DEFAULT_ANSWER_TIMEOUT_MIN)
    assert world.lead.escalate_unanswered() == [a["id"]]
    assert world.row(a["id"])["payload"]["human_reason"] == f"the lead did not answer in {DEFAULT_ANSWER_TIMEOUT_MIN} min"
    assert [row for row in world.audit() if row[0] == "defaulted lead answer timeout"]


# the answer -----------------------------------------------------------------------------------

def test_a_lead_answer_before_the_timeout_keeps_the_question_with_the_lead(world):
    a = world.ask()
    done = approvals.decide(world.conn, world.bus, "demo", a["id"], "answer", decider_kind="lead", decider_id=LEAD,
                            note="the plan says so", answer="btree")
    assert done["status"] == "answered"
    world.minutes_after(DEFAULT_ANSWER_TIMEOUT_MIN * 3)
    assert world.lead.escalate_unanswered() == []
    row = world.row(a["id"])
    assert row["status"] == "answered" and row["mode"] == "lead" and not row["escalated"]
    assert not row["payload"].get("human_reason")


def test_a_late_lead_answer_after_the_escalation_is_refused_and_says_why(world):
    a = world.ask()
    world.minutes_after(DEFAULT_ANSWER_TIMEOUT_MIN)
    assert world.lead.escalate_unanswered() == [a["id"]]
    with pytest.raises(GateError) as e:
        approvals.decide(world.conn, world.bus, "demo", a["id"], "answer", decider_kind="lead", decider_id=LEAD,
                         note="too late", answer="btree")
    assert e.value.code == "NOT_LEAD_MODE"
    assert f"the lead did not answer in {DEFAULT_ANSWER_TIMEOUT_MIN} min" in str(e.value)
    row = world.row(a["id"])
    assert row["status"] == "open" and not row["answer"] and row["mode"] == "human"
    assert world.lead.escalate_unanswered() == []  # the scan does not take it again
    done = approvals.decide(world.conn, world.bus, "demo", a["id"], "answer", decider_kind="human",
                            decider_id="marek", answer="the btree index")
    assert done["status"] == "answered" and done["decider_kind"] == "human"  # the first answer that lands wins


@pytest.mark.parametrize("change", ["answered", "escalated", "taken over", "rejected"])
def test_a_row_that_is_no_longer_the_lead_s_open_question_is_left_alone(world, change):
    """The write is conditional, so an answer, an escalation or a take-over in the same instant wins."""
    a = world.ask()
    world.minutes_after(DEFAULT_ANSWER_TIMEOUT_MIN)
    if change == "answered":
        approvals.decide(world.conn, world.bus, "demo", a["id"], "answer", decider_kind="human",
                         decider_id="marek", answer="btree")
    elif change == "escalated":
        approvals.escalate(world.conn, world.bus, "demo", a["id"], decider_id=LEAD, note="cannot decide")
    elif change == "taken over":
        approvals.take_over(world.conn, world.bus, "demo", a["id"], decider_id="marek")
    else:
        approvals.decide(world.conn, world.bus, "demo", a["id"], "reject", decider_kind="human",
                         decider_id="marek", note="no")
    before, actions = world.row(a["id"]), world.audit()
    reason = f"the lead did not answer in {DEFAULT_ANSWER_TIMEOUT_MIN} min"
    assert approvals.escalate_unanswered(world.conn, world.bus, "demo", a["id"], reason) is None
    assert world.row(a["id"]) == before
    assert world.audit() == actions


def test_two_scans_in_the_same_instant_escalate_once(world):
    a = world.ask()
    world.minutes_after(DEFAULT_ANSWER_TIMEOUT_MIN)
    assert world.lead.escalate_unanswered() == [a["id"]]
    assert world.lead.escalate_unanswered() == []
    assert [(action, json.loads(detail)) for action, detail in world.audit()
            if action == "escalated approval"] == [
        ("escalated approval", {"reason": f"the lead did not answer in {DEFAULT_ANSWER_TIMEOUT_MIN} min"})]


# what the human and the UI see ------------------------------------------------------------------

def test_the_escalation_is_published_so_the_ui_hears_it(world):
    a = world.ask()
    world.minutes_after(DEFAULT_ANSWER_TIMEOUT_MIN)

    async def go():
        q = world.bus.subscribe()
        world.lead.escalate_unanswered()
        await asyncio.sleep(0.01)
        return [q.get_nowait() for _ in range(q.qsize())]

    evs = asyncio.run(go())
    assert [e["event"] for e in evs] == ["escalated"]
    assert evs[0]["kind"] == "approval" and evs[0]["approval_id"] == a["id"]
    assert evs[0]["mode"] == "human" and evs[0]["status"] == "open"


def test_a_question_on_the_po_gate_goes_to_the_human_too(world):
    a = world.ask(gate="question")
    world.minutes_after(DEFAULT_ANSWER_TIMEOUT_MIN)
    assert world.lead.escalate_unanswered() == [a["id"]]
    row = world.row(a["id"])
    assert row["gate"] == "question" and row["mode"] == "human" and row["payload"]["human_reason"]


# the restart ----------------------------------------------------------------------------------

def test_a_restart_gives_the_overdue_questions_to_the_human_and_leaves_the_fresh_ones(world):
    """No timer survives a restart: the start-up scan takes what is overdue and nothing else."""
    old = world.ask()
    world.minutes_after(DEFAULT_ANSWER_TIMEOUT_MIN + 5)
    fresh = world.ask()

    async def go():
        await world.lead.start()
        try:
            await asyncio.sleep(0)
        finally:
            await world.lead.stop()

    asyncio.run(go())
    row = world.row(old["id"])
    assert row["mode"] == "human" and row["escalated"] == 1
    assert row["payload"]["human_reason"] == f"the lead did not answer in {DEFAULT_ANSWER_TIMEOUT_MIN} min"
    fresh_row = world.row(fresh["id"])
    assert fresh_row["mode"] == "lead" and not fresh_row["escalated"] and not fresh_row["payload"].get("human_reason")