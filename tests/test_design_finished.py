"""In an autonomous project moshpit records when the designer has finished a version; Start works again on a
version that was not finished."""

import asyncio
import json

import pytest

from tests.fakes import result_msg
from tests.flow_env import MOCKUP, make_api


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.script.on["designer"] = draws
        yield f


async def draws(client, text, tools):
    await tools.design_write("home", MOCKUP, "Home")


def autonomous(f):
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "autonomous"}))


def markers(f):
    rows = f.sql("SELECT object_id, detail FROM audit_event WHERE action = 'design version finished' ORDER BY id")
    return [(r["object_id"], json.loads(r["detail"])["run"]) for r in rows]


def designer(f):
    return f.sql("SELECT status FROM agent WHERE role_id = 'designer'")[0]["status"]


def start(f):
    return f.ok(f.post("/design/start"), 201)["id"]


def turn_over(f, status="waiting"):
    f.until(lambda: designer(f) == status, f"designer {status}")


def turn_ended(f, run):
    """The turn end of `run` is handled: an open question or a rate limit pause changes the status before it."""
    mgr = f.c.app.state.runs
    f.until(lambda: not mgr.live[("demo", run)].turn_active, "turn ended")
    f.c.portal.call(asyncio.sleep, 0)  # the loop is past the handler


def run_over(f, run):
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE id = ? AND project_id = 'demo' AND ended_at IS NOT NULL", run),
            "run over")


def stop(f, run):
    f.ok(f.post(f"/runs/{run}/stop"), 202)
    f.until(lambda: designer(f) == "stopped", "designer stopped")


@pytest.fixture
def switched_off(monkeypatch):
    """For a test that drives one designer run over several turns: with the autonomous flow on, moshpit stops it."""
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)


@pytest.mark.parametrize("ends", ["turn", "done"])
def test_a_finished_turn_with_a_screen_marks_the_version(flow, ends):
    f = flow
    autonomous(f)
    if ends == "done":
        async def done(client, text, tools):
            await draws(client, text, tools)
            await tools.done("drawn", [])
        f.script.on["designer"] = done
    run = start(f)
    f.until(lambda: markers(f), "marked")
    assert markers(f) == [("v1", run)]


@pytest.mark.usefixtures("switched_off")
def test_a_second_turn_does_not_mark_the_version_again(flow):
    f = flow
    autonomous(f)
    run = start(f)
    turn_over(f)
    f.ok(f.post(f"/runs/{run}/messages", {"text": "bigger"}), 202)
    f.until(lambda: len([c for c in f.script.calls if c[0] == "designer"]) == 2, "second turn")
    turn_over(f)
    assert markers(f) == [("v1", run)]


def test_normal_mode_marks_nothing(flow):
    f = flow
    start(f)
    turn_over(f)
    assert markers(f) == []


def test_a_turn_without_a_screen_marks_nothing(flow):
    f = flow
    autonomous(f)

    async def talks(client, text, tools):
        pass

    f.script.on["designer"] = talks
    run_over(f, start(f))
    assert markers(f) == []


def test_a_turn_that_ends_in_an_error_marks_nothing(flow):
    f = flow
    autonomous(f)
    script = f.sdk.behavior

    async def fails(client, text):
        async for m in script(client, text):
            if type(m).__name__ != "ResultMessage":
                yield m
        yield result_msg(subtype="error_during_execution", is_error=True)

    f.sdk.behavior = fails
    run = start(f)
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'wrote mockup'"), "screen")
    run_over(f, run)
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    assert markers(f) == []


def test_a_turn_that_waits_for_the_po_marks_nothing(flow):
    f = flow
    autonomous(f)

    async def asks(client, text, tools):
        await draws(client, text, tools)
        await tools.ask_po("Which colour?", "c", ["red", "blue"], "red", True, "legal",
                           why="The colour decides the label.",
                           option_effects=["red: ship the red label.", "blue: ship the blue label."])

    f.script.on["designer"] = asks
    start(f)
    turn_over(f, "paused")
    assert markers(f) == []
