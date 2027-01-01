"""A person accepts, changes or rejects a proposal of a review. A text change then waits at a `role` gate."""

from types import SimpleNamespace

import pytest

from moshpit import db, run_time
from moshpit.flow import po
from moshpit.gates.errors import GateError
from tests.test_appraisal_numbers import check
from tests.test_appraisal_writer import add_writer, build  # noqa: F401
from tests.test_appraisals import PATH, T0, read, report, settled, sql, start, work, writer

UI = {"sec-fetch-site": "same-origin"}  # what the moshpit page sends; an agent or a script does not
LINES = "Run the checks before done."


def proposed(f, **proposal):
    """A done review whose first problem holds this proposal."""
    work(f)
    said = report()
    base = {"kind": "agent_text", "text": LINES, "reason": "Two checks failed.", "target": "test_fail_rate"}
    given = {**base, **proposal}
    said["problems"][0]["proposal"] = {k: v for k, v in given.items() if v is not None}
    if proposal.get("kind") == "role_text":
        sql(f, "UPDATE agent SET role_id = 'backend-dev' WHERE id = 'A-06'")
        work(f, agent="A-06")
        said["problems"][0]["evidence"] = ["test:r1", "test:r6"]
    writer(f, said)
    got = settled(f, start(f)["id"])
    assert got["state"] == "done", got
    return got["id"]


def decide(f, aid, action="accept", section="problems", n=0, headers=UI, **body):
    return f.post(f"{PATH}/{aid}/proposals/{section}/{n}", {"action": action, **body}, headers=headers)


def proposal(f, aid, section="problems", n=0):
    return read(f, aid)["report"][section][n]["proposal"]


def refused(r, status, code):
    assert (r.status_code, r.json()["error"]["code"]) == (status, code), r.text


def approvals(f):
    return [a for a in f.ok(f.get("/approvals"))["items"] if a["gate"] == "role"]


def agent_file(f, agent="A-05"):
    return (f.repo / ".moshpit" / "agents" / f"{agent}.md").read_text()


def approve(f, approval, outcome="approve"):
    return f.ok(f.post(f"/approvals/{approval}/decide", {"outcome": outcome}, headers=UI))


@pytest.mark.parametrize("outcome, gate", [("approve", "applied"), ("reject", "refused")])
def test_an_accepted_text_change_waits_at_a_role_gate(build, outcome, gate):  # noqa: F811
    f = build
    aid, before = proposed(f), agent_file(f)
    got = f.ok(decide(f, aid))
    [a] = approvals(f)
    assert a["status"] == "open" and LINES in a["payload"]["prompt"]["diff"] and agent_file(f) == before
    found = got["report"]["problems"][0]["proposal"]
    assert (found["state"], found["approval_id"], found["gate"]) == ("accepted", a["id"], "waiting")
    assert found["decided_by"]
    approve(f, a["id"], outcome)
    assert proposal(f, aid)["gate"] == gate
    assert (LINES in agent_file(f)) is (outcome == "approve")


def test_the_lines_are_added_to_the_present_text(build):  # noqa: F811
    f = build
    add_writer(f)
    url = "/prompts/agent/A-05"
    base = f.ok(f.get(url, headers=UI))["base"]
    f.ok(f.c.put(f"{f.p}{url}", json={"text": "Keep it short.", "base": base, "reason": "style"}, headers=UI))
    aid = proposed(f)
    f.ok(decide(f, aid))
    assert approvals(f)[0]["payload"]["prompt"]["text"] == f"Keep it short.\n{LINES}"


def test_a_person_can_change_the_text_before_accepting(build):  # noqa: F811
    f = build
    aid = proposed(f)
    f.ok(decide(f, aid, text="Run scripts/test.sh before done."))
    assert approvals(f)[0]["payload"]["prompt"]["text"] == "Run scripts/test.sh before done."


@pytest.mark.parametrize("text, code", [("https://kit:hunter2hunter2@example.org", "PROMPT_HAS_SECRET"),
                                        ("Run it.\u202e", "BAD_PROMPT_TEXT"), ("  ", "BAD_PROMPT_TEXT")],
                         ids=["a secret", "a hidden character", "nothing"])
