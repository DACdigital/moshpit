"""An error that a sandbox, acceptance or mobile-check path catches must not put its own text in a result or an event:
the text can hold a path or a secret. One table: each site is made to fail with an error whose message holds a marker,
and the marker must be in no result, message or event. The detail stays in the server log."""

import json
import logging

import pytest

from moshpit import sandbox
from moshpit.flow import acceptance, mobilecheck

MARKER = "/home/FAKE-user/FAKE-secret-marker"


def _sandbox_plain(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))
    monkeypatch.setattr(sandbox, "build_bwrap", lambda *a, **k: (_ for _ in ()).throw(sandbox.BindRefused(MARKER)))
    r = sandbox.run_project_command("true", kind="test", cwd=tmp_path, timeout=5)
    return json.dumps([r.limit, r.reason, r.stdout])


def _sandbox_pasta(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "user_net_tool", lambda: ("pasta", "pasta"))
    monkeypatch.setattr(sandbox, "NETWORK_KINDS", ("test",))
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))
    monkeypatch.setattr(sandbox, "build_bwrap", lambda *a, **k: (_ for _ in ()).throw(sandbox.BindRefused(MARKER)))
    r = sandbox.run_project_command("true", kind="test", cwd=tmp_path, timeout=5, network="user")
    return json.dumps([r.limit, r.reason, r.stdout])


def _acceptance(tmp_path, monkeypatch):
    monkeypatch.setattr(acceptance, "_run_group", lambda *a, **k: (0, ""))
    monkeypatch.setattr(acceptance, "_read_junit",
                        lambda p: (_ for _ in ()).throw(acceptance.ReadError(MARKER)))
    wt = tmp_path / "wt"
    wt.mkdir()
    spec = {"item": "it", "command": "true", "pid": "demo", "scenarios": [{"id": "S1"}]}
    return json.dumps(acceptance.run({}, spec, wt, tmp_path / "data", task_id="T-1", commit=None, timeout=5))


def _mobile_drive(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mobilecheck, "drive", lambda job: (_ for _ in ()).throw(RuntimeError(MARKER)))
    mobilecheck.main(["--drive", "{}"])
    return capsys.readouterr().out


def _mobile_pages(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mobilecheck, "check_pages", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(MARKER)))
    mobilecheck.main(["http://127.0.0.1:1/"])
    return capsys.readouterr().out


SITES = {
    "sandbox plain bind refused": lambda t, m, c: _sandbox_plain(t, m),
    "sandbox pasta bind refused": lambda t, m, c: _sandbox_pasta(t, m),
    "acceptance results refused": lambda t, m, c: _acceptance(t, m),
    "mobile check drive broke": _mobile_drive,
    "mobile check pages broke": _mobile_pages,
}


@pytest.mark.parametrize("site", sorted(SITES))
def test_a_caught_error_text_is_not_in_the_result(site, tmp_path, monkeypatch, capsys, caplog):
    with caplog.at_level(logging.WARNING):
        out = SITES[site](tmp_path, monkeypatch, capsys)
    assert out.strip() and MARKER not in out and "FAKE-secret" not in out
    assert any(MARKER in r.getMessage() for r in caplog.records), "the detail belongs in the server log"
