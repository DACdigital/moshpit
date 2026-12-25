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


def _finding(severity: str, text: str, **kw) -> dict:
    return {"severity": severity, "file": "add.py", "text": text, **kw}


# built from parts, so that no file of the repo holds a full-looking key
SECRETS = {"a forge token": "ghp_" + "Fake0" * 8, "a model key": "sk-ant-" + "Fake1" * 8,
           "a bearer value": "Fake2" * 6, "a password": "Fake3" * 3, "a cloud key": "AKIA" + "FAKE" * 4}
LEAKY = ("{a forge token} {a model key} Authorization: Bearer {a bearer value} password={a password} "
         "{a cloud key} ~/notes/private.md /home/someone/notes/x.md").format(**SECRETS)
BLOCKING = [_finding("nit", "NITPICK"), _finding("blocking", f"{FINDING} {LEAKY}"), _finding("should-fix", "z" * 5000)]


def _loop(f, findings: list[dict] = BLOCKING) -> tuple[str, dict]:
    """A task whose reviewer always asks for changes, with two reports in each run, and whose builder always says done
    again. The reviewer goes silent after 14 runs, so a flow without a limit still ends the test. Returns the task id
    and the counts of runs."""
    n = {"reviews": 0, "builds": 0}

    async def builder(client, text, tools):
        n["builds"] += 1
        if n["builds"] == 1:
            commit_in(client.options.cwd, {"add.py": GOOD_ADD})
        await tools.done("implemented", [])

    async def reviewer(client, text, tools):
        if n["reviews"] < 14:
            n["reviews"] += 1
            for _ in range(2):  # one review, however many reports
                await tools.review_report("changes", "SUMMARY-SAYS-NO", findings)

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
    assert tid in message and FINDING in message and "add.py:None" not in message  # no line, so none is shown
    assert "NITPICK" not in message and "/home/someone" not in message and "~/notes" not in message
    assert [what for what, value in SECRETS.items() if value in message] == []
    assert 0 < message.count("z") < 2000 and "(cut)" in message  # a long report does not flood the lead
    card = f.get("/next").json()["action"]
    assert card["kind"] == "stuck" and STOPPED in card["detail"] and card["retry_task"] == tid


def test_a_report_with_only_nits_gives_the_lead_its_summary(build_flow):
    f = build_flow
    tid, _ = _loop(f, [_finding("nit", "NITPICK", line=3)])
    f.wait_task(tid, "stuck")
    f.until(lambda: _told(f), "the message to the lead")
    assert "SUMMARY-SAYS-NO" in _told(f)[0] and "NITPICK" not in _told(f)[0]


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


def test_one_proposal_sets_the_count_to_zero_once(build_flow):
    """The lead may start the replan of an approved proposal again. That alone must not keep a task going."""
    f = build_flow
    tid = f.plan_and_approve_specs(PLAN)[0]
    with f.c.app.state.flow.conn() as c:
        def replanned(proposal: str) -> int:
            audit.record(c, "demo", replan.ACTION, "approval", proposal, {"items": ["R-1"]}, actor_type="agent")
            return retry.changes_in_a_row(c, "demo", tid)

        def reviewed():
            audit.record(c, "demo", CHANGES[0], "task", tid, CHANGES[2], actor_type="agent")

        reviewed()
        assert replanned("AP-98") == 0
        reviewed()
        assert replanned("AP-98") == 1  # the same proposal again
        assert replanned("AP-99") == 0  # another one: a person approved it
