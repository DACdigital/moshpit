"""An ask that has to wait holds the design gate back, and a first version is not told that it is a copy."""

from moshpit.gates.errors import GateError
from tests.test_autopilot_advance import advance, auto, draws, flow, gates  # noqa: F401  (auto and flow are fixtures)
from tests.test_autopilot_architect import asked, finish, state


def test_an_ask_that_has_to_wait_raises_no_gate_and_is_made_later(auto, monkeypatch):
    f = auto
    finish(f)

    async def busy(pid, version):
        raise GateError(409, "AGENT_BUSY", "all architects are busy")

    with monkeypatch.context() as m:
        m.setattr(f.c.app.state.flow, "request_feasibility", busy)
        advance(f)
        assert gates(f) == [] and asked(f) == []
    advance(f)
    assert len(asked(f)) == 1


def test_the_first_version_is_not_told_that_it_is_a_copy(auto):
    f = auto
    prompts = []

    async def drawn(client, text, tools):
        prompts.append(text)
        await draws(client, text, tools)

    f.script.on["designer"] = drawn
    advance(f)
    f.until(lambda: prompts and state(f) == "stopped", "first version drawn")
    assert "is a copy of" not in prompts[0]
