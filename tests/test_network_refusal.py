"""A run gets no network connection to this computer: the sandbox settings, the permission callback, the gate's title
and what a recorded decision may cover."""

import asyncio

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from moshpit import netguard
from moshpit.gates import cover
from moshpit.gates.client import _title, action_string
from moshpit.workers import claude
from moshpit.workers.base import Decision
from moshpit.workers.claude import ClaudeAdapter
from tests.fakes import FakeSDK
from tests.test_claude_adapter import collect, spec

NET = "SandboxNetworkAccess"
LAN4 = next(a for a in netguard.own_addresses() if "." in a and not a.startswith("127."))
ELSEWHERE, ELSEWHERE_TOO = "192.0.2.10", "192.0.2.11"  # RFC 5737: no machine has them


# the sandbox settings -------------------------------------------------------------------------

def test_the_sandbox_denies_every_address_of_this_computer():
    settings, _ = claude.sandbox_settings(())
    denied = settings["network"]["deniedDomains"]
    assert {"localhost", "*.localhost", "127.0.0.1", "::1", "0.0.0.0", "::", *netguard.own_addresses()} <= set(denied)


def test_a_stored_host_for_this_computer_is_not_passed_on():
    stored = ("pypi.org", "*.example.org", "localhost:8000", "api.localhost", "127.0.0.2", "127.0.0.1:80", "2130706433",
              "::1", "[::1]:80", LAN4, f"{LAN4}:8797", f"::ffff:{LAN4}", "*", ELSEWHERE)
    settings, _ = claude.sandbox_settings((), stored)
    assert settings["network"]["allowedDomains"] == ["pypi.org", "*.example.org", ELSEWHERE]


def test_no_run_starts_when_the_addresses_of_this_computer_cannot_be_read(monkeypatch):
    def unreadable():
        raise OSError("getifaddrs failed")

    monkeypatch.setattr(netguard, "own_addresses", unreadable)  # the operating system, at its boundary
    with pytest.raises(claude.SandboxUnavailable, match="addresses of this computer"):
        claude.sandbox_settings(())


# the permission callback ----------------------------------------------------------------------

def run(tmp_path, steps, **kw):
    """One run; `steps(client, adapter, handle)` calls the permission callback as the CLI would."""
    sdk = FakeSDK()
    adapter = ClaudeAdapter(sdk)

    async def go():
        handle = await adapter.start(spec(tmp_path, **kw))
        await collect(adapter, handle)
        try:
            return await steps(sdk.clients[0], adapter, handle)
        finally:
            await adapter.stop(handle)

    return asyncio.run(go())


async def ask(client, adapter, handle, host, decision=None):
    """The answer to one network request, and whether a person or the lead was asked."""
    call = asyncio.create_task(client.call_tool_gate(NET, {"host": host}))
    event = asyncio.create_task(adapter.events(handle).__anext__())
    done, _ = await asyncio.wait({call, event}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
    if call in done:
        event.cancel()
        return call.result(), False
    await adapter.answer(handle, event.result().data["request_id"], decision or Decision(True))
    return await call, True


ROLES = [{}, {"mode": "plan"}, {"main_checkout": True}, {"allowed_tools": [NET]}]


@pytest.mark.parametrize("role", ROLES, ids=["build", "read-only", "main-checkout", "allowed-by-the-role"])
def test_a_request_for_this_computer_is_refused_without_asking(tmp_path, role):
    async def steps(*run_):
        return [await ask(*run_, host) for host in ("localhost", "127.0.0.2", "::1", "0.0.0.0", LAN4, "")]

    for result, asked in run(tmp_path, steps, **role):
        assert isinstance(result, PermissionResultDeny) and result.message == netguard.OWN_HOST_DENY and not asked


def test_a_name_that_does_not_resolve_is_refused_and_the_agent_is_told_why(tmp_path):
    async def steps(*run_):
        return await ask(*run_, "no-such-host.invalid")

    result, asked = run(tmp_path, steps)
    assert isinstance(result, PermissionResultDeny) and "does not resolve" in result.message and not asked


def test_an_approval_covers_one_host_also_when_it_says_to_remember(tmp_path):
    async def steps(*run_):
        yes = Decision(True, remember=True)
        return [await ask(*run_, host, yes) for host in (ELSEWHERE, ELSEWHERE_TOO)]

    for result, asked in run(tmp_path, steps):
        assert isinstance(result, PermissionResultAllow) and asked


# the hook before WebFetch ---------------------------------------------------------------------

def before_fetch(tmp_path, url, **kw):
    """What the PreToolUse hook answers, before any allow rule and before anybody is asked."""
    async def steps(client, _adapter, _handle):
        hook = client.options.hooks["PreToolUse"][0].hooks[0]
        return await hook({"tool_name": "WebFetch", "tool_input": {"url": url, "prompt": "x"}}, None, None)

    return run(tmp_path, steps, **kw)


FETCH_ROLES = [{}, {"mode": "plan"}, {"main_checkout": True}, {"allowed_tools": ["WebFetch"]},
               {"mode": "plan", "connectors": (), "allowed_tools": ["WebFetch"]}]


@pytest.mark.parametrize("role", FETCH_ROLES, ids=["build", "read-only", "main-checkout", "allowed-by-the-role",
                                                   "source-fetcher"])
def test_a_fetch_from_this_computer_is_refused_for_every_role(tmp_path, role):
    for url in ("https://127.0.0.1/", f"http://{LAN4}:8797/v1/projects", "https://localhost/"):
        answer = before_fetch(tmp_path, url, **role)["hookSpecificOutput"]
        assert (answer["permissionDecision"], answer["permissionDecisionReason"]) == ("deny", netguard.OWN_HOST_DENY)


def test_a_fetch_from_another_computer_goes_on_as_before(tmp_path):
    assert before_fetch(tmp_path, f"https://{ELSEWHERE}/") == {"continue_": True}


# the gate and recorded decisions --------------------------------------------------------------

def test_the_gate_names_the_host():
    action = {"tool": NET, "input": {"host": "example.org"}}
    assert action_string(action) == f"{NET}(example.org)"
    assert _title("risky", action, action_string(action)) == f"Allow {NET}(example.org)"


def test_a_long_host_is_cut_in_the_middle_so_its_owner_shows():
    host = "a." * 110 + "owner.example"
    title = _title("risky", {"tool": NET, "input": {"host": host}}, f"{NET}({host})")
    assert len(title) <= 200 and title.startswith(f"Allow {NET}(a.a.") and title.endswith("owner.example)")


def test_another_long_title_is_cut_at_the_end():
    command = "echo " + "a" * 300
    action = {"tool": "Bash", "input": {"command": command}}
    assert _title("risky", action, action_string(action)) == f"Allow Bash({command})"[:200]


def test_no_recorded_decision_covers_a_network_request():
    with pytest.raises(cover.CoverError, match="one run"):
        cover.parse(f"risky {NET}(example.org)")
    saved = {"id": "D-1", "question": "q", "answer": "a", "covers": f"risky {NET}(example.org)", "replaced_by": None,
             "lead": False}
    assert cover.covering_decision([saved], "risky", action=f"{NET}(example.org)") is None
