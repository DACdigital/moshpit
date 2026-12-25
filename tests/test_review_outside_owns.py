"""A file outside the task's owns that belongs in the task is a nit: the merge gate decides it. One that does not
belong is blocking. A reviewer that asked for changes for both sent the builder round for ever."""

import pytest

from moshpit import db
from tests.flow_env import GOOD_ADD, builder
from tests.test_flow import build_one
from tests.waiting import until

BELONGS = "belongs in this task: nit, the lead decides it at the merge gate"
DOES_NOT = "does not belong: blocking"
DEFECT = "a real defect in that file is a separate finding with its own severity"


@pytest.fixture
def build_flow(build_api):
    client, f = build_api()
    with client:
        yield f


def _reviewed(f, severity: str) -> tuple[str, list[str]]:
    """A task whose branch also writes extra.py, outside its owns, reviewed once with that severity for it.
    Returns the task id and what the reviewer was told: the prompt, then the refusal of a report without the file."""
    told: list[str] = []

    async def reviewer(client, text, tools):
        if told:  # a later round: stay silent
            return
        told.append(text)
        try:
            await tools.review_report("approve", "ok", [])
        except ValueError as e:
            told.append(str(e))
        verdict = "changes" if severity == "blocking" else "approve"
        await tools.review_report(verdict, "seen", [{"severity": severity, "file": "extra.py",
                                                     "text": "a helper add.py imports"}])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f, {"add.py": GOOD_ADD, "extra.py": "X = 1\n"})[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    return tid, told


def _builder_calls(f) -> int:
    return sum(role == "backend-dev" for role, _ in f.script.calls)


def test_the_reviewer_is_told_that_a_file_that_belongs_is_a_nit(build_flow):
    _, told = _reviewed(build_flow, "nit")
    assert len(told) == 2  # the prompt and the refusal
    for text in told:
        low = text.lower()
        assert BELONGS in low and DOES_NOT in low and DEFECT in low, text
        assert "this replaces older role text" in low, text
        assert "should-fix) or not" not in low and "belongs in this task: should-fix" not in low


def test_the_reviewer_role_gives_the_same_rule(build_flow):
    role = (build_flow.repo / ".moshpit" / "roles" / "reviewer.md").read_text().lower()
    assert BELONGS in role and DOES_NOT in role and DEFECT in role


def test_an_outside_file_reported_as_nit_is_decided_at_the_merge_gate(build_flow):
    f = build_flow
    tid, _ = _reviewed(f, "nit")
    assert f.get(f"/tasks/{tid}/checks").json()["reviews"][0]["verdict"] == "approve"
    with db.connect(f.c.app.state.db_path) as c:
        c.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
        c.commit()
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert a["mode"] == "lead" and a["payload"]["outside_owns"] == ["extra.py"]
    assert _builder_calls(f) == 1
    done = f.ok(f.decide(a["id"], note="the helper belongs here"))
    assert done["effects"]["exception_decision"]
    assert "files outside owns: extra.py" in (f.repo / ".moshpit" / "decisions.md").read_text()


def test_an_outside_file_reported_as_blocking_goes_back_to_the_builder(build_flow):
    f = build_flow
    f.script.on["backend-dev"] = builder({})
    _reviewed(f, "blocking")
    until(lambda: _builder_calls(f) == 2, "the builder is started again", observe=lambda: str(_builder_calls(f)))
