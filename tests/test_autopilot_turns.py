"""What the end of a designer turn does in the autonomous flow: moshpit stops the run, and a turn without a finished
version is a failed try."""

import asyncio
import json
import pytest
from tests.fakes import result_msg
from tests.test_autopilot_advance import advance, auto, draws, flow  # noqa: F401


def status(f, role="designer"):
    return f.sql("SELECT status FROM agent WHERE role_id = ?", role)[0]["status"]


def run_over(f):
    f.until(lambda: not f.c.app.state.flow.live_run("demo", "designer"), "designer run over")


def tries(f):
    return [json.loads(r["detail"])["reason"] for r in f.sql(
        "SELECT detail FROM audit_event WHERE action = 'autopilot try failed' ORDER BY id")]


def finish(f):
    f.script.on["designer"] = draws
    advance(f)
    f.until(lambda: status(f) == "stopped", "moshpit stopped the designer")


def test_a_finished_turn_stops_the_designer_and_is_no_try(auto):
    f = auto
    finish(f)
    assert tries(f) == []
    assert f.sql("SELECT 1 FROM stop_work") == []  # not a person's stop


@pytest.mark.parametrize("ends", ["no screen", "error", "done without a screen"])
def test_a_turn_without_a_finished_version_is_a_try(auto, ends):
    f = auto
    if ends == "error":
        script = f.sdk.behavior

        async def fails(client, text):
            async for m in script(client, text):
                if type(m).__name__ != "ResultMessage":
                    yield m
            yield result_msg(subtype="error_during_execution", is_error=True)

        f.sdk.behavior = fails
    elif ends == "done without a screen":
        async def done(client, text, tools):
            await tools.done("nothing", [])

        f.script.on["designer"] = done
    advance(f)
    f.until(lambda: tries(f) and status(f) != "waiting", "counted")
    run_over(f)
    assert len(tries(f)) == 1
    if ends == "done without a screen":  # moshpit does not stop a run that ended itself
        assert f.sql("SELECT status FROM run WHERE agent_id = (SELECT id FROM agent WHERE role_id = 'designer')"
                     )[0]["status"] == "finished"


@pytest.mark.parametrize("off", ["switch off", "supervised"])
def test_without_the_autonomous_flow_the_designer_stays(auto, monkeypatch, off):
    f = auto
    if off == "switch off":
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)
    else:
        f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    f.script.on["designer"] = draws
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: status(f) == "waiting", "turn over")
    f.c.portal.call(asyncio.sleep, 0.1)
    assert status(f) == "waiting" and tries(f) == []
