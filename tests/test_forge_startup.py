"""moshpit refuses to start when its environment holds a forge token, and warns about other credentials.

Every case runs a real child process: the refusal reads /proc/self/environ, the environment the process was started
with, and a test process cannot change that for itself."""

import os
import subprocess
import sys

import pytest
import yaml

from moshpit import db
from moshpit.privacy import minimal_env, project_env
from tests.forge_helpers import write_token

FAKE = "FAKE-token-value"
APP = "from moshpit.api import create_app\nimport sys\ncreate_app(sys.argv[1])\nprint('started')\n"


PROBE = r'''
import subprocess, sys
from moshpit.api import create_app
from moshpit.privacy import project_env
create_app(sys.argv[1])
code = "import os; print(open('/proc/%d/environ' % os.getppid(), 'rb').read().replace(bytes(1), b'\\n').decode())"
r = subprocess.run([sys.executable, "-c", code], env=project_env(), capture_output=True, text=True)
print(r.stdout)
'''


def child(code: str, *args: str, env: dict | None = None):
    """Run `code` in a new Python with exactly this env (plus what Python needs to find moshpit)."""
    base = minimal_env(extra=("PYTHONPATH", "VIRTUAL_ENV"))
    return subprocess.run([sys.executable, "-c", code, *args], env={**base, **(env or {})}, capture_output=True,
                          text=True, timeout=30)  # a server that wrongly starts is stopped by the timeout


def output(r) -> str:
    return r.stdout + r.stderr


def cli(*args: str, env: dict | None = None):
    return child("import moshpit; moshpit.main()", *args, env=env)


# The refusal ---------------------------------------------------------------------------------------------------

def test_moshpit_refuses_to_start_with_a_forge_variable(tmp_path):
    r = cli("serve", "--db", str(tmp_path / "db" / "x.db"), env={"MOSHPIT_FORGE_FAKE": FAKE})
    assert r.returncode == 2
    text = output(r)
    assert "MOSHPIT_FORGE_FAKE" in text and FAKE not in text
    assert "<data dir>/forge/<name>.token" in text and "unset" in text
    assert not (tmp_path / "db" / "x.db").exists()  # nothing else ran


def test_every_variable_is_named_and_no_value_is_printed(tmp_path):
    r = cli("serve", "--db", str(tmp_path / "db" / "x.db"), env={"MOSHPIT_FORGE_A": FAKE, "MOSHPIT_FORGE_B": "FAKE-two"})
    text = output(r)
    assert r.returncode == 2 and "MOSHPIT_FORGE_A" in text and "MOSHPIT_FORGE_B" in text
    assert FAKE not in text and "FAKE-two" not in text


def test_a_preset_marker_does_not_let_it_through(tmp_path):
    r = cli("serve", "--db", str(tmp_path / "db" / "x.db"), env={"MOSHPIT_FORGE_FAKE": FAKE, "MOSHPIT_ENV_SCRUBBED": "1"})
    assert r.returncode == 2 and FAKE not in output(r)


def test_the_app_factory_refuses_for_a_server_not_started_by_main(tmp_path):
    r = child(APP, str(tmp_path / "db" / "x.db"), env={"MOSHPIT_FORGE_FAKE": FAKE})
    text = output(r)
    assert r.returncode != 0 and "started" not in r.stdout
    assert "MOSHPIT_FORGE_FAKE" in text and FAKE not in text


def test_the_app_factory_reads_the_start_environment_not_os_environ(tmp_path):
    """A variable removed from os.environ after the start is still in /proc/self/environ: still refused."""
    code = "import os\nos.environ.pop('MOSHPIT_FORGE_FAKE')\n" + APP
    r = child(code, str(tmp_path / "db" / "x.db"), env={"MOSHPIT_FORGE_FAKE": FAKE})
    assert r.returncode != 0 and "started" not in r.stdout and "MOSHPIT_FORGE_FAKE" in output(r)


def test_a_clean_start_works(tmp_path):
    r = child(APP, str(tmp_path / "db" / "x.db"))
    assert r.returncode == 0 and "started" in r.stdout, output(r)


def test_nothing_ever_holds_the_token_a_child_could_read(tmp_path):
    """The old leak: a project command reads its parent's /proc environ. Now moshpit never runs with the token."""
    probe = PROBE
    ok = child(probe, str(tmp_path / "db" / "x.db"))
    assert ok.returncode == 0, output(ok)
    assert "PATH=" in ok.stdout and FAKE not in ok.stdout  # the probe read a real environ
    refused = child(probe, str(tmp_path / "db" / "y.db"), env={"MOSHPIT_FORGE_FAKE": FAKE})
    assert refused.returncode != 0 and FAKE not in output(refused)


