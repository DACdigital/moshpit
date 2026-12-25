"""A reviewer that asks for changes again and again stops the task at the 6th verdict in a row: the lead is told with
the last findings and the page shows it. A retry goes on with the count at zero."""

import pytest

from moshpit import audit
from moshpit.flow import replan, retry
from tests.flow_env import GOOD_ADD, PLAN, commit_in

FINDING = "add() ignores the second number"
STOPPED = "6 reviews in a row asked for changes"


@pytest.fixture
def build_flow(build_api):
    client, f = build_api()
    with client:
        yield f


def _loop(f) -> tuple[str, dict]:
    """A task whose reviewer always asks for changes and whose builder always says done again. The reviewer goes
    silent after 14 verdicts, so a flow without a limit still ends the test. Returns the task id and the counts."""
    n = {"reviews": 0, "builds": 0}

    async def builder(client, text, tools):
        n["builds"] += 1
        if text.startswith("Task T-") and n["builds"] == 1:
            commit_in(client.options.cwd, {"add.py": GOOD_ADD})
        await tools.done("implemented", [])

    async def reviewer(client, text, tools):
        if n["reviews"] < 14:
            n["reviews"] += 1
            await tools.review_report("changes", "no", [
                {"severity": "blocking", "file": "add.py", "text": f"{FINDING}, see /home/someone/notes/x.md"},
                {"severity": "should-fix", "file": "add.py", "text": "z" * 5000},
                {"severity": "nit", "file": "add.py", "text": "NITPICK"}])

    f.script.on["backend-dev"] = builder
    f.script.on["reviewer"] = reviewer
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    return tid, n


def _told(f) -> list[str]:
    return [t for role, t in f.script.calls if role == "lead" and STOPPED in t]


def test_the_sixth_changes_verdict_stops_the_task_and_tells_the_lead_and_the_page(build_flow):
    f = build_flow
    tid, n = _loop(f)
    f.wait_task(tid, "stuck")
    f.until(lambda: _told(f), "the message to the lead")
    assert n == {"reviews": 6, "builds": 6}  # the first build and five times sent back
    message = _told(f)[0]
    assert tid in message and FINDING in message
    assert "NITPICK" not in message and "/home/someone" not in message  # no nits, no home path
    assert 0 < message.count("z") < 2000  # a long report does not flood the lead
    card = f.get("/next").json()["action"]
    assert card["kind"] == "stuck" and STOPPED in card["detail"] and card["retry_task"] == tid


def test_a_retry_by_the_lead_goes_on_with_the_count_at_zero(build_flow):
    f = build_flow
    tid, n = _loop(f)
    f.wait_task(tid, "stuck")
    flow = f.c.app.state.flow
    f.c.portal.call(lambda: flow.retry_review("demo", tid, by="lead", actor_id="A-01"))
    f.until(lambda: n["reviews"] == 12 and f.task(tid)["status"] == "stuck", "six more reviews, then stuck again")


CHANGES = ("reported review", "task", {"verdict": "changes"}, "agent")


@pytest.mark.parametrize("row, after", [
    (("reported review", "task", {"verdict": "approve"}, "agent"), 0),
    (("review retried", "task", {"by": "lead"}, "agent"), 0),
    (("review retried", "task", {}, "moshpit"), 3),  # moshpit trying again on its own: the limit still counts
    (("changed task status", "task", {"to": "ready"}, "human"), 0),  # a person started it again
    ((replan.ACTION, "approval", {"items": ["R-1"]}, "agent"), 0),
    ((replan.ACTION, "approval", {"items": ["R-2"]}, "agent"), 3),  # a replan of another item
    (("changed task status", "task", {"to": "building"}, "moshpit"), 3),
])
def test_what_sets_the_count_of_changes_verdicts_to_zero(build_flow, row, after):
    f = build_flow
    tid = f.plan_and_approve_specs(PLAN)[0]
    with f.c.app.state.flow.conn() as c:
        def add(action, kind, detail, actor):
            audit.record(c, "demo", action, kind, tid if kind == "task" else "AP-99", detail, actor_type=actor)

        for _ in range(3):
            add(*CHANGES)
        assert retry.changes_in_a_row(c, "demo", tid) == 3
        add(*row)
        assert retry.changes_in_a_row(c, "demo", tid) == after
        add(*CHANGES)
        assert retry.changes_in_a_row(c, "demo", tid) == after + 1
