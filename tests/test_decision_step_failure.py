"""A gate answer whose decision cannot be committed: the gate stays decided, the reply says the decision was not
saved (short, no path), one audit row keeps that warning, nothing is left half done, and who asked still hears
the answer. The commit fails for real: a pre-commit hook that refuses it."""

import pytest

from tests.decide_failures import (audit_of_decision_fails, check_left_clean, committed, recorded_rows,
                                   refuse_commit_of)
from tests.raised_gates import open_gate
from tests.test_ask_batch import build, start, told  # noqa: F401 (build is a fixture)
from tests.test_exception_decisions import env  # noqa: F401 (env is a fixture)
from tests.test_po import asker, start_build

pytestmark = pytest.mark.usefixtures("repo_hooks_run")

DECISIONS = ".moshpit/decisions.md"
NOT_SAVED = "the decision was not saved: git commit failed"
QUESTION = {"gate": "question", "title": "Which colour?", "payload": {"question": "Which colour?"}}
STUCK = {"gate": "stuck", "title": "Which size?", "payload": {"question": "Which size?"}}
BATCH = {"gate": "stuck", "title": "Which shape?", "run_id": "RUN-1",
         "payload": {"question": "Which shape?", "number": 1, "suggested_answer": "Round"}}
PROPOSAL = {"gate": "proposal", "title": "Add a widget list", "payload": {"title": "a widget list", "kind": "add"}}
CASES = {
    "question-answered": (QUESTION, "answer", {"answer": "Green"}, "answered"),
    "question-rejected": (QUESTION, "reject", {}, "rejected"),
    "stuck-answered": (STUCK, "answer", {"answer": "Small"}, "answered"),
    "batch-rejected": (BATCH, "reject", {}, "rejected"),
    "proposal-approved": (PROPOSAL, "approve", {}, "approved"),
    "proposal-rejected": (PROPOSAL, "reject", {}, "rejected"),
}


@pytest.mark.parametrize("case", CASES)
def test_a_failed_decision_commit_is_reported_and_leaves_nothing_behind(env, case):
    f = env
    gate, outcome, kw, status = CASES[case]
    before = (f.repo / DECISIONS).read_bytes()
    heard: list[str] = []

    async def listen(client, text, tools):
        heard.append(text)

    f.script.on["lead"] = listen
    a = open_gate(f.c.app, **gate)
    refuse_commit_of(f.repo, DECISIONS)
    done = f.ok(f.decide(a["id"], outcome, **kw))
    if case == "proposal-approved":  # an accepted proposal still goes to the lead
        f.until(lambda: any(f"accepted advisor proposal {a['id']}" in t for t in heard), "lead told")
    assert done["status"] == status
    assert done["effects"]["decision_error"] == f"{status}, but {NOT_SAVED}"
    assert (f.repo / DECISIONS).read_bytes() == before
    check_left_clean(f, done, step="decision")
    assert recorded_rows(f) == []


def test_a_committed_decision_stays_when_the_audit_row_fails(env):
    f = env
    a = open_gate(f.c.app, **QUESTION)
    audit_of_decision_fails(f)
    done = f.ok(f.decide(a["id"], "answer", answer="Green"))
    assert "decisions file but not in the database" in done["effects"]["decision_error"]
    on_disk = (f.repo / DECISIONS).read_bytes()
    assert b"Which colour?" in on_disk and committed(f, DECISIONS) == on_disk
    check_left_clean(f, done, step="decision")


def test_of_two_answers_the_saved_one_stays_when_the_other_fails(env):
    f = env
    a = open_gate(f.c.app, gate="stuck", title="Two questions",
                  payload={"questions": [{"question": "First one?"}, {"question": "Second one?"}]})
    hook = f.repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\nif git diff --cached | grep -q '^+.*Second one'; then exit 1; fi\n")
    hook.chmod(0o755)
    done = f.ok(f.decide(a["id"], "answer", answer={"First one?": "Yes", "Second one?": "No"}))
    on_disk = (f.repo / DECISIONS).read_bytes()
    assert b"First one?" in on_disk and b"Second one?" not in on_disk and committed(f, DECISIONS) == on_disk
    assert done["effects"]["decision_error"] == f"answered, but {NOT_SAVED}"
    assert len(done["effects"]["decisions"]) == 1
    assert [r["object_id"] for r in recorded_rows(f)] == done["effects"]["decisions"]
    check_left_clean(f, done, step="decision")


def test_the_asking_run_gets_the_answer_when_the_decision_is_not_saved(build_api):
    client, f = build_api(auto_review=False)
    with client:
        cancel, listing = start_build(f, asker(True), autonomy="autonomous")
        q = f.until(lambda: f.get("/inbox").json()["questions"], "question raised")[0]
        f.wait_task(listing, "review")
        refuse_commit_of(f.repo, DECISIONS)
        done = f.ok(f.decide(q["id"], "answer", answer="Yes, at once"))
        assert done["effects"]["decision_error"] == f"answered, but {NOT_SAVED}"
        f.wait_task(cancel, "review")
        text = next(c for c in f.sdk.clients if getattr(c, "answer_text", None)).answer_text
        assert "Yes, at once" in text and "None" not in text and "D-" not in text


def test_the_asking_run_hears_of_a_rejected_batch_question_when_the_decision_is_not_saved(build):
    f = build
    q = min(start(f), key=lambda a: a["payload"]["number"])
    refuse_commit_of(f.repo, DECISIONS)
    done = f.ok(f.decide(q["id"], "reject", note="not needed"))
    assert done["effects"]["decision_error"] == f"rejected, but {NOT_SAVED}"
    f.until(lambda: any("Q-1" in t and "not needed" in t for t in told(f)), "rejection told")
