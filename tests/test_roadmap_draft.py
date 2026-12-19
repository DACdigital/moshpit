"""The Roadmap page shows the architect's draft roadmap while the planner has no roadmap, and only then."""

import os

import pytest

from tests.flow_env import make_api
from tests.test_roadmap_view import PLAN

HEAD = "# Architecture\n\n"
ROADMAP = "## First roadmap\n\n"


@pytest.fixture
def empty(tmp_path, repo, monkeypatch):
    """A project with no planner roadmap."""
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f


def write_arch(f, data: bytes | str) -> None:
    d = f.repo / ".moshpit" / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    (d / "architecture.md").write_bytes(data.encode() if isinstance(data, str) else data)


def view(f) -> dict:
    r = f.get("/roadmap/view")
    assert r.status_code == 200, r.text
    return r.json()


def test_a_roadmap_section_shows_as_a_draft_while_the_planner_has_none(empty):
    write_arch(empty, HEAD + ROADMAP + "### Phase 1\n\n- Login\n- Cart\n\nThen polish.\n\n## Risks and unknowns\n\nNone.\n")
    v = view(empty)
    assert v["phases"] == []
    assert v["draft"] == {"blocks": [
        {"kind": "heading", "text": "Phase 1"}, {"kind": "bullet", "text": "Login"},
        {"kind": "bullet", "text": "Cart"}, {"kind": "paragraph", "text": "Then polish."}]}


def test_the_draft_is_gone_once_the_planner_roadmap_exists(build_api):
    client, f = build_api()
    with client:
        write_arch(f, HEAD + ROADMAP + "- Login\n")
        f.plan_and_approve_specs(PLAN)
        v = view(f)
        assert [p["id"] for p in v["phases"]] == ["M0", "M1", "M2"]
        assert v["draft"] is None


# Not-a-draft inputs: the page still loads, with no draft and no error text --------------------------

BIG = HEAD + ROADMAP + "x" * 70_000 + "\n"
NOT_A_DRAFT = {
    "no file": None,
    "no roadmap section": HEAD + "## Risks and unknowns\n\nNone.\n",
    "empty section": HEAD + ROADMAP + "\n\n## Risks and unknowns\n\nNone.\n",
    "blank section": HEAD + ROADMAP + "   \n \t\n",
    "oversized file": BIG,
    "not UTF-8": HEAD.encode() + ROADMAP.encode() + b"Phase \xff\xfe\n",
}


@pytest.mark.parametrize("name", NOT_A_DRAFT)
def test_a_missing_empty_oversized_or_bad_file_gives_no_draft(empty, name):
    if NOT_A_DRAFT[name] is not None:
        write_arch(empty, NOT_A_DRAFT[name])
    r = empty.get("/roadmap/view")
    assert r.status_code == 200 and r.json() == {"phases": [], "draft": None}
    assert str(empty.repo) not in r.text and "Traceback" not in r.text


def test_a_symlink_as_the_file_gives_no_draft_and_leaks_nothing(empty, tmp_path):
    secret = tmp_path / "outside.md"
    secret.write_text(HEAD + ROADMAP + "TOPSECRET\n")
    d = empty.repo / ".moshpit" / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    (d / "architecture.md").symlink_to(secret)
    r = empty.get("/roadmap/view")
    assert r.status_code == 200 and r.json()["draft"] is None
    assert "TOPSECRET" not in r.text and str(tmp_path) not in r.text


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_a_directory_or_fifo_as_the_file_gives_no_draft(empty, kind):
    d = empty.repo / ".moshpit" / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    if kind == "directory":
        (d / "architecture.md").mkdir()
    else:
        os.mkfifo(d / "architecture.md")
    assert view(empty)["draft"] is None


# What the page may show: blocks of plain text, never markup ----------------------------------------

LONG = "w" * 5000
BLOCKS = {
    "heading levels": ("# A\n## Not a known section title\n### B", [
        {"kind": "heading", "text": "A"}, {"kind": "heading", "text": "Not a known section title"},
        {"kind": "heading", "text": "B"}]),
    "bullets with - and *": ("- one\n* two", [{"kind": "bullet", "text": "one"}, {"kind": "bullet", "text": "two"}]),
    "lines of one paragraph join": ("first\nsecond\n\nthird", [
        {"kind": "paragraph", "text": "first second"}, {"kind": "paragraph", "text": "third"}]),
    "script tag stays text": ("<script>alert(1)</script>", [{"kind": "paragraph", "text": "<script>alert(1)</script>"}]),
    "html tag stays text": ("- <img src=x onerror=alert(1)>", [{"kind": "bullet", "text": "<img src=x onerror=alert(1)>"}]),
    "javascript link stays text": ("[go](javascript:alert(1))", [{"kind": "paragraph", "text": "[go](javascript:alert(1))"}]),
    "html in a heading stays text": ("# <b>x</b>", [{"kind": "heading", "text": "<b>x</b>"}]),
    "a very long line is cut": (LONG, [{"kind": "paragraph", "text": "w" * 2000}]),
}


@pytest.mark.parametrize("name", BLOCKS)
def test_the_draft_is_blocks_of_plain_text(empty, name):
    text, expected = BLOCKS[name]
    write_arch(empty, HEAD + ROADMAP + text + "\n")
    assert view(empty)["draft"] == {"blocks": expected}


def test_a_draft_with_very_many_lines_is_cut(empty):
    write_arch(empty, HEAD + ROADMAP + "\n".join(f"- item {i}" for i in range(5000)) + "\n")
    blocks = view(empty)["draft"]["blocks"]
    assert 0 < len(blocks) <= 200 and blocks[0] == {"kind": "bullet", "text": "item 0"}
