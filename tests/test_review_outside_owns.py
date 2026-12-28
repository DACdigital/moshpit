"""A file outside the task's owns that belongs in the task is a nit: the merge gate decides it. One that does not
belong is blocking. A reviewer that asked for changes for both sent the builder round for ever."""

import pytest

from moshpit import audit, db, digest
from moshpit.events import EventBus
from moshpit.flow import po
from moshpit.gates import approvals
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.flow_env import GOOD_ADD, builder, commit_in
from tests.test_flow import build_one
from tests.waiting import until
from tests import task_helpers as tasks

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


# who decides, and what they are shown ------------------------------------------------------------------------

@pytest.fixture
def proj(conn, repo):
    write_template(repo, "Demo", "demo")
    gates = repo / ".moshpit" / "gates.yaml"
    gates.write_text(gates.read_text().replace("merge: { mode: human }", "merge: { mode: auto }"))
    commit_in(repo, {}, "merge gate auto")
    sync_project(conn, repo)
    return conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone()


def _gate(conn, payload: dict, **kw):
    return approvals.raise_gate(conn, EventBus(), "demo", "merge", "Merge feat/x", role="backend-dev",
                                payload=payload, **kw).approval


@pytest.mark.parametrize("autonomy, outside, status, mode", [
    ("supervised", ["extra.py"], "open", "human"),
    ("autonomous", ["extra.py"], "open", "lead"),
    ("supervised", [], "approved", "auto"),
    ("autonomous", [], "approved", "auto"),
])
def test_merge_auto_does_not_count_with_files_outside_owns(conn, proj, autonomy, outside, status, mode):
    conn.execute("UPDATE project SET autonomy = ? WHERE id = 'demo'", (autonomy,))
    a = _gate(conn, {"outside_owns": outside} if outside else {})
    assert (a["status"], a["mode"]) == (status, mode)


def test_a_recorded_decision_does_not_cover_a_merge_with_files_outside_owns(conn, proj):
    conn.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
    tid = tasks.create_task(conn, "demo", "the covered task", actor_id="t")
    d = po.add(conn, dict(proj), f"Merge {tid}?", "Yes", kind="gate", by="human", covers=f"merge {tid}")
    audit.record(conn, "demo", "recorded decision", "decision", d["id"], {"covers": d["covers"]})
    conn.commit()
    a = _gate(conn, {"outside_owns": ["extra.py"]}, task_id=tid)
    assert a["status"] == "open" and "covered_by" not in a["payload"]


@pytest.mark.parametrize("count", [12, 80])
def test_the_lead_is_told_every_outside_file_or_how_many_more(conn, proj, count):
    conn.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
    names = [f"some/long/folder/name/of/a/module/file_{i:03}.py" for i in range(count)]
    a = _gate(conn, {"branch": "feat/x", "head": "a" * 40, "main_head": "b" * 40, "outside_owns": names})
    for text in (digest.approval_message(conn, "demo", a["id"]), digest.build_digest(conn, "demo")):
        assert f"{count} file(s) outside the task's owns" in text
        assert all(n in text for n in names[:50])
        assert not any(n in text for n in names[50:])
        assert (f"and {count - 50} more" in text and "git diff --name-only" in text) == (count > 50)


def _merge_gates(f):
    return [a for a in f.get("/approvals", params={"status": "open"}).json()["items"] if a["gate"] == "merge"]


def test_an_outside_file_committed_after_the_gate_is_listed_on_the_new_gate(build_flow):
    f = build_flow
    tid, _ = _reviewed(f, "nit")
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    commit_in(f.task(tid)["worktree_path"], {"late.py": "Y = 2\n"})
    f.c.app.state.flow.auto_merge_request = True  # the new commit is checked first, then its gate opens
    f.decide(a["id"])
    new = f.until(lambda: [g for g in _merge_gates(f) if g["id"] != a["id"]], "the reopened gate")[0]
    assert new["payload"]["outside_owns"] == ["extra.py", "late.py"]
    assert new["payload"]["since_review"]["files"] == ["late.py"]
    assert "2 file(s) outside its owns" in new["title"]
    assert not (f.repo / "late.py").exists() and not (f.repo / "extra.py").exists()


def test_the_merge_step_works_the_outside_list_out_again(build_flow):
    f = build_flow
    f.script.on["reviewer"] = _approve
    tid = build_one(f, {"add.py": GOOD_ADD})[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert "outside_owns" not in a["payload"]
    with db.connect(f.c.app.state.db_path) as c:  # the gate is open, then the plan narrows what the task owns
        c.execute("UPDATE task SET owns = '[\"other.py\"]' WHERE project_id = 'demo' AND id = ?", (tid,))
        c.commit()
    f.decide(a["id"])
    new = f.until(lambda: [g for g in _merge_gates(f) if g["id"] != a["id"]], "the reopened gate")[0]
    assert new["payload"]["outside_owns"] == ["add.py"]
    assert not (f.repo / "add.py").exists()


async def _approve(client, text, tools):
    await tools.review_report("approve", "ok", [])


def test_an_outside_list_that_is_not_a_list_is_shown_as_plain_text(conn, proj):
    conn.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
    _gate(conn, {"outside_owns": True})
    assert '"outside_owns": true' in digest.build_digest(conn, "demo")
