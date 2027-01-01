"""The merge step reads the local rules again at the claim, and takes over a pull request that a person merged."""

import pytest

from moshpit.flow import github_main, github_merge, po
from moshpit.gates.errors import GateError
from tests.test_flow import build_flow  # noqa: F401  (build_flow is a fixture)
from tests.test_github_merge import done, m, pull, sql  # noqa: F401  (m is a fixture)
from tests.test_pr_ready import app  # noqa: F401  (app is a fixture)
from tests.test_push_caller import forge, needs_sandbox  # noqa: F401  (forge is a fixture)
from tests.test_push_task import run_git

pytestmark = needs_sandbox


def untracked_file(m):
    (m.app.f.repo / "add.py").write_text("a person's file\n")


def nothing_claimed(m):
    assert not m.merge_calls() and m.log() == [] and dict(m.row()) == {"status": "review", "forge_state": "pr_ready"}


def test_a_file_in_the_way_of_the_merge_is_refused_before_github_is_asked(m):
    untracked_file(m)
    with pytest.raises(GateError) as e:
        m.step()
    assert e.value.code == "MERGE_BLOCKED" and [end for end, _ in m.calls] == ["pull"]
    nothing_claimed(m)


def gate(status):
    return lambda m: sql(m, f"UPDATE approval SET status = '{status}' WHERE gate = 'merge'")


def newer_review_asks_for_changes(m):
    sql(m, "INSERT INTO review (project_id, uid, task_id, verdict, created_at) SELECT project_id, 'newer', task_id,"
           " 'changes', '2999-01-01' FROM review_post")


def forge_section(remote=None, **over):
    def change(m):
        from tests.test_open_pr import FORGE, configure

        configure(m.app.data, "demo", m.app.key, forge={**FORGE, **over}, **({"remote": remote} if remote else {}))

    return change


def newer_commit(m):
    folder = m.app.f.sql("SELECT worktree_path FROM task WHERE id = ?", m.tid)[0]["worktree_path"]
    run_git(folder, "commit", "-q", "--allow-empty", "-m", "newer")


def newer_commit_with_its_own_gate(m):
    newer_commit(m)
    head = m.app.head(m.tid)
    sql(m, f"UPDATE approval SET payload = json_set(payload, '$.head', '{head}') WHERE gate = 'merge'")
    sql(m, f"UPDATE test_result SET commit_sha = '{head}'")


def main_moves(m):
    run_git(m.app.f.repo, "commit", "-q", "--allow-empty", "-m", "another local merge")


# what happens while GitHub is read -> the code of the refusal, or None: no claim this time
DURING_THE_READS = {
    "a person reverses the gate": (gate("rejected"), "GATE_REQUIRED"),
    "the gate is withdrawn": (gate("withdrawn"), "GATE_REQUIRED"),
    "a newer review asks for changes": (newer_review_asks_for_changes, "REVIEW_CHANGES"),
    "the forge section is no longer approved": (forge_section(approved=None), None),
    "another repository": (forge_section(remote="git@github.com:acme/other.git"), None),
    "the project goes to supervised": (lambda m: sql(m, "UPDATE project SET autonomy = 'supervised'"), None),
    "a new commit on the branch": (newer_commit, "BRANCH_MOVED"),
    "a new commit with a gate of its own": (newer_commit_with_its_own_gate, None),
    "a file in the way": (untracked_file, "MERGE_BLOCKED"),
    "main moves": (main_moves, None),
}


@pytest.mark.parametrize(("change", "code"), DURING_THE_READS.values(), ids=DURING_THE_READS)
def test_the_rules_are_read_again_when_the_merge_is_claimed(m, change, code):
    m.step()
    m.before["branch"] = lambda: change(m)  # one of the last reads
    if code:
        with pytest.raises(GateError) as e:
            m.step(later=120)
        assert e.value.code == code
    else:
        assert m.step(later=120) == github_merge.Step("wait", "changed")
    nothing_claimed(m)


def test_a_yes_for_no_checks_that_is_taken_back_during_the_reads_does_not_merge(m):
    from tests.test_open_pr import FORGE

    forge_section(no_checks=FORGE["approved"])(m)
    m.runs.clear()
    m.step()
    m.before["branch"] = lambda: forge_section()(m)
    assert m.step(later=120) == github_merge.Step("wait", "changed")
    nothing_claimed(m)


