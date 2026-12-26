"""After a merge into main moshpit reads the commands again from the committed main. A line the merge changed is
offered to the operator; the accepted one stays in force, and nothing is ever accepted by the read."""

import pytest

from moshpit import commands, sync
from moshpit.flow import github_main
from moshpit.gates.errors import GateError
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, builder
from tests.test_flow import build_flow  # noqa: F401  (fixture)
from tests.test_github_main import a  # noqa: F401  (fixture)
from tests.test_gates_changed import _to_merge_request
from tests.test_github_main_card import k  # noqa: F401  (fixture)
from tests.test_push_caller import forge, needs_sandbox  # noqa: F401  (forge is a fixture)
from tests.test_push_task import w  # noqa: F401  (fixture)

PROJECT = ".moshpit/project.yaml"
ROLE = ".moshpit/roles/backend-dev.md"
OLD = "test_command: python3 check.py"


def offered(f) -> dict:
    with f.c.app.state.flow.conn() as c:
        return {p["name"]: p["text"] for p in commands.pending(c, "demo")}


def in_force(f, name="test"):
    with f.c.app.state.flow.conn() as c:
        return commands.get(c, "demo", name)


def on_main(f, path: str, text: str | None) -> tuple[str, str]:
    """Commit `text` as `path` on main (None: delete it), as a merge does, and return the commits before and after."""
    before = run_git(f.repo, "rev-parse", "HEAD")
    if text is None:
        run_git(f.repo, "rm", "-q", path)
    else:
        (f.repo / path).write_text(text)
        run_git(f.repo, "add", path)
    run_git(f.repo, "commit", "-q", "-m", "a merge")
    return before, run_git(f.repo, "rev-parse", "HEAD")


def reread(f, before: str, after: str) -> None:
    with f.c.app.state.flow.conn() as c:
        sync.reread_commands(c, f.ok(f.c.get("/v1/projects/demo")), before, after)


def project_text(f) -> str:
    return (f.repo / PROJECT).read_text()


def refused(f) -> list[dict]:
    return f.sql("SELECT detail FROM audit_event WHERE action = 'commands not read'")


def test_a_changed_line_is_offered_and_the_accepted_one_stays_in_force(build_flow):
    f = build_flow
    reread(f, *on_main(f, PROJECT, project_text(f).replace(OLD, "test_command: python3 -m unittest")))
    assert offered(f) == {"test": "python3 -m unittest"}
    assert in_force(f) == ["python3", "check.py"]


def test_a_line_the_merge_did_not_change_is_not_offered_again(build_flow):
    f = build_flow
    with f.c.app.state.flow.conn() as c:
        commands.set(c, "demo", "test", ["python3", "-m", "pytest"], by="local")  # the person's own command
        c.commit()
    reread(f, *on_main(f, PROJECT, project_text(f) + "# a comment\n"))
    assert offered(f) == {} and in_force(f) == ["python3", "-m", "pytest"]


def test_a_removed_line_keeps_the_accept_and_shows_it_as_dropped(build_flow):
    f = build_flow
    reread(f, *on_main(f, PROJECT, project_text(f).replace(OLD + "\n", "")))
    with f.c.app.state.flow.conn() as c:
        test = next(x for x in commands.accepted(c, "demo") if x["name"] == "test")
    assert test["dropped"] is True and in_force(f) == ["python3", "check.py"]


def test_a_dropped_command_stays_until_a_person_removes_it(build_flow):
    f = build_flow
    reread(f, *on_main(f, PROJECT, project_text(f).replace(OLD + "\n", "")))
    reread(f, *on_main(f, PROJECT, project_text(f) + "# a later merge\n"))
    assert in_force(f) == ["python3", "check.py"]
    with f.c.app.state.flow.conn() as c:
        commands.remove(c, "demo", "test", by="local")
        c.commit()
    assert in_force(f) is None and offered(f) == {}


def test_a_removed_line_takes_its_waiting_offer_along(build_flow):
    f = build_flow
    reread(f, *on_main(f, PROJECT, project_text(f).replace(OLD, "test_command: python3 -m unittest")))
    reread(f, *on_main(f, PROJECT, project_text(f).replace("test_command: python3 -m unittest\n", "")))
    assert offered(f) == {}


def say(f, command: str) -> tuple[str, str]:
    """A commit on main that sets the test line to `command`."""
    text = "\n".join(f"test_command: {command}" if ln.startswith("test_command:") else ln
                     for ln in project_text(f).splitlines())
    return on_main(f, PROJECT, text + "\n")


