"""The save of an approved role: the commit, the database row, and every reason not to save.

The project is a real git repository in a temporary folder."""

import pytest

from moshpit import db, role_edit
from moshpit.gates.errors import GateError
from tests.conftest import run_git
from tests.test_prompt_edit import api  # noqa: F401
from tests.test_role_edit import FILE, LEAD, code, conn, propose, sql, state


def apply(api, p, actor_type="human"):  # noqa: F811
    with conn(api) as c:
        db.begin_write(c)
        role_edit.apply(c, {"id": "AP-1", "project_id": "demo", "agent_id": LEAD, "payload": {"new_role": p}},
                        actor_type=actor_type, actor_id="x")
        c.commit()


def synced(api):  # noqa: F811
    with conn(api) as c:
        return c.execute("SELECT synced_commit FROM project WHERE id = 'demo'").fetchone()[0]


def test_a_saved_role_is_one_commit_and_an_agent_can_have_it(api):  # noqa: F811
    before = state(api)
    p = propose(api)
    apply(api, p, actor_type="moshpit")
    head = state(api)[1]
    assert (api.repo / FILE).read_text() == p["text"] and state(api)[2] == before[2] and synced(api) == head != before[1]
    made = api.post("/v1/projects/demo/agents", json={"stage_name": "Quill", "role": "scribe"})
    assert made.status_code == 201, made.text
    assert api.post("/v1/projects/demo/sync").status_code == 200  # the loader reads what was saved
    head = state(api)[1]
    apply(api, p)  # the file already holds it: no second commit
    assert state(api)[1] == head


def test_a_save_leaves_the_synced_commit_when_other_changes_wait(api):  # noqa: F811
    old = synced(api)
    rules = api.repo / ".moshpit" / "rules" / "process.md"
    rules.write_text(rules.read_text() + "- one more\n")
    run_git(api.repo, "commit", "-q", "-m", "by hand", "--", str(rules))
    apply(api, propose(api))
    assert synced(api) == old


@pytest.mark.parametrize("actor", ["agent", "moshpit"])
def test_only_a_person_saves_a_role_with_more_rights(api, actor):  # noqa: F811
    p = propose(api, mode="build")
    before = state(api)
    assert code(lambda: apply(api, p, actor_type=actor)) == "HUMAN_ONLY" and state(api) == before
    apply(api, p)


def test_a_role_file_that_changed_after_the_proposal_is_not_saved(api):  # noqa: F811
    p = propose(api)
    (api.repo / FILE).write_text(p["text"].replace("Write short notes.", "Do anything."))
    assert code(lambda: apply(api, p)) == "ROLE_UNCOMMITTED"
    run_git(api.repo, "add", FILE)
    run_git(api.repo, "commit", "-q", "-m", "by hand")
    before = state(api)
    assert code(lambda: apply(api, p)) == "ROLE_CHANGED" and state(api) == before


def test_a_failed_save_leaves_nothing(api):  # noqa: F811
    p, before = propose(api), state(api)
    lock = api.repo / ".git" / "index.lock"
    lock.touch()
    assert code(lambda: apply(api, p)) == "ROLE_NOT_SAVED"
    lock.unlink()
    assert not (api.repo / FILE).exists() and state(api) == before
    run_git(api.repo, "checkout", "-q", "-b", "side")
    assert code(lambda: apply(api, p)) == "NOT_ON_MAIN"
    run_git(api.repo, "checkout", "-q", "main")
    sql(api, "DELETE FROM rule_set")
    assert code(lambda: apply(api, p)) == "BAD_ROLE" and state(api) == before


def test_a_link_put_in_place_after_the_proposal_is_not_followed(api, tmp_path):  # noqa: F811
    p, target = propose(api), tmp_path / "elsewhere"
    target.write_text("keep me\n")
    (api.repo / FILE).symlink_to(target)
    assert code(lambda: apply(api, p)) == "ROLE_UNREADABLE" and target.read_text() == "keep me\n"


def test_a_commit_that_does_not_hold_the_approved_text_is_refused(api):  # noqa: F811
    p, old = propose(api, prompt="Write $Id: here $ notes."), synced(api)
    (api.repo / ".git" / "info" / "attributes").write_text("*.md ident\n")  # git rewrites $Id$ on the way in
    with pytest.raises(GateError, match="does not hold the approved text"):
        apply(api, p)
    assert synced(api) == old and "scribe" not in [r[0] for r in state(api)[0]]


def test_a_text_that_git_stores_as_the_old_one_is_refused(api):  # noqa: F811
    apply(api, propose(api, prompt="Write $Id$ notes."))
    (api.repo / ".git" / "info" / "attributes").write_text("*.md ident\n")  # git stores $Id: ...$ as $Id$ again
    p, before, text = propose(api, prompt="Write $Id: here $ notes."), state(api), (api.repo / FILE).read_text()
    with pytest.raises(GateError, match="git saw no change"):
        apply(api, p)
    # not the status: git calls a file behind this attribute modified although its difference is empty
    assert state(api)[:2] == before[:2] and (api.repo / FILE).read_text() == text


def test_a_save_leaves_the_synced_commit_when_the_role_file_was_changed_by_hand(api):  # noqa: F811
    apply(api, propose(api))
    old, f = synced(api), api.repo / FILE
    f.write_text(f.read_text().replace("\nbudget:", "\neval_command: make eval\nbudget:"))
    run_git(api.repo, "commit", "-q", "-m", "by hand", "--", FILE)
    apply(api, propose(api, purpose="Other."))
    assert synced(api) == old
