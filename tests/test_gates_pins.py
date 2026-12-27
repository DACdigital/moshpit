"""Tags made after a gate must not stand in for a branch: the merge, the reopened gate, the merge check and the
reviewer prompt all use commit ids (or refs/heads/...)."""

import re
import subprocess

import pytest

from moshpit import sync
from moshpit.flow import checks, gitio
from moshpit.gates.errors import GateError
from moshpit.loader import LoadError
from moshpit.worktree import WorktreeError, WorktreeManager
from tests.conftest import init_repo, run_git
from tests.flow_env import GOOD_ADD, commit_in
from tests.test_flow import build_flow, build_one  # noqa: F401  (fixture)
from tests.test_gates_changed import _edit_rules, _gates_builder, _raw_merge_gate, _to_merge_request

SHA = r"[0-9a-f]{40}"


def _sha(f, ref):
    return f.git("rev-parse", f"refs/heads/{ref}").strip()


# the merge takes the branch head the gate pins, whatever a tag says ---------------------------

def test_a_tag_named_like_the_task_branch_made_after_the_gate_does_not_stand_in_for_it_at_merge(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(lambda t: t))
    branch = f.task(tid)["branch"]
    head = _sha(f, branch)
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    f.git("tag", branch, "refs/heads/main")  # `task/T-1` now names main's head
    f.ok(f.decide(a["id"]))
    f.git("merge-base", "--is-ancestor", head, "refs/heads/main")  # the branch commit was merged
    assert f.approvals("merge") == []  # the gate was not reopened


# a reopened gate pins the branch and main, not the tags ----------------------------------------

def test_a_reopened_gate_pins_the_branch_head_and_main_when_tags_use_their_names(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(_edit_rules))
    branch = f.task(tid)["branch"]
    head, main = _sha(f, branch), _sha(f, "main")
    a = _raw_merge_gate(f, tid)  # no head in the payload: approving it reopens the gate
    f.git("tag", branch, "refs/heads/main")
    f.git("tag", "main", f"refs/heads/{branch}")
    f.ok(f.decide(a["id"]))
    p = f.until(lambda: f.approvals("merge"), "the new gate")[0]["payload"]
    assert p["head"] == head and p["reviewed"] is True and p["main_head"] == main
    assert p["gates_changed"]


# the merge check merges the commits it is given ------------------------------------------------

def _merge_check_repo(tmp_path):
    repo = init_repo(tmp_path / "r")
    for name in ("task/T-1", "task/T-2"):
        wt = tmp_path / "wt" / name.split("/")[1]
        run_git(repo, "worktree", "add", "-q", "-b", name, str(wt))
    return repo


def _add(wt, name, body):
    (wt / name).write_text(body)
    run_git(wt, "add", name)
    run_git(wt, "commit", "-q", "-m", f"add {name}")