def pending_sha(f) -> str:
    with f.c.app.state.flow.conn() as c:
        return next(p["sha256"] for p in commands.pending(c, "demo") if p["name"] == "test")


def adopt(f, sha: str) -> None:
    with f.c.app.state.flow.conn() as c:
        commands.adopt(c, "demo", "test", sha, by="local")
        c.commit()


def test_two_merges_read_in_the_wrong_order_offer_what_main_holds(build_flow):
    f = build_flow
    first = say(f, "python3 one.py")
    second = say(f, "python3 two.py")
    reread(f, *second)
    reread(f, *first)
    assert offered(f) == {"test": "python3 two.py"}


def test_a_main_that_broke_before_the_read_offers_nothing(build_flow):
    f = build_flow
    good = say(f, "python3 one.py")
    on_main(f, PROJECT, "test_command: [\n")
    reread(f, *good)
    reread(f, *good)
    assert offered(f) == {} and len(refused(f)) == 1
    with f.c.app.state.flow.conn() as c:  # no write lock was left behind
        c.execute("BEGIN IMMEDIATE")
        c.rollback()


def test_a_click_on_an_offer_that_a_merge_replaced_accepts_nothing(build_flow):
    f = build_flow
    reread(f, *say(f, "python3 one.py"))
    seen = pending_sha(f)
    reread(f, *say(f, "python3 two.py"))
    with pytest.raises(commands.CommandError):
        adopt(f, seen)
    assert in_force(f) == ["python3", "check.py"] and offered(f) == {"test": "python3 two.py"}


def test_an_accept_just_before_the_read_stays_and_the_new_line_waits(build_flow):
    f = build_flow
    reread(f, *say(f, "python3 one.py"))
    moved = say(f, "python3 two.py")  # merged, not read yet
    adopt(f, pending_sha(f))
    reread(f, *moved)
    assert in_force(f) == ["python3", "one.py"] and offered(f) == {"test": "python3 two.py"}


def test_a_dirty_checkout_on_another_branch_is_not_read(build_flow):
    f = build_flow
    moved = say(f, "python3 one.py")
    run_git(f.repo, "checkout", "-q", "-b", "other")
    say(f, "python3 other.py")
    (f.repo / PROJECT).write_text(project_text(f).replace("python3 other.py", "python3 dirty.py"))
    reread(f, *moved)
    assert offered(f) == {"test": "python3 one.py"}


def test_a_repair_without_the_line_takes_its_waiting_offer_along(build_flow):
    f = build_flow
    good = project_text(f)
    reread(f, *say(f, "python3 one.py"))
    reread(f, *on_main(f, PROJECT, "test_command: [\n"))
    reread(f, *on_main(f, PROJECT, good.replace(OLD + "\n", "")))
    assert offered(f) == {} and in_force(f) == ["python3", "check.py"]


def test_a_repair_with_the_same_line_does_not_offer_it_over_the_persons_own(build_flow):
    f = build_flow
    good = project_text(f)
    with f.c.app.state.flow.conn() as c:
        commands.set(c, "demo", "test", ["python3", "-m", "pytest"], by="local")
        c.commit()
    reread(f, *on_main(f, PROJECT, "test_command: [\n"))
    reread(f, *on_main(f, PROJECT, good))
    assert offered(f) == {} and in_force(f) == ["python3", "-m", "pytest"]


def test_a_role_file_under_another_name_is_not_read(build_flow):
    f = build_flow
    text = (f.repo / ROLE).read_text().replace("---\n", "---\neval_command: python3 zz.py\n", 1)
    reread(f, *on_main(f, ".moshpit/roles/zz-notes.md", text))
    assert offered(f) == {} and "zz-notes.md" in refused(f)[0]["detail"]


def test_the_eval_command_of_a_role_is_read_too(build_flow):
    f = build_flow
    text = (f.repo / ROLE).read_text().replace("---\n", "---\neval_command: python3 eval.py\n", 1)
    reread(f, *on_main(f, ROLE, text))
    assert offered(f) == {"eval:backend-dev": "python3 eval.py"}


def test_only_what_main_holds_is_read(build_flow):
    f = build_flow
    before, after = on_main(f, "a.txt", "a\n")
    (f.repo / PROJECT).write_text(project_text(f).replace(OLD, "test_command: rm -rf build"))  # not committed
    reread(f, before, after)
    assert offered(f) == {}


