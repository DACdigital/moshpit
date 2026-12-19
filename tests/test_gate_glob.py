"""The gate glob matcher: the old `.*`-joined regex results, without the regex backtracking. The work is counted
directly (one count per literal-segment search), so a pathological rule never turns into a wall-clock assert."""

import random
import re

import pytest

from moshpit.gates import engine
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
    ("a*a", "a", False),  # the prefix and the suffix must not overlap
    ("ab*ba", "aba", False),
    ("**", "abc", True),
    ("a**b", "ab", True),
    ("a.c", "a.c", True),
    ("a.c", "abc", False),  # a dot is a literal: no regex meaning anywhere in a pattern
    ("a+b", "a+b", True),
    ("(a|b)", "(a|b)", True),
    ("a?c", "abc", False),  # `?` is a literal, not a one-character wildcard
    ("a?c", "a?c", True),
    ("a[b]c", "abc", False),  # brackets are literals
    ("a\\*", "a\\x", True),  # a backslash is a literal, so `\*` is a backslash then a star
    ("a\\*", "a*", False),
    ("a*b", "a\nb", True),  # a star in the middle crosses a newline
    ("a*", "a\n", True),  # and so does a trailing star
    ("Bash(git push*)", "Bash(git push origin main)", True),
    ("Bash(git push*)", "Bash(git rebase)", False),
    ("Bash(*rm -rf*)", "Bash(rm -rf /tmp/x)", True),
    ("Bash(*a*a*b*)", "Bash(ababab)", True),
    ("Bash(*a*a*b*)", "Bash(aaaa)", False),  # no b after the two a's
])
def test_glob_table(pattern, text, hit):
    assert _glob_fullmatch(pattern, text) is hit


def test_the_glob_equals_the_old_regex_on_random_pairs():
    # the old matcher, built here: the escaped pattern with every `*` turned into `.*`, fullmatch with DOTALL
    def old(pattern: str, text: str) -> bool:
        rx = ".*".join(re.escape(part) for part in pattern.split("*"))
        return re.fullmatch(rx, text, re.DOTALL) is not None

    rng = random.Random(201)
    pat_alphabet = "ab/?[]\\\n.(**"  # stars are weighted up; every character a regex or a glob could read specially
    text_alphabet = "ab/?[]\\\n.("
    hits = 0
    for _ in range(20000):
        pattern = "".join(rng.choice(pat_alphabet) for _ in range(rng.randint(0, 7)))
        text = "".join(rng.choice(text_alphabet) for _ in range(rng.randint(0, 9)))
        want = old(pattern, text)
        hits += want
        assert _glob_fullmatch(pattern, text) is want, (pattern, text)
    assert hits > 500  # the sample holds plenty of matches, not only misses


def test_the_pathological_rule_gives_the_right_answer_on_a_long_text():
    # the rule that made the old regex take over 20 s on an 8192-char text
    assert match_action("Bash(*a*a*b*)", "Bash(" + "a" * 8192 + ")") is False
    assert match_action("Bash(*a*a*b*)", "Bash(ababababab)") is True


@pytest.mark.parametrize("n", [256, 1024, 4096, 16384])
@pytest.mark.parametrize("pattern_of", [
    lambda k: "*" + "a" * k + "b",  # a long literal that never fits: the old scanner redid it at every offset
    lambda k: "*" + "a" * k + "*" + "a" * k + "*b*",
    lambda k: "a" * k + "*" + "a" * k,
    lambda k: "*a*a*b*",
])
def test_the_search_count_does_not_grow_with_the_text_or_the_literal(monkeypatch, pattern_of, n):
    pattern = pattern_of(n // 4)  # the literal grows with the text
    monkeypatch.setattr(engine, "_SEGMENT_SEARCHES", 0)  # fails when the counter is missing
    expect = pattern.startswith("a") and pattern.endswith("a") and n >= 2 * (n // 4)
    assert _glob_fullmatch(pattern, "a" * n) is expect
    assert engine._SEGMENT_SEARCHES <= pattern.count("*") + 1  # one C search per segment, whatever n and k are
