"""The sandbox and the runs hide every push key file named in integrations.yaml. While one of them cannot be told,
no project command and no run starts, and the message names the file or the key, never a value."""

import pytest

from moshpit import sandbox
from moshpit.integrations import config
from moshpit.runs.manager import RunError
from tests.run_env import Env
from tests.test_runs import run

SECRET = "hunter2"


def write(data_dir, text):
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / config.FILE).write_text(text)


UNKNOWN = [
    pytest.param("demo: [unclosed\n", "cannot be read", id="broken-yaml"),
    pytest.param(f"demo: {{push: {{key: !!bool {SECRET}}}}}\n", "demo.push.key", id="tagged-bool"),
    pytest.param(f"demo: {{push: {{key: !!timestamp {SECRET}}}}}\n", "demo.push.key", id="tagged-date"),
    pytest.param(f"demo: {{push: {{key: *{SECRET}}}}}\n", "cannot be read", id="alias"),
    pytest.param("demo: {push: {key: /k}}\nother: {since: 2026-02-30}\n", "other.since", id="bad-value-elsewhere"),
    pytest.param(f"- {SECRET}\n", "must be a mapping of project ids", id="not-a-mapping"),
    pytest.param(f"demo: {SECRET}\n", "demo must be a mapping", id="project-not-a-mapping"),
    pytest.param(f"other: {{push: {SECRET}}}\n", "other.push must be a mapping", id="push-not-a-mapping"),
    pytest.param(f"demo: {{push: {{key: [{SECRET}]}}}}\n", "demo.push.key", id="key-not-text"),
    pytest.param("demo: {push: {key: 17}}\n", "demo.push.key", id="key-a-number"),
    pytest.param(f"demo: {{push: {{key: keys/{SECRET}}}}}\n", "demo.push.key", id="key-relative"),
]


@pytest.mark.parametrize(("text", "named"), UNKNOWN)
def test_an_unknown_key_path_refuses_the_sandbox(tmp_path, text, named):
    write(tmp_path, text)

    with pytest.raises(sandbox.BindRefused) as e:
        sandbox.secret_paths(tmp_path)

    message = str(e.value)
    assert config.FILE in message and named in message and SECRET not in message


@pytest.mark.parametrize("text", [None, "", "demo:\n", "demo: {push: }\n", "demo: {push: {remote: x}}\n",
                                  "demo: {push: {key: ''}}\n", "demo: {forge: 7}\n"],
                         ids=["no-file", "empty", "empty-project", "empty-push", "no-key", "empty-key", "other-section"])
def test_a_file_without_a_key_refuses_nothing(tmp_path, text):
    if text is not None:
        write(tmp_path, text)

    assert tmp_path.resolve() in sandbox.secret_paths(tmp_path)


def test_the_keys_of_a_linked_file_are_hidden(tmp_path):
    key = tmp_path / "keys" / "deploy"
    write(tmp_path / "real", f"demo: {{push: {{key: {key}}}}}\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / config.FILE).symlink_to(tmp_path / "real" / config.FILE)

    assert key in sandbox.secret_paths(tmp_path / "data")


def test_a_project_command_does_not_start_and_says_why(tmp_path, monkeypatch):
    write(tmp_path / "data", "other: {push: oops}\n")
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))

    r = sandbox.run_project_command(["true"], kind="test", cwd=tmp_path / "work", timeout=5,
                                    data_dir=tmp_path / "data")

    assert r.limit == "unavailable" and r.returncode is None
    assert "integrations.yaml: other.push must be a mapping" in r.reason


def test_no_run_starts_while_a_key_of_any_project_is_unknown(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    write(tmp_path / "data", "other: {push: oops}\n")

    with pytest.raises(RunError) as e:
        run(env.mgr.start_run("demo", "A-05", env.task()))

    assert e.value.status == 409 and "integrations.yaml: other.push must be a mapping" in e.value.message
    assert not env.sdk.clients
    env.close()


def test_the_check_beside_a_command_does_not_start(tmp_path, monkeypatch):
    write(tmp_path / "data", "other: {push: oops}\n")
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))
    monkeypatch.setattr(sandbox, "_protected", {(tmp_path / "data").resolve()})

    r = sandbox.run_beside(["true"], ["true"], lambda job: pytest.fail("started"), kind="test",
                           cwd=tmp_path / "work", timeout=5)

    assert r.limit == "unavailable" and "other.push must be a mapping" in r.reason
