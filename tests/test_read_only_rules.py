"""A role rule such as `Bash(git diff*)` covers one simple command inside the root, nothing compound; paths are
resolved against the root before any deny check; the never-list covers more interpreters and shells."""

import asyncio
from pathlib import Path

import pytest
from claude_agent_sdk import PermissionResultAllow

from moshpit.workers import readonly as _ro
from moshpit.workers import claude as _claude
from moshpit.workers.claude import ClaudeAdapter, bash_reads_denied
from tests.fakes import FakeSDK
from tests.test_claude_adapter import _decide, collect, spec

RULES = ["Read", "Grep", "Glob", "Bash(git diff*)", "Bash(git log*)", "Bash(git show*)", "Bash(uv run*)"]


def _setup(tmp_path, rules=RULES):
    """A worktree `root` with a symlink to a folder outside it and a symlink loop; returns (hook, client, root)."""
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "out").mkdir()
    (root / "link").symlink_to(tmp_path / "out")
    (root / "loop").symlink_to("loop")
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(root, mode="plan", allowed_tools=rules))
        await collect(a, h)

    asyncio.run(go())
    c = sdk.clients[0]
    return c.options.hooks["PreToolUse"][0].hooks[0], c, root


def _callback(c, cmd):
    """allow, deny or gate (the call waits for a human) of the permission callback."""
    async def go():
        task = asyncio.create_task(c.call_tool_gate("Bash", {"command": cmd}))
        done, _ = await asyncio.wait({task}, timeout=0.3)
        if not done:
            task.cancel()
            return "gate"
        return "allow" if isinstance(task.result(), PermissionResultAllow) else "deny"

    return asyncio.run(go())


def _hook_denies(hook, cmd):
    return _decide(hook, cmd).get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


COMPOUND = ["git diff && sort -o a.py b", "git diff && cat b > a.py", "git log | cat ~/.aws/credentials",
            "git show HEAD:x; jq -n env", "git diff && tree -o x", "git diff > a.py",
            "git diff || cat a", "git diff & cat a", "git log\ncat b", "git diff $(cat a)", "git diff 2>&1", "git diff <x", "uv run pytest | tee x",
            "uv run pytest && cat a > b", "uv run pytest; rm x"]


@pytest.mark.parametrize("cmd", COMPOUND)
def test_a_role_rule_never_auto_allows_a_compound_command_or_a_redirection(tmp_path, cmd):
    hook, c, root = _setup(tmp_path)
    assert _callback(c, cmd) != "allow", cmd


def test_reads_joined_by_a_semicolon_are_allowed(tmp_path):
    hook, c, root = _setup(tmp_path)
    assert _callback(c, "git diff; cat a") == "allow"


@pytest.mark.parametrize("cmd", ["git diff && sort -o a.py b", "git show HEAD:x; jq -n env", "git diff && tree -o x"])
def test_the_hook_denies_the_compound_commands_with_a_writing_or_unlisted_part(tmp_path, cmd):
    hook, c, root = _setup(tmp_path)
    assert _hook_denies(hook, cmd), cmd


OUTSIDE = ["git diff ~/./.ssh/id_rsa /dev/null", "git diff /etc/passwd /dev/null", "git diff ../x /dev/null",
           "git diff a/../../outside b", "git diff link/x /dev/null", "git diff loop/x", "git log -- ~//.ssh/x",
           "git show ~/.claude/./.credentials.json", "git diff --no-index ~/x y", "git diff /dev/null link/x",
           "git diff ~ x", "git diff ~root/x y", "uv run pytest /etc/passwd", "uv run pytest link/x",
           "uv run pytest --junitxml=../out.xml"]


@pytest.mark.parametrize("cmd", OUTSIDE)
def test_a_role_rule_never_auto_allows_a_path_outside_the_root(tmp_path, cmd):
    hook, c, root = _setup(tmp_path)
    assert _callback(c, cmd) != "allow", cmd


def test_a_role_rule_still_allows_one_simple_command_inside_the_root(tmp_path):
    hook, c, root = _setup(tmp_path)
    for cmd in ("uv run pytest -q", "uv run pytest -q tests/a.py", "uv run pytest -k 'a or b' tests/a.py"):
        assert _decide(hook, cmd)["hookSpecificOutput"]["permissionDecision"] == "ask", cmd
        assert _callback(c, cmd) == "allow", cmd