def test_the_rules_are_read_again_for_the_main_that_was_taken(m):
    repo = m.app.f.repo

    def take_main():  # GitHub's main turned branch deletion off, with a decision
        with (repo / ".moshpit" / "project.yaml").open("a") as f:
            f.write("branches: {delete_merged: false, decision: D-12}\n")
        (repo / ".moshpit" / "decisions.md").write_text(
            po.HEAD + "\n### D-12: Keep merged branches?\n- Answer: Yes.\n")
        run_git(repo, "add", "-f", ".moshpit/project.yaml", ".moshpit/decisions.md")
        run_git(repo, "commit", "-q", "-m", "keep branches")
        run_git(repo, "push", "-q", "-f", str(m.app.server), "main:main")
        return {"outcome": "taken", "commit": run_git(repo, "rev-parse", "main")}

    class Quiet(github_merge.Memory):  # the quiet time is over
        def unchanged_for(self, tid, snapshot):
            return 120

    taken = []
    with m.app.flow.conn() as c:
        project = m.app.flow.project(c, "demo")

        def take():  # first the new main, after the merge call the real one
            if not taken:
                taken.append(take_main())
                return taken[0]
            return github_main.take(c, project, bus=m.app.flow.bus)

        # the settings on main changed, so the flow runs the merge check again before the step merges
        got = m.app.flow._merge_on_checked_main(c, "demo", m.tid, lambda: {"step": github_merge.step(
            c, project, m.tid, bus=m.app.flow.bus, memory=Quiet(), runner=m, actor_type="human", actor_id="owner",
            auto_review=True, take_main=take)})["step"]
    assert got == github_merge.Step("done", "merged") and run_git(repo, "branch", "--list", f"task/{m.tid}")


def test_a_merged_pull_request_is_taken_over_when_main_already_has_it(m):
    """The branch then changes nothing against main, so it is not compared with what the gate showed."""
    sql(m, """UPDATE task SET owns = '["docs"]'""")
    sql(m, """UPDATE approval SET payload = json_set(payload, '$.outside_owns', json('["add.py"]')) WHERE gate = 'merge'""")
    m.merge()
    with m.app.flow.conn() as c:
        github_main.take(c, m.app.flow.project(c, "demo"), bus=m.app.flow.bus)
    assert m.step() == github_merge.Step("done", "merged") and not m.merge_calls()
    done(m)


# a person merged the pull request -> the step's answer, or the code of the refusal
MERGED_BUT = {
    "another head": (pull(head={"sha": "b" * 40}), ("stop", "merged_head")),
    "another base": (pull(base={"ref": "release"}), ("stop", "merged_base")),
    "the gate is withdrawn": (gate("withdrawn"), "GATE_REQUIRED"),
    "the gate names another commit": (lambda m: sql(
        m, f"UPDATE approval SET payload = json_set(payload, '$.head', '{'b' * 40}') WHERE gate = 'merge'"),
        ("stop", "merged_head")),
    "the review asked for changes": (newer_review_asks_for_changes, "REVIEW_CHANGES"),
}


@pytest.mark.parametrize(("change", "answer"), MERGED_BUT.values(), ids=MERGED_BUT)
def test_a_merged_pull_request_is_not_taken_over_without_the_approval(m, change, answer):
    m.merge()
    change(m)
    if isinstance(answer, str):
        with pytest.raises(GateError) as e:
            m.step()
        assert e.value.code == answer
    else:
        assert m.step() == github_merge.Step(*answer)
    nothing_claimed(m)


def test_a_task_that_changes_while_a_merged_pull_request_is_taken_over_is_looked_at_again(m):
    m.merge()
    m.before["pull"] = lambda: sql(m, "UPDATE task SET forge_state = 'pr_open'")
    assert m.step() == github_merge.Step("wait", "changed") and m.log() == []


def test_a_pull_request_merged_during_the_reads_is_taken_over_by_the_next_step(m):
    m.step()
    merged = {"merged": True, "state": "closed", "merge_commit_sha": "c" * 40}
    m.before["branch"] = lambda: m.before.update(pull=lambda: m.pull.update(merged))  # the read right before the claim
    assert m.step(later=120) == github_merge.Step("wait", "changed")
    nothing_claimed(m)


def test_a_waiting_task_writes_no_audit_row_for_an_ignored_branch_opt_out(m):
    repo = m.app.f.repo
    with (repo / ".moshpit" / "project.yaml").open("a") as f:
        f.write("branches: {delete_merged: false}\n")
    run_git(repo, "commit", "-q", "-am", "opt out")
    run_git(repo, "push", "-q", "-f", str(m.app.server), "main:main")

    def rows():
        return len(m.app.f.sql("SELECT 1 FROM audit_event WHERE action = 'branch opt-out ignored'"))

    m.step()
    m.step(later=1)
    assert rows() == 0
    assert m.step(later=120).outcome == "done" and rows() == 1
