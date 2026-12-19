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
    ("a*a*", "a", False),  # a middle piece must not reuse the prefix
    ("ab*b*", "ab", False),  # nor overlap the prefix partly
    ("*a*a*", "a", False),  # two middle pieces must not share one character
    ("a*a*", "aa", True),
    ("ab*b*", "abb", True),
    ("*a*a*", "aa", True),
    ("ab*ab*", "aba", False),
    ("ab*ab*", "abab", True),
    ("*ab*ba*", "aba", False),  # the second piece starts inside the first
    ("*ab*ba*", "abba", True),
    ("a*b*a", "aba", True),
    ("a*b*a", "aa", False),  # the suffix must not be the prefix, and the middle needs its own character
    ("ab*b*ba", "abba", False),  # the middle `b` would sit inside the prefix or the suffix
    ("ab*b*ba", "abbba", True),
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
    wide = ("ab/?[]\\\n.(**", "ab/?[]\\\n.(")  # stars weighted up; every character a regex or a glob could read specially
    small = ("ab**", "ab")  # two letters only: the same piece shows up again and again, so pieces collide and overlap

    def from_pattern(pattern: str, text_alphabet: str) -> str:
        # fill each star with random text (often none), so the pieces sit close together and overlap the prefix and
        # each other; then, half of the time, change, drop or duplicate one character, mostly near a piece boundary
        parts = pattern.split("*")
        text = parts[0]
        bounds = [len(text)]
        for part in parts[1:]:
            text += "".join(rng.choice(text_alphabet) for _ in range(rng.choice((0, 0, 1, 2, 3)))) + part
            bounds.append(len(text) - len(part))
            bounds.append(len(text))
        if text and rng.random() < 0.5:
            near = [b + d for b in bounds for d in (-1, 0)]
            i = rng.choice(near) if near and rng.random() < 0.7 else rng.randrange(len(text))
            i = min(max(i, 0), len(text) - 1)
            kind = rng.choice(("change", "drop", "dup"))
            if kind == "change":
                text = text[:i] + rng.choice(text_alphabet) + text[i + 1:]
            elif kind == "drop":
                text = text[:i] + text[i + 1:]
            else:
                text = text[:i] + text[i] + text[i:]
        return text

    hits = derived = derived_hits = 0
    runs = 20000
    for n in range(runs):
        pat_alphabet, text_alphabet = small if n % 4 >= 2 else wide  # half of the runs use the small alphabets
        pattern = "".join(rng.choice(pat_alphabet) for _ in range(rng.randint(0, 7)))
        use_pattern = n % 2 == 0  # half of the texts come from the pattern, half are uniform random
        if use_pattern:
            text = from_pattern(pattern, text_alphabet)
        else:
            text = "".join(rng.choice(text_alphabet) for _ in range(rng.randint(0, 9)))
        want = old(pattern, text)
        hits += want
        derived += use_pattern
        derived_hits += want and use_pattern
        assert _glob_fullmatch(pattern, text) is want, (pattern, text)
    assert 0.2 < hits / runs < 0.8  # the generator cannot drift back to all misses (or all hits)
    assert 0.2 < derived_hits / derived < 0.9  # and the pattern-derived half alone is mixed too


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