def _deny(home, tmp_path):
    return (str(Path(home) / ".ssh"), str(Path(home) / ".claude" / ".credentials.json"), str(tmp_path / "secret"))


@pytest.mark.parametrize("cmd", ["cat ~/./.ssh/id_rsa", "cat ~//.ssh/x", "cat ~/.claude/./.credentials.json",
                                 "cat $HOME/./.ssh/k", "cat ${HOME}//.ssh/k", "cat ~/x/../.ssh/k",
                                 "cat ~/.ssh/./k", "cat ~/.claude//.credentials.json", "cat ~/.ssh/."])
def test_bash_reads_denied_sees_through_dot_and_double_slash_spellings(cmd, tmp_path):
    home = str(Path.home())
    assert bash_reads_denied(cmd, _deny(home, tmp_path), str(tmp_path)), cmd


def test_bash_reads_denied_resolves_every_operand_against_the_root(tmp_path):
    root = tmp_path / "work"
    (root / "a").mkdir(parents=True)
    (tmp_path / "secret").mkdir()
    (root / "l").symlink_to(tmp_path / "secret")  # a link inside the root that points at a denied folder
    (root / "loop").symlink_to("loop")
    (root / "chain1").symlink_to("chain2")
    (root / "chain2").symlink_to(tmp_path / "secret")
    deny = (str(tmp_path / "secret"),)
    for cmd in ("cat a/../../secret/x", "cat l/x", "cat l", "cat chain1/x", "cat loop/x", "cat loop",
                f"cat {tmp_path}/work/a/../../secret/new-file", "cat l/not-yet/x"):
        assert bash_reads_denied(cmd, deny, str(root)), cmd
    for cmd in ("cat a/x", "cat ./a/../a/x", "ls ~/work", "cat a/new-file"):
        assert bash_reads_denied(cmd, deny, str(root)) is None, cmd


def test_a_path_that_does_not_exist_yet_resolves_through_its_existing_parent(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    (tmp_path / "secret").mkdir()
    (root / "l").symlink_to(tmp_path / "secret")
    assert bash_reads_denied("cat l/a/b/c/d", (str(tmp_path / "secret"),), str(root))
    assert bash_reads_denied("cat new/a/b", (str(tmp_path / "secret"),), str(root)) is None


@pytest.mark.parametrize("name", ["nodejs", "pypy3", "ipython", "luajit", "ash", "yash", "toybox", "dc", "m4",
                                  "sqlite3", "setarch", "unshare", "setpriv", "pkexec", "sudoedit", "tmux", "screen",
                                  "ldd", "ld-linux-x86-64.so.2", "ld-linux.so.2", "ld-2.31.so", "ld.so", "ftp",
                                  "telnet", "mail", "mutt", "gnuplot", "julia", "guile", "racket", "sbcl", "ocaml",
                                  "ghci", "erl", "lldb", "valgrind", "w3m", "lynx", "firejail", "run-parts",
                                  "python-3", "python3-12", "perl-5", "node-22", "ruby-3.2",
                                  "Python-3", "NODEJS", "ash-1", "luajit-2.1", "pypy3-7.3"])
def test_the_never_list_covers_more_interpreters_shells_and_versioned_spellings(name, tmp_path):
    assert _ro.never_listed(name), name
    assert _ro.program_refusal(name), name
    (tmp_path / _ro.PROGRAMS_FILE).write_text(f'{{"added": ["{name}"]}}')
    assert _ro.load_programs(tmp_path)[0] == _ro.DEFAULT_PROGRAMS
    assert not _ro.listed_only(f"{name} x", _ro.DEFAULT_PROGRAMS | {name}), name


@pytest.mark.parametrize("name", ["nl", "basename", "jq2", "column", "xxd", "realpath", "a-b", "git-lfs", "tree"])
def test_the_wider_normal_form_does_not_over_deny_ordinary_names(name):
    assert not _ro.never_listed(name), name


def test_the_normal_form_strips_a_trailing_version_with_dashes_and_dots():
    assert _ro.normal_program("python-3") == "python" and _ro.normal_program("python3-12") == "python"
    assert _ro.normal_program("python3.12") == "python" and _ro.normal_program("a.b") == "a.b"


def test_the_deny_message_tells_the_agent_that_unquoted_tilde_caret_and_hash_are_wildcards():
    hint = _claude.NO_BUILD_DENY
    assert "~" in hint and "^" in hint and "#" in hint and "'HEAD~1'" in hint
    assert "jq" not in hint


def test_the_default_hint_matches_the_default_programs():
    assert all(p in _claude.NO_BUILD_DENY for p in _ro.DEFAULT_PROGRAMS)


def _denied_through_hook(tmp_path, cmd, mode, rules):
    """The decision of the real PreToolUse hook of a role with a denied folder `tmp_path/secret`."""
    root = tmp_path / "work"
    root.mkdir(exist_ok=True)
    (tmp_path / "secret").mkdir(exist_ok=True)
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(root, mode=mode, allowed_tools=rules, deny_read=(str(tmp_path / "secret"),)))
        await collect(a, h)

    asyncio.run(go())
    return _hook_denies(sdk.clients[0].options.hooks["PreToolUse"][0].hooks[0], cmd)