def _commit_off(repo, base, name, body):
    """A commit on top of `base` that writes `name`; no branch moves. Made with a scratch index."""
    idx = repo / ".git" / "scratch-index"
    env = {"GIT_INDEX_FILE": str(idx), "PATH": "/usr/bin:/bin"}
    git = ["git", "-C", str(repo)]
    subprocess.run([*git, "read-tree", base], check=True, env=env)
    blob = subprocess.run([*git, "hash-object", "-w", "--stdin"], input=body, capture_output=True, text=True,
                          check=True).stdout.strip()
    subprocess.run([*git, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}"], check=True, env=env)
    tree = subprocess.run([*git, "write-tree"], capture_output=True, text=True, check=True, env=env).stdout.strip()
    idx.unlink()
    return run_git(repo, "commit-tree", tree, "-p", base, "-m", "tag target")


def _project(repo):
    return {"repo_path": str(repo), "main_branch": "main"}


def _task(tmp_path, n):
    return {"id": f"T-{n}", "branch": f"task/T-{n}", "worktree_path": str(tmp_path / "wt" / f"T-{n}")}


def test_the_merge_check_uses_the_main_commit_it_is_given_not_a_tag_named_main(tmp_path):
    repo = _merge_check_repo(tmp_path)
    main = run_git(repo, "rev-parse", "refs/heads/main")
    _add(tmp_path / "wt" / "T-1", "a.txt", "one\n")
    head = run_git(repo, "rev-parse", "refs/heads/task/T-1")
    run_git(repo, "tag", "main", _commit_off(repo, main, "a.txt", "two\n"))  # a tag that clashes with the branch
    out = checks.merged_with_main(_project(repo), _task(tmp_path, 1), test=None, main_sha=main, head_sha=head)
    assert out["ok"], out


def test_the_merge_check_resolves_main_by_ref_when_a_tag_is_named_main(tmp_path):
    repo = _merge_check_repo(tmp_path)
    main = run_git(repo, "rev-parse", "refs/heads/main")
    _add(tmp_path / "wt" / "T-1", "a.txt", "one\n")
    run_git(repo, "tag", "main", _commit_off(repo, main, "a.txt", "two\n"))
    out = checks.merged_with_main(_project(repo), _task(tmp_path, 1), test=None)
    assert out["ok"], out


def test_the_merge_check_resolves_the_branch_by_ref_when_a_tag_is_named_like_it(tmp_path):
    repo = _merge_check_repo(tmp_path)
    old = run_git(repo, "rev-parse", "refs/heads/main")
    _add(tmp_path / "wt" / "T-1", "a.txt", "one\n")
    run_git(repo, "tag", "task/T-1", _commit_off(repo, old, "README.md", "tag side\n"))
    (repo / "README.md").write_text("main side\n")  # main moves on and now clashes with the tag's commit
    run_git(repo, "commit", "-qam", "main moves", "--allow-empty")
    out = checks.merged_with_main(_project(repo), _task(tmp_path, 1), test=None)
    assert out["ok"], out


def test_the_merge_check_merges_the_extra_branches_by_ref_not_by_a_tag(tmp_path):
    repo = _merge_check_repo(tmp_path)
    main = run_git(repo, "rev-parse", "refs/heads/main")
    _add(tmp_path / "wt" / "T-1", "a.txt", "one\n")
    _add(tmp_path / "wt" / "T-2", "b.txt", "two\n")
    run_git(repo, "tag", "task/T-2", _commit_off(repo, main, "a.txt", "clash\n"))  # clashes with T-1's a.txt
    out = checks.merged_with_main(_project(repo), _task(tmp_path, 1), test=None, acceptance_spec={"extra": ["task/T-2"]})
    assert out["ok"], out


def test_the_merge_check_merges_the_pinned_main_not_the_main_of_now(tmp_path):
    repo = _merge_check_repo(tmp_path)
    main = run_git(repo, "rev-parse", "refs/heads/main")
    _add(tmp_path / "wt" / "T-1", "a.txt", "one\n")
    head = run_git(repo, "rev-parse", "refs/heads/task/T-1")
    (repo / "later.txt").write_text("main moved after the pin\n")  # main moves on after the gate pinned it
    run_git(repo, "add", "later.txt")
    run_git(repo, "commit", "-q", "-m", "later")
    out = checks.merged_with_main(_project(repo), _task(tmp_path, 1), test=["test", "!", "-e", "later.txt"], main_sha=main, head_sha=head)
    assert out["ok"], out


def test_the_merge_check_merges_the_pinned_branch_head_not_the_branch_of_now(tmp_path):
    repo = _merge_check_repo(tmp_path)
    main = run_git(repo, "rev-parse", "refs/heads/main")
    _add(tmp_path / "wt" / "T-1", "a.txt", "one\n")
    head = run_git(repo, "rev-parse", "refs/heads/task/T-1")
    _add(tmp_path / "wt" / "T-1", "after.txt", "the agent kept working\n")  # the branch moves after the pin
    test = ["sh", "-c", "test -e a.txt && test ! -e after.txt"]
    out = checks.merged_with_main(_project(repo), _task(tmp_path, 1), test=test, main_sha=main, head_sha=head)
    assert out["ok"], out


# a ref that is not a commit is refused at every site that reads a branch id ---------------------

def _bad_branch(repo, kind):
    """refs/heads/bad pointing at a tree or an annotated tag object (git itself would refuse to write it)."""
    if kind == "tree":
        sha = run_git(repo, "rev-parse", "HEAD^{tree}")
    else:
        run_git(repo, "tag", "-a", "-m", "t", "annotated", "HEAD")
        sha = run_git(repo, "rev-parse", "refs/tags/annotated")
        run_git(repo, "tag", "-d", "annotated")
    (repo / ".git" / "refs" / "heads" / "bad").write_text(sha + "\n")
    return "bad"


@pytest.mark.parametrize("kind", ["tree", "tag"])
def test_branch_sha_refuses_a_ref_that_is_not_a_commit(repo, kind):
    with pytest.raises(GateError):
        gitio.branch_sha(repo, _bad_branch(repo, kind))


@pytest.mark.parametrize("kind", ["tree", "tag"])
def test_the_committed_gates_read_refuses_a_main_ref_that_is_not_a_commit(repo, kind):
    with pytest.raises(LoadError):
        sync.committed_gates(repo, _bad_branch(repo, kind))


@pytest.mark.parametrize("kind", ["tree", "tag"])
def test_a_new_worktree_is_refused_when_the_main_ref_is_not_a_commit(repo, kind):
    mgr = WorktreeManager(repo, "wts", main_branch=_bad_branch(repo, kind))
    with pytest.raises(WorktreeError):
        mgr.create("T-1")


# the reviewer prompt and what it quotes use ids -------------------------------------------------

def _reviewer(f, prompts):
    async def reviewer(client, text, tools):
        prompts.append(text)
        found = [{"severity": "advisory", "file": "extra_outside.py", "line": 1, "text": "belongs here"}]
        await tools.review_report("approve", "ok", found if "extra_outside.py" in text else [])  # a report must name them

    f.script.on["reviewer"] = reviewer


def test_the_reviewer_prompt_names_commit_ids_and_tags_do_not_change_what_it_quotes(build_flow):
    f = build_flow
    prompts: list[str] = []
    _reviewer(f, prompts)
    tid = build_one(f, {"add.py": GOOD_ADD, "extra_outside.py": "x = 1\n"})[0]
    branch = f.task(tid)["branch"]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "first review")
    spec = ".moshpit/specs/R-1.md"
    commit_in(f.repo, {spec: (f.repo / spec).read_text() + "\n3. NEWCRITERION holds.\n"}, "spec changed on main")
    main, head = _sha(f, "main"), _sha(f, branch)
    f.git("tag", "main", head)  # `main` names the branch head, which has extra_outside.py and the old spec
    f.git("tag", branch, main)  # the branch name names main's head
    n = len(prompts)
    f.ok(f.post(f"/tasks/{tid}/review/start"), 201)
    f.until(lambda: len(prompts) > n, "second review")
    p = prompts[-1]
    cmds = re.findall(r"git (?:diff|log) ([^\s`]+)", p)
    assert f"{main}...{head}" in cmds, cmds
    assert all(re.fullmatch(rf"{SHA}\.\.\.?{SHA}", c) for c in cmds), cmds  # no bare branch name
    assert branch not in p
    assert "NEWCRITERION" in p and "older copy" in p  # the spec on the real main, the older copy on the branch
    outside = re.search(r"outside the task's owns: ([^\n]*?)\. For each", p)
    assert outside and outside.group(1) == "extra_outside.py"
    code_map = p.split("What main has now", 1)[1].split("Stay in a small context", 1)[0]
    assert "extra_outside.py" not in code_map  # the map is main's, not the branch's


