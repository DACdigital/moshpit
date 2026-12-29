"""Harmless commands of an agent run without a card: the accepted test command with a verbosity flag, plain reads of
the repository, and a builder that undoes its own uncommitted change to one file. Everything next to them is asked."""

import asyncio
import os
import subprocess

import pytest

from moshpit import audit, commands, own_restore
from moshpit.workers.claude import ClaudeAdapter, PermissionResultAllow
from moshpit.workers.readonly import read_only_bash
from tests.fakes import FakeSDK
from tests.test_accepted_test_command import LINE, calls, offered, store, written  # noqa: F401  (a fixture)
from tests.test_claude_adapter import _decide, collect, spec
from tests.test_flow import build_flow  # noqa: F401  (a fixture)
from tests.waiting import until

# ---- the accepted test command -------------------------------------------------------------------

TEST = "python3 -m unittest"


@pytest.mark.parametrize("flags", ["-q", "-qq", "--quiet", "-v", "-vv", "--verbose", "--quiet -v"])
def test_the_accepted_command_runs_with_a_verbosity_flag(store, flags):  # noqa: F811
    offered(store, TEST)
    assert commands.runs_unasked(store, "p", f"{TEST} {flags}") == TEST


@pytest.mark.parametrize("asked", [
    f"{TEST}  -q", f"{TEST} -q ", f"{TEST}-q", f"{TEST}\t-q", f"{TEST} -q\nrm x", f"{TEST} -q; rm x",
    f"{TEST} -q && rm x", f"{TEST} -q > x", f"{TEST} -x", f"{TEST} -qx", f"{TEST} --quiet=1", f"{TEST} --quietly",
    f"{TEST} --junitxml=/tmp/x", f"{TEST} -q tests", f"{TEST} tests", f"{TEST} -q $(rm x)", f"{TEST} -c -q",
    f"X=1 {TEST} -q", "python3 -q -m unittest", "-q"])
def test_nothing_else_may_follow_the_accepted_command(store, asked):  # noqa: F811
    offered(store, TEST)
    # a trailing blank is trimmed, as a shell does
    expected = TEST if asked == f"{TEST} -q " else None
    assert commands.runs_unasked(store, "p", asked) == expected


def answered(f, answer):
    until(lambda: answer, "answered")
    return answer[0]


def test_a_flagged_test_command_runs_without_a_card(build_flow):  # noqa: F811
    answer, cards = calls(build_flow, {"command": f"{LINE} --quiet"})
    allowed = answered(build_flow, answer)
    assert isinstance(allowed, PermissionResultAllow) and not cards()
    assert allowed.updated_input["command"].split("\n")[1:] == [f"{LINE} --quiet"]


def rule(mode, pattern):
    return written("INSERT INTO gate_rule (project_id, uid, gate, mode, action_pattern, level, created_at)"
                   f" VALUES ('demo', 'u-r', 'risky', '{mode}', '{pattern}', 2, 't')")


def test_a_deny_that_names_the_exact_command_holds_with_a_flag(build_flow):  # noqa: F811
    _, cards = calls(build_flow, {"command": f"{LINE} -q"}, rule("deny", f"Bash({LINE})"))
    until(cards, "a card")


def test_an_ask_rule_that_names_the_exact_command_holds_with_a_flag(build_flow):  # noqa: F811
    _, cards = calls(build_flow, {"command": f"{LINE} -q"}, rule("lead", f"Bash({LINE})"))
    until(cards, "a card")


def test_a_deny_of_the_role_that_names_the_exact_command_holds_with_a_flag(build_flow):  # noqa: F811
    deny_it = written("UPDATE role SET tools = json_set(tools, '$.deny', json_array(?)) WHERE id = 'backend-dev'",
                      f"Bash({LINE})")
    _, cards = calls(build_flow, {"command": f"{LINE} -q"}, early=deny_it)
    until(cards, "a card")


# ---- reading the repository ----------------------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "git diff main...HEAD; git show --stat HEAD", "git diff --stat ; git log --oneline -5", "cat a; cat b",
    "git status --short && git diff; git log -1", "git grep -n TODO", "git grep -n -e foo -- src",
    "git grep -C3 'a b' HEAD", "git grep -n foo -- src", "git --no-pager diff", "git --no-pager --no-optional-locks status",
    "git --no-pager grep -l foo"])
def test_reads_of_the_repository_need_no_card(tmp_path, cmd):
    assert read_only_bash(cmd, str(tmp_path))


