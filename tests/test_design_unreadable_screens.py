"""A list of screens that cannot be read: no designer is started for it, because it could save nothing."""

from pathlib import Path

import pytest

from tests.test_autopilot_advance import advance, auto, designers, idle, rows  # noqa: F401  (auto is a fixture)
from tests.test_design_finished import flow, start, stop, turn_over  # noqa: F401  (flow is a fixture)

LIST = ".moshpit/design/v1/screens.yaml"


def a_link(path: Path) -> None:
    good = path.with_name("elsewhere.yaml")
    path.rename(good)
    path.symlink_to(good)


SPOILED = {
    "not yaml": lambda path: path.write_text("screens: [\n"),
    "an impossible date": lambda path: path.write_text("screens: 2026-13-45\n"),
    "nested too deep": lambda path: path.write_text("[" * 100_000),
    "not text": lambda path: path.write_bytes(b"\xff\xfe\x00"),
    "a link": a_link,
}


def stopped_version(f, repo) -> Path:
    """Version 1 with one screen, its designer stopped. Returns its list of screens."""
    run = start(f)
    turn_over(f)
    stop(f, run)
    return repo / LIST


def refused(r) -> str:
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "UNSAFE_DESIGN_PATH", r.text
    return r.json()["error"]["message"]


@pytest.mark.parametrize("spoil", SPOILED)
def test_start_is_refused_and_says_which_file(flow, repo, spoil):
    f = flow
    SPOILED[spoil](stopped_version(f, repo))
    before = designers(f)
    message = refused(f.post("/design/start"))
    assert LIST in message and "fix or remove" in message
    assert f.get("/design").json()["start_refused"] == message
    assert designers(f) == before


def test_start_works_once_the_file_is_removed(flow, repo):
    f = flow
    path = stopped_version(f, repo)
    path.write_text("screens: [\n")
    refused(f.post("/design/start"))
    path.unlink()
    assert f.get("/design").json()["start_refused"] is None
    start(f)


def test_at_an_open_gate_the_words_name_the_approval_first(flow, repo):
    f = flow
    path = stopped_version(f, repo)
    f.ok(f.post("/design/approve"), 201)
    path.write_text("screens: [\n")
    assert "reject the design approval in Approvals" in refused(f.post("/design/start"))


def test_a_change_request_is_refused_and_makes_no_new_version(flow, repo):
    f = flow
    stopped_version(f, repo).write_text("screens: [\n")
    before = designers(f)
    assert LIST in refused(f.post("/design/request-changes", {"note": "a bigger title"}))
    assert f.get("/design").json()["current"] == 1
    assert designers(f) == before


def test_autopilot_gives_up_at_once_with_the_reason(auto, repo):
    f = auto

    async def draws_nothing(client, text, tools):
        pass

    f.script.on["designer"] = draws_nothing
    advance(f)
    idle(f)
    path = repo / LIST
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("screens: [\n")
    advance(f)
    advance(f)
    (step, why), = rows(f, "autopilot gave up")
    assert (step, why["tries"]) == ("design", 0) and "screens.yaml" in why["reason"], why
    assert designers(f) == 1


def test_an_open_designer_run_is_named_before_the_file(flow, repo):
    f = flow
    start(f)
    turn_over(f)
    (repo / LIST).write_text("screens: [\n")
    r = f.post("/design/start")
    assert r.status_code == 409 and "run is still open" in r.json()["error"]["message"], r.text
    assert "run is still open" in f.get("/design").json()["start_refused"]