def test_a_denied_path_past_the_word_or_step_cap_is_refused_not_skipped(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    (tmp_path / "secret").mkdir()
    deny = (str(tmp_path / "secret"),)
    too_many_words = "cat " + "x " * 600 + "../secret/k"
    too_many_steps = "cat " + " ".join(f"d{i}/" + "a/" * 60 for i in range(70)) + " ../secret/k"
    for cmd in (too_many_words, too_many_steps):
        assert bash_reads_denied(cmd, deny, str(root)), cmd[:20]
        for mode, rules in (("plan", ["Read", "Bash(cat*)"]), ("build", ["Read", "Bash(cat*)"])):
            assert _denied_through_hook(tmp_path, cmd, mode, rules), (mode, cmd[:20])


def test_a_command_past_the_word_cap_says_it_has_too_many_paths_to_check(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    cmd = "cat " + " ".join(f"x{i}" for i in range(600))
    assert "too many paths" in bash_reads_denied(cmd, (str(tmp_path / "secret"),), str(root))


def test_a_long_but_honest_command_inside_the_root_is_not_over_denied(tmp_path):
    root = tmp_path / "work"
    (root / "src").mkdir(parents=True)
    (tmp_path / "secret").mkdir()
    deny = (str(tmp_path / "secret"),)
    cmd = "rg foo " + " ".join(f"src/f{i}.py" for i in range(50))
    assert bash_reads_denied(cmd, deny, str(root)) is None


def test_a_tilde_user_word_is_expanded_then_checked_and_an_unknown_user_is_refused(tmp_path):
    import getpass
    import pwd

    # ~user comes from the passwd file, not from $HOME (the test session points HOME at a scratch dir)
    deny = (str(Path(pwd.getpwnam(getpass.getuser()).pw_dir) / ".ssh"),)
    assert bash_reads_denied(f"cat ~{getpass.getuser()}/.ssh/k", deny, str(tmp_path))
    assert bash_reads_denied("cat ~nosuchuserFAKE/x", deny, str(tmp_path))
    assert bash_reads_denied("cat ~/work/x", deny, str(tmp_path)) is None


def test_a_log_with_ext_diff_is_never_auto_allowed_by_a_git_log_rule(tmp_path):
    hook, c, root = _setup(tmp_path, ["Read", "Bash(git log*)"])
    for cmd in ("git log --ext-diff", "git log -p --ext-diff a.py"):
        assert _callback(c, cmd) != "allow", cmd


def test_a_shell_escaped_spelling_of_a_link_into_a_denied_folder_is_denied_in_a_build_role(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    (tmp_path / "secret").mkdir()
    (root / "lnk").symlink_to(tmp_path / "secret")
    for cmd in ("cat l\\nk/id_rsa", 'cat "lnk"/id_rsa', "cat 'l'nk/id_rsa"):
        assert _denied_through_hook(tmp_path, cmd, "build", ["Read", "Bash(cat*)"]), cmd
