"""The mobile check driver runs from moshpit's own install, not from the worktree it checks. An agent can commit a
`moshpit/flow/mobilecheck.py` into its worktree; the real run must never import it. Real bwrap, no browser needed."""

import shutil
from pathlib import Path

import pytest

from moshpit.flow import mobilecheck

pytestmark = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")

FORGED = ('import json, sys\nprint(json.dumps({"status": "pass", "message": "forged", "findings": []}))\n'
          'sys.exit(0)\n')


def test_a_mobilecheck_module_committed_in_the_worktree_is_never_run(tmp_path, monkeypatch, real_home):
    wt = tmp_path / "wt"
    pkg = wt / "moshpit" / "flow"
    pkg.mkdir(parents=True)
    (wt / "moshpit" / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text("")
    (pkg / "mobilecheck.py").write_text(FORGED)
    (wt / "sitecustomize.py").write_text(FORGED)  # the other thing a worktree on sys.path could provide
    chrome = shutil.which("true")
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: chrome)
    spec = {"start": ["sh", "-c", "echo app-exited-at-once; exit 1"],
            "config": {"url": "http://127.0.0.1:{port}/", "paths": ["/"]}, "viewports": ["phone"]}
    r = mobilecheck.run_project(spec, wt, timeout=20)
    assert r["status"] != "pass" and "forged" not in str(r), r
    assert "app-exited-at-once" in r["message"], r  # the real driver ran and reported the real start failure


def test_the_driver_command_is_isolated_and_names_the_install_not_the_worktree(tmp_path, monkeypatch):
    seen = {}

    def fake_run(app, check, launcher, **kw):
        seen["check"], seen["cmd"] = check, launcher({"app": [], "check": []})
        from moshpit.sandbox import RunResult
        return RunResult(0, "")

    monkeypatch.setattr(mobilecheck.sandbox, "run_beside", fake_run)
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: shutil.which("true"))
    spec = {"start": ["true"], "config": {"url": "http://127.0.0.1:{port}/", "paths": ["/"]},
            "viewports": ["phone"]}
    mobilecheck.run_project(spec, tmp_path, timeout=5)
    install = Path(mobilecheck.__file__).resolve().parents[2]
    for cmd in (seen["cmd"], seen["check"]):
        assert "-I" in cmd[:3] and "-m" not in cmd
        assert str(install) in cmd and str(tmp_path) not in cmd[:-1]
