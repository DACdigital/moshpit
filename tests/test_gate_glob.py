"""The gate glob matcher: the old `.*`-joined regex results, without the regex backtracking. The step counts are
checked directly, so a pathological rule can never turn into a wall-clock assert."""

import pytest

from moshpit.gates.engine import _glob_fullmatch, match_action


@pytest.mark.parametrize("pattern,text,hit", [
    ("exact", "exact", True),
    ("exact", "Exact", False),  # case is part of a literal
    ("exact", "exactly", False),  # the whole text must match, nothing more
    ("", "", True),
    ("*", "", True),
    ("*", "any\nthing", True),  # a star stands for any run of characters, newlines included
    ("a*", "abc", True),
    ("a*", "bac", False),
    ("*c", "abc", True),
    ("*b*", "abc", True),
    ("*b*", "acd", False),
    ("a*b", "ab", True),  # stars may stand for no characters at all
    ("a*b", "axxb", True),
    ("a*b", "axxc", False),
    ("**", "abc", True),
    ("a**b", "ab", True),
    ("a.c", "a.c", True),
    ("a.c", "abc", False),  # a dot is a literal: no regex meaning anywhere in a pattern
    ("a+b", "a+b", True),
    ("(a|b)", "(a|b)", True),
    ("Bash(git push*)", "Bash(git push origin main)", True),
    ("Bash(git push*)", "Bash(git rebase)", False),
    ("Bash(*rm -rf*)", "Bash(rm -rf /tmp/x)", True),
    ("Bash(*a*a*b*)", "Bash(ababab)", True),
    ("Bash(*a*a*b*)", "Bash(aaaa)", False),  # no b after the two a's
])
def test_glob_table(pattern, text, hit):
    assert _glob_fullmatch(pattern, text) is hit


def test_the_pathological_rule_gives_the_right_answer_on_a_long_text():
    # the rule that made the old regex take over 20 s on an 8192-char text
    assert match_action("Bash(*a*a*b*)", "Bash(" + "a" * 8192 + ")") is False
    assert match_action("Bash(*a*a*b*)", "Bash(ababababab)") is True


def test_the_worst_case_rule_costs_linear_steps():
    pat = "*a*a*b*"
    steps = [0]
    assert _glob_fullmatch(pat, "a" * 4096, steps=steps) is False
    small = steps[0]
    assert _glob_fullmatch(pat, "a" * 8192, steps=steps) is False
    assert steps[0] <= 8 * (len(pat) + 8192)  # a small multiple of the input, not exponential
    assert steps[0] <= 2 * small + 8 * len(pat)  # doubling the text at most doubles the steps