# GH_TOKEN and GITHUB_TOKEN with forge mode ---------------------------------------------------------------------

def forge_project(tmp_path, on: bool = True):
    path = tmp_path / "db" / "x.db"
    db.init_db(path)
    conn = db.connect(path)
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at, main_branch) VALUES ('p', 'u', 'P', '/r', 't', 'main')")
    conn.commit()
    conn.close()
    write_token(tmp_path / "db", "acme", FAKE)
    section = {"push": {"remote": "git@github.com:acme/repo.git", "key": "~/k"}}
    if on:
        section["forge"] = {"kind": "github", "host": "github.com", "token": "acme", "approved": {"by": "Owner", "at": "2026-12-18"}}
    (tmp_path / "db" / "integrations.yaml").write_text(yaml.safe_dump({"p": section}))
    return path


@pytest.mark.parametrize("name", ["GH_TOKEN", "GITHUB_TOKEN"])
def test_a_github_token_in_the_environment_is_refused_when_a_project_uses_forge_mode(tmp_path, name):
    path = forge_project(tmp_path)
    r = child(APP, str(path), env={name: FAKE})
    text = output(r)
    assert r.returncode != 0 and "started" not in r.stdout
    assert name in text and FAKE not in text and "unset" in text


@pytest.mark.parametrize("state", ["not_approved", "invalid"])
@pytest.mark.parametrize("name", ["GH_TOKEN", "GITHUB_TOKEN"])
def test_a_github_token_is_refused_for_any_project_with_a_forge_section(tmp_path, name, state):
    path = forge_project(tmp_path)
    doc = yaml.safe_load((tmp_path / "db" / "integrations.yaml").read_text())
    if state == "not_approved":
        del doc["p"]["forge"]["approved"]
    else:
        doc["p"]["forge"]["host"] = "example.com"
    (tmp_path / "db" / "integrations.yaml").write_text(yaml.safe_dump(doc))
    r = child(APP, str(path), env={name: FAKE})
    assert r.returncode != 0 and "started" not in r.stdout
    assert name in output(r) and FAKE not in output(r)


@pytest.mark.parametrize("name", ["GH_TOKEN", "GITHUB_TOKEN"])
def test_a_github_token_alone_is_not_refused_when_no_project_uses_forge_mode(tmp_path, name):
    path = forge_project(tmp_path, on=False)
    r = child(APP, str(path), env={name: FAKE})
    assert r.returncode == 0 and "started" in r.stdout, output(r)


def test_a_github_token_alone_is_not_refused_with_no_project_at_all(tmp_path):
    r = child(APP, str(tmp_path / "db" / "x.db"), env={"GH_TOKEN": FAKE})
    assert r.returncode == 0 and "started" in r.stdout, output(r)


# The warning ---------------------------------------------------------------------------------------------------

def test_cloud_credentials_and_the_ssh_agent_are_warned_about_by_name_only(tmp_path):
    env = {"AWS_SECRET_ACCESS_KEY": "FAKE-aws", "GOOGLE_API_KEY": "FAKE-google", "AZURE_CLIENT_SECRET": "FAKE-azure",
           "SSH_AUTH_SOCK": "/FAKE-sock"}
    r = child(APP, str(tmp_path / "db" / "x.db"), env=env)
    assert r.returncode == 0 and "started" in r.stdout, output(r)  # a warning, not a refusal
    for name in env:
        assert name in r.stderr
    for value in ("FAKE-aws", "FAKE-google", "FAKE-azure", "/FAKE-sock"):
        assert value not in output(r)


def test_no_warning_without_such_variables(tmp_path):
    r = child(APP, str(tmp_path / "db" / "x.db"))
    assert "AWS_" not in r.stderr and "SSH_AUTH_SOCK" not in r.stderr


def test_the_old_reexec_is_gone():
    from moshpit import startup
    assert not hasattr(startup, "scrub_forge_env") and not hasattr(startup, "MARKER")
    assert not hasattr(startup, "require_clean_env")
    assert os.environ.get("MOSHPIT_ENV_SCRUBBED") is None
    assert project_env({"MOSHPIT_ENV_SCRUBBED": "1"}) == {}