@pytest.mark.parametrize("cmd", [
    "cat a;", "; cat a", "cat a ;; cat b", "cat a;& cat b", "cat a; rm b", "cat a; git commit -m x",
    "cat a; FOO=1 cat b", "cat a; cd ..", "cat a; cat /etc/passwd", "cat a; git diff --output=x",
    "git diff; git -C .. log", "cat a\ncat b", "cat a || cat b", "cat a & cat b",
    "git grep -O foo", "git grep -Ovim foo", "git grep -nOcat foo", "git grep --open-files-in-pager=cat foo",
    "git grep --open foo", "git grep -f pats", "git grep --no-index foo", "git grep --textconv foo",
    "git grep --ext-grep foo", "git grep --recurse-submodules foo", "git grep foo /etc", "git grep foo ..",
    "git -c core.pager=cat diff", "git -C . diff", "git --git-dir=.git diff", "git --exec-path=. diff",
    "git --paginate diff", "git -p diff", "git --no-pager", "git --no-pager push", "git diff --ext-diff",
    "git --no-pager -c a=b diff", "git grep -e -- --made-up", "git --no-pager grep -e -- --made-up"])
def test_what_only_looks_like_a_read_is_asked(tmp_path, cmd):
    assert not read_only_bash(cmd, str(tmp_path))


# ---- undoing an own uncommitted change -----------------------------------------------------------

