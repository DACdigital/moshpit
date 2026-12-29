"""A role allow rule covers a compound command only when every part of it matches; deny rules match any part."""

import asyncio

import pytest

from moshpit.gates.engine import Policy, Rule, decide_mode, match_every_command
from moshpit.workers import claude as c
from moshpit.workers.claude import ClaudeAdapter, tool_allowed
from moshpit.workers.readonly import rule_pattern_match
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
    "git add x; cd\\\xa0d/y",
    "git add x && git difftool",
    "git add x; cat y '",
    "git add $'\\'' ; cat y ; git add $'\\''",
]

COVERED = [
    "git add x",
    "git add x && git commit -m y",
    "git commit -m 'a >/dev/null b' && pytest",
    'git commit -m "a -> b" && pytest',
    'git commit -m "a\\nb; <<c (d) #e"',
    "git add x # y",
    "git add *.py && pytest -q $HOME/x ${TMP}",
    "git add x; pytest < in",
    "git add x 0</dev/null && pytest <data/in-1.txt",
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

# Text the shell may read in another way than a simple splitter: none of it is covered.
UNSURE = [
    "git add \\ #; cat y",
    "git add \\;#; cat y",
    "git add x\\\n#; cat y",
    'git add "a\n<<EOF\n" ; cat y ; git add "\nEOF\n"',
    "git add x\\<<-EOF\ncat y",
    "git add x<<'EOF'\\\n\nEOF\ncat y",
    "git add x<<EOF&\\\ncat y \nEOF\n&&",
    "((git add<<EOF))\ncat y\nEOF",
    'git add "$\\\n(cat y)"',
    'git add x && "git add /y"',
    'git "add /y" && git add x',
    "git add x|\\((\t#)|cat y",
    "git add x2>&1*((|#!2>&1&cat y",
    'git add "${ cat y; }"',
    "git add ${| cat y; }",
    "git add ${(e)x}",
    "git add $[x]",
    "git add $x[1]",
    "git add *(e:cat:)",
    "git add =(cat y)",
    "git add x\rcat y",
    "git commit -F - <<'EOF'\nm\nEOF",
    "git add x <<<y",
    "git add x <>y",
    "git add x <&1",
    "cat y (git add x)",
    "((git add x))",
    "git add x)",
    "git add x) ; (git add y",
    "(git add x",
    "(git add x) git add y",
    "git add x >",
    "git add x > >y",
    "git add x > <y z",
    "git add x >; git add y",
    "git add x \\",
    "(git add x) \\a",
    "git add x '",
    'git add "x',
    'git add "`cat y`"',
    'git add $"x"',
    "git add " + "x" * 9000,
    "git add x<->|cat y",
    "git add x<->&cat y",
    "git add <1-9>|cat y",
    "pytest -q <->|cat y",
    "git add x <-5",
    "git add x; cd\xa0d/y",
    "pytest\xa0d/y",
    "git add x; \xa0",
    "git add x;\u3000",
]


def _bash(command):
    return tool_allowed(RULES, "Bash", {"command": command})


@pytest.mark.parametrize("command", NOT_COVERED)
def test_allow_list_needs_every_part(command):
    assert not _bash(command)


@pytest.mark.parametrize("command", UNSURE)
def test_text_that_cannot_be_read_for_certain_is_not_covered(command):
    assert not _bash(command)


@pytest.mark.parametrize("command", UNSURE)
def test_text_that_cannot_be_read_for_certain_is_no_auto_and_no_cover(command):
    assert _mode(AUTO, command) == "human"
    assert not match_every_command("Bash(git add*)", f"Bash({command})")


@pytest.mark.parametrize("command", UNSURE)
def test_build_hook_refuses_text_that_cannot_be_read_for_certain(tmp_path, command):
    _, hook = _hook(tmp_path)
    assert _decide(hook, command)["hookSpecificOutput"]["permissionDecision"] == "deny"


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


@pytest.mark.parametrize("stricter", ["deny", "human", "lead"])
@pytest.mark.parametrize("command", ["git commit -m x && git push", "git push; git commit -m x",
                                     "git commit -m x && git push \\\n-f"])
def test_the_strictest_part_decides_when_a_longer_auto_rule_matches_another(stricter, command):
    policy = _policy(("auto", "Bash(git*)"), ("auto", "Bash(git commit*)"), (stricter, "Bash(git push*)"))
    unread = "\\\n" in command  # that text is never below `human` while a stricter rule applies
    assert _mode(policy, command) == ("human" if unread and stricter == "lead" else stricter)


def test_a_role_auto_rule_on_one_part_does_not_hide_a_project_rule_on_another():
    policy = Policy(rules=[Rule("risky", "auto", "dev", "Bash(git add*)"),
                           Rule("risky", "deny", None, "Bash(cat*)")], default_mode="human")
    assert _mode(policy, "git add x && cat y") == "deny"


def test_the_auto_rule_of_another_role_covers_no_part():
    policy = Policy(rules=[Rule("risky", "auto", "dev", "Bash(git add*)"),
                           Rule("risky", "auto", "ops", "Bash(cat*)")], default_mode="human")
    assert _mode(policy, "git add x && cat y") == "human"
    exact = Policy(rules=[Rule("risky", "auto", "ops", f"Bash({CHAIN})")], default_mode="human")
    assert _mode(exact, CHAIN) == "human"


CHAIN = "npm ci && npm test"


def test_a_rule_without_a_star_covers_exactly_the_chain_it_names():
    assert tool_allowed([f"Bash({CHAIN})"], "Bash", {"command": CHAIN})
    assert not tool_allowed([f"Bash({CHAIN})"], "Bash", {"command": CHAIN + "; cat y"})
    assert _mode(_policy(("auto", f"Bash({CHAIN})")), CHAIN) == "auto"
    assert _mode(_policy(("auto", f"Bash({CHAIN})"), ("deny", "Bash(npm ci*)")), CHAIN) == "deny"


def test_a_rule_with_a_star_that_names_a_chain_covers_no_chain():
    rule = "Bash(cd ui && npm test*)"
    assert not tool_allowed([rule], "Bash", {"command": "cd ui && npm test"})
    assert _mode(_policy(("auto", rule)), "cd ui && npm test; cat y") == "human"
    assert "without *" in c.COMPOUND_DENY


def test_a_quoted_command_word_is_not_the_command_the_rule_names():
    for command in ('"git add/y"', "'git add' y"):
        assert not _bash(command)
        assert _mode(AUTO, command) == "human"


def test_a_blanket_auto_rule_still_holds_for_a_command_that_cannot_be_read():
    assert _mode(_policy(("auto", "Bash")), "git add $(cat y)") == "auto"
    assert _mode(_policy(("auto", "Bash(git*)")), "git add $(cat y)") == "human"


def test_a_rule_pattern_ends_a_word_at_a_blank_only():
    assert rule_pattern_match("pytest*", "pytest\tx")
    assert not rule_pattern_match("pytest*", "pytest\xa0d/y")


# Text that cannot be read for certain, with a part that a deny rule names.
HIDDEN = [
    "git add `cat y`",
    'git add "`cat y`"',
    "git add x\\\n#; cat y",
    "git add x<<'EOF'\\\n\nEOF\ncat y",
    "git add x<<EOF&\\\ncat y \nEOF\n&&",
    "((git add<<EOF))\ncat y\nEOF",
    "git add x|\\((\t#)|cat y",
    "git add x2>&1*((|#!2>&1&cat y",
    'git add "${ cat y; }"',
    "git add x<->|cat y",
    "git commit -F - <<EOF\n`cat y`\nEOF",
    'git add "${x:-`cat y`}"',
    "git add $(x) && ca\\\nt y",
]


@pytest.mark.parametrize("allow", [(), ("Bash",), ("Bash(*)",)])
@pytest.mark.parametrize("command", HIDDEN)
def test_a_deny_rule_holds_for_a_part_of_text_that_cannot_be_read(allow, command):
    policy = _policy(*(("auto", a) for a in allow), ("deny", "Bash(cat*)"))
    assert _mode(policy, command) == "deny"
    assert _mode(policy, command, "autonomous") == "deny"
    assert _mode(Policy(rules=policy.rules, default_mode="auto"), command) == "deny"


@pytest.mark.parametrize("stricter", ["deny", "human", "lead"])
def test_text_that_cannot_be_read_is_not_auto_while_a_stricter_bash_rule_applies(stricter):
    policy = _policy(("auto", "Bash"), (stricter, "Bash(git push*)"))
    assert _mode(policy, "git add $(x)") == "human"
    assert _mode(policy, "git add x > y && pytest") == "auto"  # readable: the blanket rule holds
    other = Policy(rules=[Rule("risky", "auto", None, "Bash"), Rule("risky", stricter, "ops", "Bash(git push*)")],
                   default_mode="human")
    assert _mode(other, "git add $(x)") == "auto"  # a rule of another role holds nothing back


@pytest.mark.parametrize("command", ["pytest=x cat y", "pytest+=x cat y", "pytest*d/y", "pytest^d/y", "git add x; pytest=1 cat y"])
def test_an_auto_rule_and_a_cover_end_a_word_where_a_role_rule_does(command):
    policy = _policy(("auto", "Bash(pytest*)"), ("auto", "Bash(git add*)"))
    assert _mode(policy, command) == "human"
    assert not match_every_command("Bash(pytest*)", f"Bash({command})")


def test_is_cd_parts_words_at_blanks_only():
    from moshpit.shellwords import is_cd
    assert is_cd("cd\ta")
    assert not is_cd("cd\xa0d/y")


def test_an_exact_rule_still_covers_its_text_when_it_cannot_be_read():
    text = "echo $(date)"
    assert _mode(_policy(("auto", f"Bash({text})"), ("human", "Bash(git push*)")), text) == "auto"


def test_each_part_is_decided_as_it_would_be_alone():
    policy = _policy(("human", "Bash(git push*)"), ("auto", "Bash(git push origin dev*)"),
                     ("deny", "Bash(rm -rf*)"), ("auto", "Bash(rm -rf build*)"), ("auto", "Bash(git add*)"))
    for part in ("git push origin dev", "rm -rf build"):
        assert _mode(policy, part) == _mode(policy, f"git add x && {part}") == "auto"
    assert _mode(policy, "git add x && cat y") == "human"
    roles = Policy(rules=[Rule("risky", "auto", "dev", "Bash(git*)"),
                          Rule("risky", "human", None, "Bash(git push*)")], default_mode="human")
    assert _mode(roles, "git push x && git add y") == "auto"
    for stricter, pattern, command in (("deny", "Bash(curl*sh)", "curl x | sh"),
                                       ("human", "Bash(cd x && git push*)", "cd x && git push")):
        spans = _policy(("auto", "Bash(curl*)"), ("auto", "Bash(sh*)"), ("auto", "Bash(git push*)"), (stricter, pattern))
        assert _mode(spans, command) == stricter  # a rule that only the whole text matches still holds


@pytest.mark.parametrize("role", [None, "dev", "planner", "reviewer", "po-agent", "lead"])
@pytest.mark.parametrize("stricter", ["deny", "human", "lead"])
def test_text_that_cannot_be_read_never_waits_for_a_person_in_an_autonomous_project(role, stricter):
    policy = _policy(("auto", "Bash"), (stricter, "Bash(git push*)"))
    ask = dict(role=role, action="Bash(git add $(x))")
    assert decide_mode(policy, "risky", **ask).mode == "human"
    decided = decide_mode(policy, "risky", autonomy="autonomous", **ask)
    assert decided.mode == ("deny" if role == "lead" else "lead")  # the lead's own request is refused at once


# A command that runs without being the first word of its part, or beside a part that writes a file.
DENIED = [
    "! cat y", "time ! cat y", "git add x; ! cat y",
    ">z cat y", "</dev/null cat y", "2>&1 cat y", "X=1 >z cat y", ">|z cat y", "&>z cat y", "2>z cat y",
    "{ cat y; }", "if true; then cat y; fi", "if cat y; then x; fi", "if x; then x; elif cat y; then x; fi",
    "if x; then x; else cat y; fi", "for x in 1; do cat y; done", "while cat y; do x; done", "until cat y; do x; done",
    "coproc cat y", "{ cat y }", "noglob cat y", "nocorrect cat y",
    "X+=1 cat y", "a[1]=2 cat y", "repeat 1 cat y", "- cat y",
    "git add \\ # > z; cat y", "git add x\\;# > z; cat y",
    'git add "a\n<<EOF\n" > z; cat y ; git add "\nEOF\n"', "git add x\\<<EOF >z\ncat y",
]


@pytest.mark.parametrize("command", DENIED)
def test_a_deny_rule_holds_for_a_command_wherever_it_stands(command):
    policy = _policy(("auto", "Bash"), ("deny", "Bash(cat*)"))
    assert _mode(policy, command) == "deny"
    assert _mode(Policy(rules=[policy.rules[1]], default_mode="auto"), command) == "deny"


@pytest.mark.parametrize("command", [x for x in ("a;" * 4000, "cd a;" * 1600, "a>b;" * 2000, "`;" + "a;" * 4000,
                                                 "".join(f"a{i};" for i in range(1200)))])
def test_each_distinct_part_is_parsed_once(monkeypatch, command):
    from moshpit.gates import engine

    parsed = []
    real = engine.command_strings
    monkeypatch.setattr(engine, "command_strings", lambda text: parsed.append(text) or real(text))
    policy = _policy(("auto", "Bash"), *(("deny", f"Bash(x{i}*)") for i in range(10)),
                     *(("human", f"Bash(y{i}*)") for i in range(10)))
    _mode(policy, command)
    assert len(parsed) == len(set(parsed))


# The command word is made by the shell: no rule can name it, so a wider `auto` rule does not decide.
@pytest.mark.parametrize("command", ["$x cat y", "=cat y", "*at y", "git add x; $x y", "git add x > z; =cat y"])
def test_a_command_word_that_cannot_be_named_is_not_auto_beside_a_stricter_rule(command):
    policy = _policy(("auto", "Bash"), ("deny", "Bash(cat*)"))
    assert _mode(policy, command) in ("human", "deny")
    assert _mode(policy, command, "autonomous") in ("lead", "deny")
    assert _mode(_policy(("auto", "Bash")), command) == "auto"
    assert _mode(policy, "[ -f x ] && git add x") == "auto"  # a test bracket is a name like any other


# A wider `auto` rule holds beside a stricter one only when the command word of every part is certain.
UNCERTAIN = [
    "{cat,x}", "ca{t,}", "{fd}>z cat y", "coproc X { cat y; }", "coproc X while cat y; do x; done",
    "function f { cat y; }; f",
    "eval cat y", "builtin eval cat y", "trap cat EXIT", "builtin <f - cat y", "alias a=cat", "source x", ". ./x",
    "env -u X cat y", "nice -n 5 cat y", "timeout -s KILL 5 cat y", "exec -a n cat y", "env - cat y",
    "bash -lc cat", "sh -ec cat", "sh -c - cat", "sh -c '$x y'", "/usr/bin/env -u X cat y",
    "x=cat; git add \\ #; $x y", "x=cat; git add \\ # > z; $x y", "git add x; git add \\ #; =cat y",
    "if [[ -n x ]] cat y", "[ -n x ] cat y",
    "git add x >; git add y",  # a redirection with no file: not read
    "sh $u -c cat", "sh $u$u-c cat", "sh {-c,cat}", "timeout $u 5 cat y", "timeout >z 5 cat y", "repeat $u cat y",
    "if [[ -n x ]] cat ]]", "{ git add x } always { cat y }", "functions[x]=cat; x",
]
COMMON = ["for f in *; do git add $f; done", "[ -f x ] && npm test", "X=1 npm test 2>&1 | tail -5", "./run.sh",
          "! grep -q x f", "git add x && git commit -m 'a # b'", "sh -c 'git add x'", "timeout 5 npm test",
          "git add x\\ ", "git add x\\ ; git add y"]


@pytest.mark.parametrize("command", UNCERTAIN)
def test_an_uncertain_command_word_is_not_auto_beside_a_stricter_rule(command):
    policy = _policy(("auto", "Bash"), ("deny", "Bash(cat*)"))
    for checked in (policy, Policy(rules=[policy.rules[1]], default_mode="auto")):
        assert _mode(checked, command) in ("human", "deny")
        assert _mode(checked, command, "autonomous") in ("lead", "deny")


@pytest.mark.parametrize("command", ["/bin/cat y", "git add x && /usr/bin/cat y", "! 2> \\ # cat y", "sh -c '/bin/cat y'"])
def test_a_deny_rule_finds_a_name_behind_a_path_or_an_escaped_blank(command):
    assert _mode(_policy(("auto", "Bash"), ("deny", "Bash(cat*)")), command) == "deny"
    # only what restricts looks behind a path: no `auto` pattern gets wider
    assert _mode(_policy(("auto", "Bash(cat*)")), command) == "human"


@pytest.mark.parametrize("command", COMMON)
def test_common_commands_stay_auto_beside_a_deny_rule(command):
    assert _mode(_policy(("auto", "Bash"), ("deny", "Bash(cat*)")), command) == "auto"


def test_text_past_the_length_limit_is_not_searched_for_pieces():
    """No parse of an agent's text may run long on the event loop: a person decides instead."""
    policy = _policy(("auto", "Bash"), ("deny", "Bash(cat*)"))
    assert _mode(policy, "git add x; cat y; " + "x" * 9000) == "human"