def test_a_changed_text_gets_the_checks_of_a_report(build, text, code):  # noqa: F811
    f = build
    aid = proposed(f)
    refused(decide(f, aid, text=text), 422, code)
    assert approvals(f) == [] and proposal(f, aid)["state"] == "open"


def test_a_role_text_goes_to_the_role_of_the_agent(build):  # noqa: F811
    f = build
    aid = proposed(f, kind="role_text")
    f.ok(decide(f, aid))
    prompt = approvals(f)[0]["payload"]["prompt"]
    assert (prompt["kind"], prompt["id"]) == ("role", "backend-dev") and prompt["text"].endswith(LINES)


def test_a_great_things_proposal_is_accepted_the_same_way(build):  # noqa: F811
    f = build
    work(f, failed=2)
    work(f, agent="A-06", failed=0)
    with f.c.app.state.flow.conn() as c:
        for tid in ("T-8", "T-9"):
            check(SimpleNamespace(db=c), f"ok-{tid}", tid, "pass", run_time.seconds(db.now()) - 4000 - T0)
        c.commit()
    great = {"agent": "A-06", "title": "Green", "why": "All checks passed.", "evidence": ["green:T-8", "green:T-9"],
             "proposal": {"agent": "A-05", "kind": "agent_text", "text": LINES, "reason": "It works.",
                          "target": "first_pass"}}
    said = writer(f, report(problems=[], great=[great]))
    got = settled(f, start(f)["id"])
    assert got["state"] == "done", said[1:]
    f.ok(decide(f, got["id"], section="great"))
    assert approvals(f)[0]["payload"]["prompt"]["id"] == "A-05"


def test_a_task_mix_change_is_a_recorded_decision(build):  # noqa: F811
    f = build
    aid = proposed(f, kind="task_mix", text="Give smaller tasks first.")
    found = f.ok(decide(f, aid))["report"]["problems"][0]["proposal"]
    assert (found["state"], found["gate"]) == ("accepted", None) and found["applied_at"] and approvals(f) == []
    [d] = po.list_decisions(f.repo)[:1]
    assert d["answer"] == "Give smaller tasks first." and "A-05" in d["question"] and not d["covers"]
    assert "Give smaller tasks first." in po.prompt_block(f.repo)


def test_a_task_mix_text_holds_no_secret(build):  # noqa: F811
    f = build
    aid = proposed(f, kind="task_mix", text="Give smaller tasks first.")
    refused(decide(f, aid, text="https://kit:hunter2hunter2@example.org"), 422, "PROMPT_HAS_SECRET")
    assert proposal(f, aid)["state"] == "open"


@pytest.mark.parametrize("text", ["a" * 301, "Small tasks.\u202e"], ids=["too long", "a hidden character"])
def test_a_task_mix_text_is_short_and_plain(build, text):  # noqa: F811
    f = build
    aid = proposed(f, kind="task_mix", text="Give smaller tasks first.")
    refused(decide(f, aid, text=text), 422, "BAD_PROMPT_TEXT")
    assert proposal(f, aid)["state"] == "open"


def test_a_decision_that_cannot_be_written_leaves_the_proposal_open(build, monkeypatch):  # noqa: F811
    f = build
    aid = proposed(f, kind="task_mix", text="Give smaller tasks first.")
    file = f.repo / po.FILE
    before = file.read_text() if file.exists() else None

    def fail(*args):
        raise GateError(409, "DECISIONS_NOT_SAVED", "git failed")

    with monkeypatch.context() as m:
        m.setattr(po, "commit_paths", fail)
        refused(decide(f, aid), 409, "DECISIONS_NOT_SAVED")
    assert proposal(f, aid)["state"] == "open" and (file.read_text() if file.exists() else None) == before
    f.ok(decide(f, aid))


def test_a_review_without_the_texts_of_its_start_changes_no_text(build):  # noqa: F811
    f = build
    aid = proposed(f)
    sql(f, "UPDATE appraisal SET evidence = json_remove(evidence, '$.texts')")
    refused(decide(f, aid), 409, "PROMPT_CHANGED")


