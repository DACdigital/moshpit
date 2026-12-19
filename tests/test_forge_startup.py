"""moshpit's own environment never holds a MOSHPIT_FORGE_* variable: not in os.environ, not in /proc/<pid>/environ."""

import logging
import os
import subprocess
import sys

import pytest

from moshpit import startup

FAKE = "FAKE-token"

# The child a project command would be: started with forge_free_env, it reads its parent's /proc environ.
SCRIPT = """
import subprocess, sys
from moshpit import startup
from moshpit.privacy import forge_free_env
startup.scrub_forge_env()
r = subprocess.run(["sh", "-c", "tr '\\\\0' '\\\\n' < /proc/$PPID/environ"], env=forge_free_env(),
                   capture_output=True, text=True)
print(r.stdout)
"""


def _run(tmp_path, extra_env, script=SCRIPT):
    f = tmp_path / "probe.py"
    f.write_text(script)
    env = {**os.environ, **extra_env}
    env.pop("MOSHPIT_ENV_SCRUBBED", None)
    return subprocess.run([sys.executable, str(f)], env=env, capture_output=True, text=True, timeout=60)


def test_a_child_cannot_read_the_token_from_moshpits_proc_environ(tmp_path):
    out = _run(tmp_path, {"MOSHPIT_FORGE_FAKE": FAKE})
    assert out.returncode == 0, out.stderr
    assert "PATH=" in out.stdout  # the probe really read an environ
    assert FAKE not in out.stdout and "MOSHPIT_FORGE_FAKE" not in out.stdout


def test_without_the_hook_the_probe_does_see_it(tmp_path):
    """The probe itself works: with no startup hook the same child finds the token."""
    out = _run(tmp_path, {"MOSHPIT_FORGE_FAKE": FAKE}, SCRIPT.replace("startup.scrub_forge_env()", "pass"))
    assert FAKE in out.stdout


def test_the_warning_names_the_variables_and_never_the_values(tmp_path):
    out = _run(tmp_path, {"MOSHPIT_FORGE_FAKE": FAKE, "MOSHPIT_FORGE_OTHER": "FAKE-two"})
    assert out.stderr.count("MOSHPIT_FORGE_FAKE") == 1 and out.stderr.count("MOSHPIT_FORGE_OTHER") == 1  # one message
    assert FAKE not in out.stderr and "FAKE-two" not in out.stderr


def test_nothing_set_means_no_exec_and_no_warning(caplog):
    called = []
    with caplog.at_level(logging.WARNING):
        assert startup.scrub_forge_env({"PATH": "/bin"}, execve=lambda *a: called.append(a)) == []
    assert called == [] and not caplog.records


def test_the_exec_has_the_same_argv_and_a_clean_env(caplog):
    called = []
    env = {"PATH": "/bin", "MOSHPIT_FORGE_A": "FAKE-1", "MOSHPIT_FORGE_B": "FAKE-2", "KEEP": "1"}
    with caplog.at_level(logging.WARNING):
        startup.scrub_forge_env(env, execve=lambda *a: called.append(a), orig_argv=["python", "-m", "x", "--flag"])
    (path, argv, new_env), = called
    assert path == sys.executable and argv == [sys.executable, "-m", "x", "--flag"]
    assert not any(k.startswith("MOSHPIT_FORGE_") for k in new_env) and new_env["KEEP"] == "1"
    assert env == {"PATH": "/bin", "KEEP": "1", "MOSHPIT_ENV_SCRUBBED": "1"}  # the live mapping is scrubbed too
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "MOSHPIT_FORGE_A" in text and "MOSHPIT_FORGE_B" in text and "FAKE-" not in text


def test_an_exec_loop_is_refused(caplog):
    called = []
    env = {"MOSHPIT_ENV_SCRUBBED": "1", "MOSHPIT_FORGE_A": "FAKE-1"}  # a re-executed process that still has one
    startup.scrub_forge_env(env, execve=lambda *a: called.append(a), orig_argv=["python"])
    assert called == [] and "MOSHPIT_FORGE_A" not in env


def test_a_failed_exec_still_leaves_a_clean_os_environ():
    def boom(*a):
        raise OSError("no exec")
    env = {"MOSHPIT_FORGE_A": "FAKE-1"}
    startup.scrub_forge_env(env, execve=boom, orig_argv=["python"])
    assert "MOSHPIT_FORGE_A" not in env


def test_main_scrubs_before_it_imports_anything_else(monkeypatch):
    import moshpit

    order = []
    monkeypatch.setattr(startup, "scrub_forge_env", lambda *a, **k: order.append("scrub") or [])
    monkeypatch.setattr("moshpit.cli.main", lambda: order.append("cli") or 0)
    with pytest.raises(SystemExit):
        moshpit.main()
    assert order == ["scrub", "cli"]


def test_the_app_factory_refuses_to_start_with_a_forge_variable(tmp_path, monkeypatch):
    """A server started without main (uvicorn on the factory, a script) must not hold the token either."""
    from moshpit.api import create_app

    monkeypatch.setenv("MOSHPIT_FORGE_FAKE", FAKE)
    with pytest.raises(RuntimeError) as e:
        create_app(tmp_path / "x.db")
    assert "MOSHPIT_FORGE_FAKE" in str(e.value) and FAKE not in str(e.value)


def test_a_server_started_by_uvicorn_on_the_module_is_clean_or_refuses(tmp_path):
    """The uvicorn path: importing and building the app in a process that has the variable does not start."""
    code = ("from moshpit.api import create_app\n"
            f"create_app(r'{tmp_path / 'x.db'}')\nprint('started')\n")
    out = subprocess.run([sys.executable, "-c", code], env={**os.environ, "MOSHPIT_FORGE_FAKE": FAKE},
                         capture_output=True, text=True, timeout=60)
    assert "started" not in out.stdout and out.returncode != 0 and FAKE not in out.stderr
