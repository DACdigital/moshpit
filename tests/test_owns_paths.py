"""Table tests for the cleaning of a task's owns paths: accepted spellings, refusals, limits, stored entries."""

import pytest

from moshpit.flow.paths import MAX_ENTRY, MAX_OWNS, normalise_owns, normalise_stored


@pytest.mark.parametrize(("raw", "expected"), [
    ("src/api.py", "src/api.py"),
    ("./src/api.py", "src/api.py"),
    ("src//api.py", "src/api.py"),
    ("src/api.py/", "src/api.py"),
    ("src\\api.py", "src/api.py"),
    ("a/../b.py", "b.py"),
    ("..notes/a.md", "..notes/a.md"),
    ("  src/api.py  ", "src/api.py"),
], ids=["plain", "dot-prefix", "double-slash", "trailing-slash", "backslash", "dotdot-inside",
        "two-dots-name", "padded"])
def test_normalise_owns_cleans_each_spelling(raw, expected):
    assert normalise_owns([raw]) == [expected]


def test_normalise_owns_keeps_order_and_drops_repeats():
    owns = ["docs/b.md", "./docs/a.md", "docs//b.md", "docs/a.md", "src\\c.py"]
    assert normalise_owns(owns) == ["docs/b.md", "docs/a.md", "src/c.py"]


@pytest.mark.parametrize("owns", [
    [""],
    ["   "],
    ["/src/api.py"],
    ["//server/share"],
    ["C:/src/api.py"],
    ["C:\\src\\api.py"],
    ["\\src\\api.py"],
    [".."],
    ["../x.py"],
    ["docs/../../x.py"],
    ["."],
    ["./"],
    ["a\x00b"],
    ["docs/\x7f"],
    ["docs/\u2028"],
], ids=["empty", "spaces-only", "absolute", "double-slash-root", "drive-letter", "drive-backslash",
        "backslash-absolute", "dotdot", "dotdot-prefix", "escapes-via-middle", "dot", "dot-slash-only", "nul",
        "delete-char", "line-separator"])
def test_normalise_owns_refuses_each_bad_entry(owns):
    with pytest.raises(ValueError):
        normalise_owns(owns)


def test_empty_entry_is_refused_by_its_own_message():
    with pytest.raises(ValueError, match="empty"):
        normalise_owns([""])


@pytest.mark.parametrize(("count", "refused"), [(MAX_OWNS, False), (MAX_OWNS + 1, True)],
                         ids=["at-limit", "one-over"])
def test_entry_count_limit(count, refused):
    owns = [f"f{i}.py" for i in range(count)]
    if refused:
        with pytest.raises(ValueError):
            normalise_owns(owns)
    else:
        assert normalise_owns(owns) == owns


@pytest.mark.parametrize(("length", "refused"), [(MAX_ENTRY, False), (MAX_ENTRY + 1, True)],
                         ids=["at-limit", "one-over"])
def test_entry_length_limit(length, refused):
    raw = "x" * length
    if refused:
        with pytest.raises(ValueError):
            normalise_owns([raw])
    else:
        assert normalise_owns([raw]) == [raw]


@pytest.mark.parametrize("bad", ["/abs/path", "..", "  ", 7],
                         ids=["absolute", "dotdot", "spaces-only", "not-a-string"])
def test_normalise_stored_keeps_a_bad_entry_as_stored(bad):
    assert normalise_stored(["./docs/a.md", bad]) == ["docs/a.md", bad]