"""A role allow rule covers a compound command only when every part of it matches; deny rules match any part."""

import asyncio

import pytest

from moshpit.gates.engine import Policy, Rule, decide_mode
from moshpit.workers import claude as c
from moshpit.workers.claude import ClaudeAdapter, tool_allowed
from tests.test_claude_adapter import FakeSDK, _decide, collect, spec

RULES = ["Read", "Bash(git add*)", "Bash(git commit*)", "Bash(pytest*)"]

NOT_COVERED = [
    "git add x && cat y",
    "git add x; cat y",
    "git add x || cat y",
    "git add x & cat y",
    "git add x\ncat y",
    "git add x;\ncat y",
    "git add x &&\ncat y",
    "git add x |\ncat y",
    "git add x\n\ncat y",
    "git add x;(cat y)",
    "pytest -q | tail -5",
    "(git add x; cat y)",
    "git add $(cat y)",
    "git add `cat y`",
    "pytest <(cat y)",
    "pytest -q && sh -c 'cat y'",
    "git add x && LD_PRELOAD=y pytest",
    "git add x > y && pytest",
    "git add x 2>y && pytest",
    "git add x >/dev/null.txt && pytest",
    "git add x >/dev/nullx && pytest",
    "git add x >/dev/null/y && pytest",
    "git add x >/dev/null'y' && pytest",
    "git add x >/dev/null\\ y && pytest",
    "git add x >/dev/null#y && pytest",
    "git add x >&y && pytest",
    "git add x >&1y && pytest",
    "git add x <>/dev/null && pytest",
    "git add x >/dev/null >y && pytest",
    "git add x 2>&1 | tail -5",
    "git commit -m 'a >/dev/null b' && pytest",  # a `>` in quotes is not read as a redirection
    "git add x && git difftool",
    "git add x; cat y '",
    "git add $'\\'' ; cat y ; git add $'\\''",
]

COVERED = [
    "git add x",
    "git add x && git commit -m y",
    "cd sub && pytest -q",
    "pytest -q; git add x",
    'git commit -m "a && b"',
    'git commit -m "a -> b"',
    "pytest -q 2>&1",
    "git add x 2>&1 && git commit -m y",
    "pytest -q >/dev/null && git add x",
    "pytest -q > /dev/null 2>&1; git add x",
    "pytest -q &>/dev/null; git add x",
    "pytest -q 2>>/dev/null\ngit add x",
    "pytest -q >&2 && git add x",
]


def _bash(command):
    return tool_allowed(RULES, "Bash", {"command": command})


@pytest.mark.parametrize("command", NOT_COVERED)
def test_allow_list_needs_every_part(command):
    assert not _bash(command)


@pytest.mark.parametrize("command", COVERED)
def test_allow_list_covers_a_command_whose_parts_all_match(command):
    assert _bash(command)


@pytest.mark.parametrize("rule", ["Bash", "Bash(*)"])
def test_allow_list_entry_for_all_of_bash_still_covers_a_compound_command(rule):
    assert tool_allowed([rule], "Bash", {"command": "git add x && cat $(y) > z"})


def _hook(tmp_path, **kw):
    sdk = FakeSDK()
    adapter = ClaudeAdapter(sdk)

    async def go():
        handle = await adapter.start(spec(tmp_path, allowed_tools=RULES, **kw))
        await collect(adapter, handle)
        return handle

    handle = asyncio.run(go())
    return adapter._get(handle), sdk.clients[0].options.hooks["PreToolUse"][0].hooks[0]


@pytest.mark.parametrize("command", [x for x in NOT_COVERED if "$'" not in x])  # that one the read guard refuses first
def test_build_hook_refuses_and_says_to_run_one_by_one(tmp_path, command):
    _, hook = _hook(tmp_path)
    out = _decide(hook, command)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert out["permissionDecisionReason"] == c.COMPOUND_DENY
    assert "one by one" in c.COMPOUND_DENY


@pytest.mark.parametrize("command", [*COVERED, "cat a | head", "cat y", "curl example.org"])
def test_build_hook_leaves_covered_reads_and_single_commands_to_the_rules_and_the_gate(tmp_path, command):
    _, hook = _hook(tmp_path)
    assert _decide(hook, command) == {"continue_": True}


def test_build_hook_keeps_a_remembered_bash_grant(tmp_path):
    session, hook = _hook(tmp_path)
    session.always_allow.add("Bash")
    assert _decide(hook, "git add x && cat y") == {"continue_": True}


def _policy(*rules):
    return Policy(rules=[Rule("risky", mode, None, pattern) for mode, pattern in rules], default_mode="human")


def _mode(policy, command, autonomy="supervised"):
    return decide_mode(policy, "risky", role="dev", action=f"Bash({command})", autonomy=autonomy).mode


AUTO = _policy(("auto", "Bash(git add*)"), ("auto", "Bash(git commit*)"))


@pytest.mark.parametrize("command", ["git add x && cat y", "git add x | cat", "git add $(cat y)", "git add x > y; ls"])
def test_auto_gate_rule_needs_every_part(command):
    assert _mode(AUTO, command) == "human"
    assert _mode(AUTO, command, "autonomous") == "lead"


@pytest.mark.parametrize("command", ["git add x", "cd sub && git add x", "git add x && git commit -m y"])
def test_auto_gate_rules_together_cover_a_compound_command(command):
    assert _mode(AUTO, command) == "auto"


@pytest.mark.parametrize("stricter", ["deny", "human", "lead"])
def test_other_gate_rules_still_match_any_part(stricter):
    policy = _policy(("auto", "Bash(git add*)"), (stricter, "Bash(cat*)"))
    expected = Policy(rules=[], default_mode=stricter)
    assert _mode(policy, "git add x && cat y") == decide_mode(expected, "risky").mode


@pytest.mark.parametrize("command", ["cat a;\ngit push", "cat a &&\ngit push", "cat a;(git push)", "(cat a)\ngit push"])
def test_deny_rules_see_a_part_after_joined_separators(command):
    assert _mode(_policy(("deny", "Bash(git push*)")), command) == "deny"


@pytest.mark.parametrize("command,expected", [("git add x 2>&1 && git commit -m y >/dev/null", "auto"),
                                              ("git add x >/dev/nullx && git commit -m y", "human")])
def test_auto_gate_rules_pass_a_redirection_that_writes_no_file(command, expected):
    assert _mode(AUTO, command) == expected


def test_the_descriptor_number_is_not_an_argument_of_the_part():
    assert tool_allowed(["Bash(pytest)"], "Bash", {"command": "pytest 2>&1; pytest 2>/dev/null"})