def test_a_rejected_proposal_changes_nothing_and_is_decided_once(build):  # noqa: F811
    f = build
    aid = proposed(f)
    before = agent_file(f)
    f.ok(decide(f, aid, "reject"))
    assert proposal(f, aid)["state"] == "rejected" and approvals(f) == [] and agent_file(f) == before
    for action in ("accept", "reject"):
        refused(decide(f, aid, action), 409, "PROPOSAL_DECIDED")
    [listed] = f.ok(f.get(PATH))["items"]
    assert (listed["open"], listed["rejected"]) == (0, 1)


def test_a_text_that_changed_since_the_review_is_not_changed_again(build):  # noqa: F811
    f = build
    aid = proposed(f)
    url = "/prompts/agent/A-05"
    base = f.ok(f.get(url, headers=UI))["base"]
    f.ok(f.c.put(f"{f.p}{url}", json={"text": "Something else.", "base": base, "reason": "style"}, headers=UI))
    refused(decide(f, aid), 409, "PROMPT_CHANGED")
    assert approvals(f) == [] and proposal(f, aid)["state"] == "open"


def test_an_accepted_model_change_is_written_to_the_agents_file_at_once(build):  # noqa: F811
    f = build
    aid = proposed(f, kind="model", text="opus")
    found = f.ok(decide(f, aid))["report"]["problems"][0]["proposal"]
    assert (found["state"], found["gate"]) == ("accepted", None) and found["applied_at"] and approvals(f) == []
    assert "model: opus" in agent_file(f) and f.ok(f.get("/agents/A-05"))["model"] == "opus"


def test_a_person_can_change_the_model_before_accepting(build):  # noqa: F811
    f = build
    aid = proposed(f, kind="model", text="opus")
    f.ok(decide(f, aid, text="haiku"))
    assert "model: haiku" in agent_file(f)


def test_a_model_that_is_not_allowed_leaves_the_proposal_open(build):  # noqa: F811
    f = build
    aid = proposed(f, kind="model", text="a-larger-model")
    before = agent_file(f)
    refused(decide(f, aid), 422, "MODEL_REFUSED")
    assert agent_file(f) == before and proposal(f, aid)["state"] == "open"


def test_a_model_changed_since_the_review_is_not_changed_again(build):  # noqa: F811
    f = build
    aid = proposed(f, kind="model", text="opus")
    f.ok(f.c.put(f"{f.p}/agents/A-05/model", json={"model": "haiku"}, headers=UI))
    refused(decide(f, aid), 409, "MODEL_CHANGED")
    assert "model: haiku" in agent_file(f) and proposal(f, aid)["state"] == "open"


def test_a_review_without_the_models_of_its_start_changes_no_model(build):  # noqa: F811
    f = build
    aid = proposed(f, kind="model", text="opus")
    sql(f, "UPDATE appraisal SET evidence = json_remove(evidence, '$.models')")
    refused(decide(f, aid), 409, "MODEL_CHANGED")


def test_a_proposal_of_nothing_has_nothing_to_decide(build):  # noqa: F811
    f = build
    aid = proposed(f, kind="none", text=None, target=None)
    for action in ("accept", "reject"):
        refused(decide(f, aid, action), 409, "NOTHING_TO_DECIDE")


@pytest.mark.parametrize("headers", [{}, {"sec-fetch-site": "cross-site", "origin": "http://evil.example"}],
                         ids=["an agent or a script", "another web page"])
def test_only_the_moshpit_page_decides(build, headers):  # noqa: F811
    f = build
    aid = proposed(f)
    for action in ("accept", "reject"):
        refused(decide(f, aid, action, headers=headers), 403, "FOREIGN_ORIGIN")
    assert proposal(f, aid)["state"] == "open" and approvals(f) == []


@pytest.mark.parametrize("section, n", [("great", 0), ("problems", 3)])
def test_a_proposal_that_is_not_there_answers_404(build, section, n):  # noqa: F811
    f = build
    refused(decide(f, proposed(f), section=section, n=n), 404, "PROPOSAL_NOT_FOUND")


@pytest.mark.parametrize("n", [pytest.param(2**63, id="past-int64"),
                               pytest.param(99999999999999999999, id="far-past"),
                               pytest.param(-1, id="negative"),
                               pytest.param(-(2**63) - 1, id="below-int64")])