def _tags_swap_main_and_branch(f, branch):
    main, head = _sha(f, "main"), _sha(f, branch)
    f.git("tag", "main", head)
    f.git("tag", branch, main)


def test_a_review_report_must_name_the_outside_file_even_when_tags_hide_it(build_flow):
    f = build_flow
    prompts: list[str] = []
    _reviewer(f, prompts)
    tid = build_one(f, {"add.py": GOOD_ADD, "extra_outside.py": "x = 1\n"})[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "first review")
    _tags_swap_main_and_branch(f, f.task(tid)["branch"])
    refused: list[str] = []

    async def careless(client, text, tools):
        try:
            await tools.review_report("approve", "ok", [])  # names no outside file
        except ValueError as e:
            refused.append(str(e))

    f.script.on["reviewer"] = careless
    f.ok(f.post(f"/tasks/{tid}/review/start"), 201)
    f.until(lambda: refused, "report refused")
    assert "extra_outside.py" in refused[0]


def test_the_merge_gate_lists_the_outside_file_even_when_tags_hide_it(build_flow):
    f = build_flow
    prompts: list[str] = []
    _reviewer(f, prompts)
    tid = build_one(f, {"add.py": GOOD_ADD, "extra_outside.py": "x = 1\n"})[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "first review")
    _tags_swap_main_and_branch(f, f.task(tid)["branch"])
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert a["payload"]["outside_owns"] == ["extra_outside.py"]


def test_the_attribution_log_command_in_the_reviewer_prompt_names_commit_ids(build_flow, tmp_path, monkeypatch):
    cfg = tmp_path / "user.yaml"
    cfg.write_text("hygiene:\n  no_ai_attribution: true\n")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    f = build_flow
    prompts: list[str] = []
    _reviewer(f, prompts)
    build_one(f)
    f.until(lambda: prompts, "review")
    logs = re.findall(r"git log ([^\s`]+)", prompts[0])
    assert logs and all(re.fullmatch(rf"{SHA}\.\.{SHA}", c) for c in logs), logs


# a deleted branch is not replaced by the tag refs/tags/refs/heads/<name> ----------------------

def _main_deleted_and_shadowed(repo):
    run_git(repo, "checkout", "-q", "-b", "other")
    run_git(repo, "tag", "refs/heads/main")  # refs/tags/refs/heads/main: `refs/heads/main` resolves to it
    run_git(repo, "branch", "-D", "main")
    assert run_git(repo, "rev-parse", "--verify", "--quiet", "refs/heads/main")  # plain rev-parse is fooled


def test_branch_sha_does_not_fall_back_to_a_tag_when_the_branch_is_gone(repo):
    _main_deleted_and_shadowed(repo)
    with pytest.raises(GateError):
        gitio.branch_sha(repo, "main")


def test_committed_gates_does_not_fall_back_to_a_tag_when_main_is_gone(repo):
    _main_deleted_and_shadowed(repo)
    with pytest.raises(LoadError):
        sync.committed_gates(repo, "main")


def test_a_new_worktree_does_not_start_from_a_tag_when_main_is_gone(repo):
    _main_deleted_and_shadowed(repo)
    with pytest.raises(WorktreeError):
        WorktreeManager(str(repo), "wt", "main").create("T-9")


def test_a_merge_check_that_ran_no_tests_does_not_say_that_they_passed(tmp_path):
    repo = _merge_check_repo(tmp_path)
    _add(tmp_path / "wt" / "T-1", "a.txt", "one\n")
    assert checks.merged_with_main(_project(repo), _task(tmp_path, 1), test=None) == {"ok": True, "reason": "merged"}