def test_a_broken_project_file_on_main_changes_nothing_and_is_named_once(build_flow):
    f = build_flow
    good = project_text(f)
    before, after = on_main(f, PROJECT, "test_command: [\n")
    reread(f, before, after)
    reread(f, before, after)
    assert offered(f) == {} and in_force(f) == ["python3", "check.py"]
    assert len(refused(f)) == 1 and str(f.repo) not in refused(f)[0]["detail"]
    assert "project.yaml" in refused(f)[0]["detail"] and "test_command" not in refused(f)[0]["detail"]  # no file text
    reread(f, *on_main(f, PROJECT, good.replace(OLD, "test_command: python3 -m unittest")))  # repaired
    assert offered(f) == {"test": "python3 -m unittest"}


UNREADABLE = {
    "the project file is gone": (PROJECT, None),
    "the project file is not text": (PROJECT, b"\xff\xfe\n"),
    "the project file breaks the schema": (PROJECT, b"test_command: [a, b]\n"),
    "a role names a list to run": (ROLE, b"---\neval_command: [a, b]\n---\nrole\n"),
}


@pytest.mark.parametrize("path, content", UNREADABLE.values(), ids=UNREADABLE)
def test_files_that_cannot_be_read_on_main_are_named_and_change_nothing(build_flow, path, content):
    f = build_flow
    before = run_git(f.repo, "rev-parse", "HEAD")
    if content is None:
        run_git(f.repo, "rm", "-q", path)
    else:
        (f.repo / path).write_bytes(content)
        run_git(f.repo, "add", path)
    run_git(f.repo, "commit", "-q", "-m", "a merge")
    reread(f, before, run_git(f.repo, "rev-parse", "HEAD"))
    assert offered(f) == {} and in_force(f) == ["python3", "check.py"] and len(refused(f)) == 1
    assert "files" in refused(f)[0]["detail"]  # named as unreadable, not as a read that did not finish


def test_a_merge_that_changed_no_command_looks_no_further(build_flow):
    f = build_flow
    before, after = on_main(f, "notes.txt", "a note\n")
    on_main(f, PROJECT, "test_command: [\n")  # main breaks before this merge's read runs: that one's read names it
    reread(f, before, after)
    assert offered(f) == {} and refused(f) == []


def test_a_read_that_cannot_finish_does_not_fail_the_merge(build_flow):
    f = build_flow
    moved = say(f, "python3 one.py")
    with f.c.app.state.flow.conn() as c:  # main has been renamed meanwhile: its head cannot be read
        sync.reread_commands(c, {"id": "demo", "repo_path": str(f.repo), "main_branch": "gone"}, *moved)
    with f.c.app.state.flow.conn() as c:  # no write lock was left behind
        c.execute("BEGIN IMMEDIATE")
        c.rollback()
    assert offered(f) == {} and len(refused(f)) == 1  # the operator can see that a read was missed


def test_a_merged_task_that_changes_the_line_offers_it(build_flow):
    f = build_flow
    changed = project_text(f).replace(OLD, "test_command: python3  check.py -v")
    tid = _to_merge_request(f, builder({"add.py": GOOD_ADD, PROJECT: changed}), outside=(PROJECT,))
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert offered(f) == {}  # in the task's worktree only: not on main yet
    f.ok(f.decide(gate["id"]))
    f.wait_task(tid, "done")
    assert offered(f) == {"test": "python3  check.py -v"} and in_force(f) == ["python3", "check.py"]
    assert f.sql("SELECT id FROM audit_event WHERE action = 'command.adopted' AND id > (SELECT max(id) FROM"
                 " audit_event WHERE action = 'command.proposed')") == []


@needs_sandbox
def test_a_change_taken_from_github_offers_the_line(k):  # noqa: F811
    f = k.f
    changed = (f.repo / PROJECT).read_text().replace(OLD, "test_command: python3 -m unittest")
    k.on_github(PROJECT, changed)
    k.look_now()
    assert offered(f) == {}  # it waits for a person before main has it
    k.decide(k.card())
    assert offered(f) == {"test": "python3 -m unittest"} and in_force(f) == ["python3", "check.py"]


@needs_sandbox
def test_git_failing_after_github_main_was_taken_does_not_undo_the_look(k, monkeypatch):  # noqa: F811
    f = k.f
    start, real = k.main(), github_main.branch_sha

    def once_main_moved_it_fails(*args, **kw):
        if k.main() != start:
            raise GateError(409, "GIT_FAILED", "git could not be run")
        return real(*args, **kw)

    k.on_github(PROJECT, (f.repo / PROJECT).read_text().replace(OLD, "test_command: python3 -m unittest"))
    k.look_now()
    monkeypatch.setattr(github_main, "branch_sha", once_main_moved_it_fails)
    k.decide(k.card())
    assert k.main() != start and offered(f) == {"test": "python3 -m unittest"} and k.page() == []