def test_a_proposal_item_sqlite_cannot_bind_is_refused(build, n):  # noqa: F811
    """`item` is a 0-based index bound into `AND p.item = ?`: one past either int64 edge raises OverflowError, which no
    handler catches, so the click answers 500. Below zero there is no such item. Both ends are a bad request instead:
    a 422 that names the field."""
    r = decide(build, proposed(build), n=n)
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"
    assert any(d.startswith("path.item: ") for d in err["details"]), err["details"]


@pytest.mark.parametrize("subject, who", [("crew", "the whole crew"), ("A-05", "A-05")])
def test_a_second_start_says_that_a_review_is_running_and_about_whom(build, subject, who):  # noqa: F811
    f = build
    work(f)
    add_writer(f)
    writer(f)
    sql(f, "UPDATE project SET max_parallel_agents = 0 WHERE id = 'demo'")
    start(f, subject)
    message = f.post(PATH, {"subject": "crew", "period": "all"}).json()["error"]["message"]
    assert message.startswith("a review is running") and who in message


LOGIN = "Use https://kit:hunter2hunter2@example.org first."


@pytest.mark.parametrize("text, code", [(LOGIN, "PROMPT_HAS_SECRET"), ("Small tasks.\u202e", "BAD_PROMPT_TEXT")],
                         ids=["a secret", "a hidden character"])
@pytest.mark.parametrize("kind", ["task_mix", "agent_text"])
def test_a_proposed_text_gets_the_checks_of_a_typed_one(build, kind, text, code):  # noqa: F811
    f = build
    aid = proposed(f, kind=kind)
    with f.c.app.state.flow.conn() as c:  # as stored before the report was checked for it
        c.execute("UPDATE appraisal_proposal SET text = ?", (text,))
        c.commit()
    refused(decide(f, aid), 422, code)
    assert proposal(f, aid)["state"] == "open" and approvals(f) == [] and po.list_decisions(f.repo) == []


def test_the_writer_is_told_of_a_secret_in_a_task_mix_text(build):  # noqa: F811
    f = build
    work(f)
    bad = report()
    bad["problems"][0]["proposal"].update(kind="task_mix", text=LOGIN)
    said = writer(f, bad, report())
    got = settled(f, start(f)["id"])
    assert got["state"] == "done" and "holds a key" in said[1] and "hunter2" not in str(got)


def change_role(f):
    sql(f, "UPDATE agent SET role_id = 'architect' WHERE id = 'A-05'")


def remove_agent(f):
    (f.repo / ".moshpit" / "agents" / "A-05.md").unlink()
    f.git("commit", "-qm", "A-05 leaves", "--", ".moshpit/agents/A-05.md")
    f.ok(f.c.post(f"{f.p}/sync"))


def retire_agent(f):
    sql(f, "UPDATE agent SET def_status = 'retired' WHERE id = 'A-05'")


@pytest.mark.parametrize("kind, change, code", [
    ("role_text", change_role, "ROLE_CHANGED"),
    ("agent_text", remove_agent, "AGENT_GONE"),
    ("role_text", remove_agent, "AGENT_GONE"),
    ("task_mix", remove_agent, "AGENT_GONE"),
    ("task_mix", retire_agent, "AGENT_GONE"),
    ("model", retire_agent, "AGENT_GONE"),
], ids=["another role", "gone, agent text", "gone, role text", "gone, task mix", "retired, task mix",
        "retired, model"])
def test_a_crew_that_changed_since_the_review_is_not_changed(build, kind, change, code):  # noqa: F811
    f = build
    aid = proposed(f, kind=kind, **({"text": "opus"} if kind == "model" else {}))
    change(f)
    refused(decide(f, aid), 409, code)
    assert proposal(f, aid)["state"] == "open" and approvals(f) == [] and po.list_decisions(f.repo) == []
    f.ok(decide(f, aid, "reject"))


def test_an_agent_text_follows_the_agent_to_another_role(build):  # noqa: F811
    f = build
    aid = proposed(f)
    change_role(f)
    f.ok(decide(f, aid))
    assert approvals(f)[0]["payload"]["prompt"]["id"] == "A-05"