def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def folder(tmp_path):
    """A repository with one committed file that has an uncommitted change."""
    repo = tmp_path / "task"
    (repo / "sub").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    (repo / ".claude").mkdir()
    for name in ("index.js", "sub/b.js", "sub/.env", ".bashrc", ".claude/settings.json"):
        (repo / name).write_text("committed\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "first")
    (repo / "index.js").write_text("changed\n")
    return repo


@pytest.mark.parametrize("cmd", [
    "git checkout index.js", "git checkout -- index.js", "git restore index.js", "git restore -- index.js",
    "  git checkout index.js\n"])
def test_the_four_forms_name_the_file(folder, cmd):
    assert own_restore.restored_file(cmd, str(folder)) == "index.js"


@pytest.mark.parametrize("cmd", [
    "git checkout main", "git checkout -b x", "git checkout -f index.js", "git checkout .", "git checkout -- .",
    "git checkout sub", "git checkout index.js sub/b.js", "git checkout HEAD -- index.js",
    "git checkout HEAD index.js", "git checkout --theirs index.js", "git checkout -p index.js",
    "git restore --staged index.js", "git restore --source=HEAD index.js", "git restore -s HEAD index.js",
    "git restore --worktree index.js", "git reset index.js", "git stash", "git clean -f", "git -C sub checkout b.js",
    "git -c a=b checkout index.js", "git checkout index.js; rm x", "git checkout index.js && rm x",
    "git checkout index.js\nrm x", "git checkout index.js > x", "git checkout $(echo index.js)",
    "git checkout 'index.js'", "git checkout *.js", "git checkout index.j?", "git checkout :/index.js",
    "git checkout ../task/index.js", "git checkout sub/../index.js", "git checkout -- -index.js",
    "git checkout =index.js", "git checkout ~/index.js", "git checkout .git/config", "git checkout .GIT/config", "git checkout .claude/settings.json",
    "git checkout .bashrc", "git checkout sub/.env",
    "git checkout missing.js", "/usr/bin/git checkout index.js", "git checkout", "git checkout --", "git  checkout index.js"])
def test_anything_more_than_one_file_is_asked(folder, cmd):
    assert own_restore.restored_file(cmd, str(folder)) is None


def test_an_absolute_path_and_a_link_are_asked(folder, tmp_path):
    assert own_restore.restored_file(f"git checkout {folder}/index.js", str(folder)) is None
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f").write_text("x")
    os.symlink(outside / "f", folder / "file-link")
    os.symlink(outside, folder / "folder-link")
    os.symlink("index.js", folder / "inner-link")
    for name in ("file-link", "folder-link/f", "inner-link"):
        assert own_restore.restored_file(f"git checkout {name}", str(folder)) is None, name


@pytest.mark.parametrize("name", ["*.js", "a b", ":x", "-f", "=x", "'q'", "x?"])
def test_a_file_whose_name_a_shell_or_git_reads_as_more_is_asked(folder, name):
    (folder / name).write_text("x\n")
    assert own_restore.restored_file(f"git checkout -- {name}", str(folder)) is None
    assert own_restore.restored_file(f"git checkout {name}", str(folder)) is None


def test_the_command_that_runs_takes_no_pattern(folder):
    with pytest.raises(subprocess.CalledProcessError):
        run_restore(folder, "*.js")
    assert (folder / "index.js").read_text() == "changed\n"


def run_restore(folder, name):
    line = own_restore.restore_command(name)
    subprocess.run(["sh", "-c", line], cwd=folder, check=True, capture_output=True, text=True)


def test_the_command_that_runs_restores_the_file_and_runs_no_hook(folder, tmp_path):
    ran = tmp_path / "hook-ran"
    hook = folder / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch '{ran}'\n")
    hook.chmod(0o755)
    git(folder, "config", "core.fsmonitor", str(hook))  # git would run this one while it reads the index
    git(folder, "branch", "index.js")  # a branch of the file's name: the file is still what is meant
    (folder / "sub" / "b.js").write_text("changed\n")
    run_restore(folder, "index.js")
    assert (folder / "index.js").read_text() == "committed\n"
    assert (folder / "sub" / "b.js").read_text() == "changed\n"
    assert git(folder, "branch", "--show-current").strip() == "main" and not ran.exists()


def test_staged_work_stays(folder):
    git(folder, "add", "index.js")
    (folder / "index.js").write_text("changed again\n")
    run_restore(folder, "index.js")
    assert (folder / "index.js").read_text() == "changed\n"


def with_file(f):
    wt = f.sql("SELECT worktree_path FROM task WHERE worktree_path IS NOT NULL")[0]["worktree_path"]
    with open(os.path.join(wt, "index.js"), "w") as out:
        out.write("x\n")


def test_a_builder_undoes_its_change_without_a_card(build_flow):  # noqa: F811
    answer, cards = calls(build_flow, {"command": "git checkout index.js"}, with_file)
    allowed = answered(build_flow, answer)
    assert isinstance(allowed, PermissionResultAllow) and not cards()
    wt = build_flow.sql("SELECT worktree_path FROM task WHERE worktree_path IS NOT NULL")[0]["worktree_path"]
    first, ran = allowed.updated_input["command"].split("\n")
    assert first == f"builtin cd -- {os.path.realpath(wt)} || exit 1"
    assert ran == own_restore.restore_command("index.js")
    [event] = until(lambda: build_flow.sql("SELECT payload FROM run_event WHERE kind = 'permission_request'"), "stored")
    assert '"own_restore": true' in event["payload"]


@pytest.mark.parametrize("mode, pattern", [
    ("deny", "Bash(git checkout*)"), ("lead", "Bash(git checkout index.js)"),
    ("human", "Bash(git checkout -- *)")])
def test_a_gate_rule_holds_for_a_restore(build_flow, mode, pattern):  # noqa: F811
    def both(f):
        with_file(f)
        rule(mode, pattern)(f)

    answer, cards = calls(build_flow, {"command": "git checkout index.js"}, both)
    if mode == "deny":
        assert not isinstance(answered(build_flow, answer), PermissionResultAllow) and not cards()
    else:
        until(cards, "a card")


def test_a_held_run_asks_for_a_restore(build_flow):  # noqa: F811
    def both(f):
        with_file(f)
        f.ok(f.post("/build/dispatcher/pause", {"reason": "lunch"}))

    _, cards = calls(build_flow, {"command": "git checkout index.js"}, both)
    until(cards, "a card")


def role_tools(path, value):
    return written(f"UPDATE role SET tools = json_set(tools, '$.{path}', json(?)) WHERE id = 'backend-dev'", value)


@pytest.mark.parametrize("path, value", [
    ("allow", '["Read", "Bash(pytest*)"]'), ("allow", '["Read", "Edit(*.py)"]'), ("deny", '["Edit(*.js)"]'),
    ("deny", '["Edit"]')], ids=["no edit tool", "edits other files", "file denied", "edit denied"])
def test_a_role_that_may_not_edit_the_file_is_asked_for_a_restore(build_flow, path, value):  # noqa: F811
    _, cards = calls(build_flow, {"command": "git checkout index.js"}, with_file, early=role_tools(path, value))
    until(cards, "a card")


def test_another_git_checkout_raises_a_card(build_flow):  # noqa: F811
    _, cards = calls(build_flow, {"command": "git checkout main"}, with_file)
    until(cards, "a card")


SPELLINGS = ["git checkout index.js", "git checkout -- index.js", "git restore index.js", "git restore -- index.js"]


@pytest.mark.parametrize("call", SPELLINGS)
@pytest.mark.parametrize("named", SPELLINGS)
@pytest.mark.parametrize("kind", ["deny", "lead", "role"])
def test_a_rule_on_any_spelling_of_a_restore_holds_for_every_spelling(build_flow, kind, named, call):  # noqa: F811
    def change(f):
        with_file(f)
        if kind != "role":
            rule(kind, f"Bash({named})")(f)

    early = role_tools("deny", f'["Bash({named})"]') if kind == "role" else None  # a run reads its role at its start
    answer, cards = calls(build_flow, {"command": call}, change, early)
    until(lambda: answer or cards(), "asked or answered")
    assert cards() or not isinstance(answer[0], PermissionResultAllow)


def test_a_kill_counted_since_the_start_asks_for_the_test_command(build_flow):  # noqa: F811
    def count_a_kill(f):
        # A Kill also marks every live run and stops its project, so no request reaches the count alone: it is set
        # here by itself, to test this second lock without the first ones.
        f.c.app.state.runs._kills += 1

    _, cards = calls(build_flow, {"command": LINE}, count_a_kill)
    until(cards, "a card")


# ---- a deny of the role and a read ---------------------------------------------------------------


def hook_decision(tmp_path, mode, deny, cmd):
    sdk = FakeSDK()
    adapter = ClaudeAdapter(sdk)

    async def go():
        run = await adapter.start(spec(tmp_path, mode=mode, allowed_tools=["Read", "Bash(git*)"],
                                       disallowed_tools=deny))
        await collect(adapter, run)

    asyncio.run(go())
    out = _decide(sdk.clients[0].options.hooks["PreToolUse"][0].hooks[0], cmd)
    return out.get("hookSpecificOutput", {}).get("permissionDecision")


@pytest.mark.parametrize("mode", ["build", "plan"])
@pytest.mark.parametrize("deny, cmd", [
    ("Bash(git log*)", "git --no-pager log --oneline"), ("Bash(git log:*)", "git --no-pager log --oneline"),
    ("Bash(git grep*)", "git --no-pager grep -n x"), ("Bash(git grep:*)", "git --no-pager grep -n x"),
    ("Bash(git log*)", "git --no-optional-locks --no-pager log"), ("Bash(git log*)", 'git "--no-pager" log'),
    ("Bash(git log*)", "git diff; git --no-pager log"), ("Bash(git log*)", "git diff | git --no-pager 'log'"),
    ("Bash(git --no-pager*)", 'git "--no-pager" diff')])
def test_a_deny_of_the_role_holds_for_a_read_however_it_is_written(tmp_path, mode, deny, cmd):
    assert hook_decision(tmp_path, mode, [deny], cmd) == "deny"


@pytest.mark.parametrize("mode", ["build", "plan"])
@pytest.mark.parametrize("cmd", ["git --no-pager diff", "git grep -n 'git log'", "git diff; git --no-pager show HEAD"])
def test_a_deny_of_the_role_leaves_other_reads_alone(tmp_path, mode, cmd):
    assert hook_decision(tmp_path, mode, ["Bash(git log*)"], cmd) != "deny"


def test_a_card_for_a_restore_does_not_name_the_rule_as_the_test_command_card_does(build_flow):  # noqa: F811
    def both(f):
        with_file(f)
        rule("human", "Bash(git checkout*)")(f)

    _, cards = calls(build_flow, {"command": "git checkout index.js"}, both)
    [card] = until(cards, "a card")
    assert "Bash(git checkout*)" not in card["title"] and "asked_by" not in card["payload"]


def test_a_yes_from_before_the_flags_were_named_covers_the_exact_command_only(store):  # noqa: F811
    offered(store, TEST, unasked=False)
    audit.record(store, "p", "command.unasked", "command", "test",  # the record of such a yes
                 {"name": "test", "argv": commands.get(store, "p", "test"), "unasked": True}, actor_type="human",
                 actor_id="po")
    assert commands.runs_unasked(store, "p", TEST) == TEST
    assert commands.runs_unasked(store, "p", f"{TEST} -q") is None


@pytest.mark.parametrize("with_the_accept", [True, False], ids=["accept", "allow afterwards"])
def test_a_yes_to_the_text_that_names_the_flags_covers_them(store, with_the_accept):  # noqa: F811
    offered(store, TEST, unasked=with_the_accept)
    if not with_the_accept:
        commands.allow_unasked(store, "p", TEST, by="po")
    assert commands.runs_unasked(store, "p", f"{TEST} -q") == TEST
