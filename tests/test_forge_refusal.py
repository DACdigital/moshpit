"""A project that may not use forge mode (the Bash sandbox is off) is refused at the one place that decides the mode,
so every caller that acts on it sees the refusal, not only the UI text. One table over forge_mode and every caller."""

import datetime

import pytest
import yaml

from moshpit import startup
from moshpit.flow import forge_flow
from moshpit.integrations import forge_config, review_post
from moshpit.workers import claude
from tests.forge_helpers import write_token


@pytest.fixture
def project(data_dir, conn, monkeypatch):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.commit()
    write_token(data_dir, "acme", "FAKE-forge-token")
    doc = {"push": {"remote": "git@github.com:acme/repo.git", "key": "~/k"},
           "forge": {"kind": "github", "host": "github.com", "token": "acme",
                     "approved": {"by": "Owner", "at": datetime.date(2026, 12, 18)}}}
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump({"p": doc}))
    monkeypatch.delenv("MOSHPIT_BASH_SANDBOX", raising=False)
    return {"id": "p", "repo_path": "/r"}


def _never(*a, **k):
    raise AssertionError("a forge tool ran although forge mode is refused")


def _forge_mode(conn, project):
    m = forge_config.forge_mode(conn, project)
    return (m.on, m.code, m.reason, m.config is not None) == (False, "refused", claude.FORGE_REFUSED, True)


def _ensure_pr(conn, project):
    r = forge_flow.ensure_pr(conn, project, {"id": "t"}, runner=_never)
    return r["kind"] == "off" and r["reason"] == claude.FORGE_REFUSED


def _mark_ready(conn, project):
    r = forge_flow.mark_pr_ready(conn, project, {"id": "t"}, runner=_never)
    return r["kind"] == "off" and r["reason"] == claude.FORGE_REFUSED


def _host_for(conn, project):
    return review_post.host_for(conn, project, "/d", runner=_never) is None


# every site that asks for the mode, and what it must do when the mode is refused
SITES = {"forge_mode": _forge_mode, "forge_flow.ensure_pr": _ensure_pr, "forge_flow.mark_pr_ready": _mark_ready,
         "review_post.host_for": _host_for}


@pytest.mark.parametrize("site", sorted(SITES))
def test_a_refused_project_is_refused_at_every_acting_site(conn, project, monkeypatch, site):
    assert forge_config.forge_mode(conn, project).on, "precondition: with the sandbox on, the project is in forge mode"
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")
    assert SITES[site](conn, project), site


def test_review_posting_says_why_it_is_off(conn, project, monkeypatch):
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")
    _host_for(conn, project)
    notes = [r["detail"] for r in conn.execute("SELECT detail FROM audit_event WHERE project_id = 'p'")]
    assert any("Bash sandbox is off" in n for n in notes)


def test_startup_still_refuses_a_token_in_the_environment_for_a_refused_project(conn, project, monkeypatch):
    """startup asks only 'is there a forge section': a refused section is one, so the token refusal still holds."""
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")
    monkeypatch.setattr(startup, "start_env_names", lambda: ["GH_TOKEN"])
    with pytest.raises(startup.StartupRefused, match="has a forge section"):
        startup.refuse_github_token_env(conn)
