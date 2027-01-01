"""A person changes the model of one agent: one file, one commit, one audit row. Nothing else of the agent changes."""

import json
import subprocess
import threading

import pytest

from moshpit.flow.gitio import REPO_LOCK
from tests.test_appraisal_writer import build  # noqa: F401
from tests.test_appraisal_decide import UI, agent_file, refused, sql

URL = "/agents/A-05/model"
LOCAL = "demo:\n  models:\n    endpoints:\n      box: {url: 'http://127.0.0.1:9', context: 300000}\n"


def put(f, model, headers=UI, url=URL):
    return f.c.put(f"{f.p}{url}", json={"model": model}, headers=headers)


def git(f, *args):
    return subprocess.run(["git", "-C", str(f.repo), *args], capture_output=True, text=True, check=True).stdout


def head(f):
    return git(f, "rev-parse", "HEAD")


def body(text):
    return text.split("---", 2)[2]


def row(f, column, agent="A-05"):
    with f.c.app.state.flow.conn() as c:
        return c.execute(f"SELECT {column} FROM agent WHERE project_id = 'demo' AND id = ?", (agent,)).fetchone()[0]


def synced(f):
    with f.c.app.state.flow.conn() as c:
        return c.execute("SELECT synced_commit FROM project").fetchone()[0]


def detail(f, agent="A-05"):
    return f.ok(f.get(f"/agents/{agent}"))


def test_the_model_is_written_to_the_file_and_committed_and_nothing_else(build):  # noqa: F811
    f = build
    f.ok(f.post("/sync", {}))
    before, at = agent_file(f), head(f)
    assert f.ok(put(f, "opus"))["model"] == "opus"
    after = agent_file(f)
    assert "model: opus" in after and body(after) == body(before)
    assert git(f, "diff", "--name-only", at.strip(), "HEAD").split() == [".moshpit/agents/A-05.md"]
    assert git(f, "status", "--porcelain", "--", ".moshpit") == ""
    assert json.loads(row(f, "setup")) == {"model": "opus"} and detail(f)["model"] == "opus"
    [event] = [e for e in f.ok(f.get("/audit"))["items"] if e["action"] == "changed model"]
    assert event["actor_type"] == "human" and event["object_id"] == "A-05"
    assert (event["detail"]["from"], event["detail"]["to"]) == ("sonnet", "opus") and event["detail"]["commit"]
    assert synced(f) == head(f).strip()  # a run records the definition it used: it moves with this commit


def test_the_synced_commit_stays_while_another_definition_waits_for_a_sync(build):  # noqa: F811
    f = build
    f.ok(f.post("/sync", {}))
    was = synced(f)
    file = f.repo / ".moshpit" / "agents" / "A-06.md"
    file.write_text(file.read_text() + "by hand\n")
    git(f, "commit", "-qam", "by hand")
    f.ok(put(f, "opus"))
    assert synced(f) == was


def test_other_settings_of_the_file_stay(build):  # noqa: F811
    f = build
    file = f.repo / ".moshpit" / "agents" / "A-05.md"
    file.write_text(file.read_text().replace("setup: {}", "setup:\n  mode: plan"))
    git(f, "commit", "-qam", "by hand")
    f.ok(f.post("/sync", {}))
    f.ok(put(f, "haiku"))
    assert json.loads(row(f, "setup")) == {"mode": "plan", "model": "haiku"}
    f.ok(put(f, None))
    assert json.loads(row(f, "setup")) == {"mode": "plan"} and detail(f)["model"] == "sonnet"


def test_the_synced_commit_stays_when_the_same_file_waits_for_a_sync(build):  # noqa: F811
    f = build
    f.ok(f.post("/sync", {}))
    was = synced(f)
    file = f.repo / ".moshpit" / "agents" / "A-05.md"
    file.write_text(file.read_text() + "by hand\n")
    git(f, "commit", "-qam", "by hand")
    f.ok(put(f, "opus"))
    assert synced(f) == was


def test_the_role_default_takes_the_override_away(build):  # noqa: F811
    f = build
    f.ok(put(f, "opus"))
    assert f.ok(put(f, None))["model"] == "sonnet" and "model:" not in agent_file(f)


def test_a_model_that_a_handoff_wrote_to_the_row_does_not_hide_the_new_one(build):  # noqa: F811
    f = build
    sql(f, "UPDATE agent SET model = 'haiku' WHERE id = 'A-05'")
    assert f.ok(put(f, "opus"))["model"] == "opus"


def test_a_local_model_of_a_listed_endpoint_is_taken(build):  # noqa: F811
    f = build
    data = f.c.app.state.runs.data_dir
    data.mkdir(parents=True, exist_ok=True)
    (data / "integrations.yaml").write_text(LOCAL)
    got = f.ok(put(f, "local:box/qwen2.5:7b"))
    assert got["model"] == "local:box/qwen2.5:7b" and got["seat"] == "Local model on box"


@pytest.mark.parametrize("model", ["gpt-9", "local:nope/qwen", "local:box", "local:box/a b", "opus\n", "",
                                   "local:box/sk-FAKEFAKEFAKE000000", "local:box/" + "a" * 100, "local:box/q\u202e"],
                         ids=["unknown name", "no such endpoint", "no model name", "a space", "a line end", "empty",
                              "a key", "too long", "a hidden character"])
def test_a_model_that_is_not_allowed_changes_nothing(build, model):  # noqa: F811
    f = build
    data = f.c.app.state.runs.data_dir
    data.mkdir(parents=True, exist_ok=True)
    (data / "integrations.yaml").write_text(LOCAL)
    before, at = agent_file(f), head(f)
    refused(put(f, model), 422, "MODEL_REFUSED")
    assert agent_file(f) == before and head(f) == at


def test_a_broken_config_refuses_a_local_model(build):  # noqa: F811
    f = build
    data = f.c.app.state.runs.data_dir
    data.mkdir(parents=True, exist_ok=True)
    (data / "integrations.yaml").write_text("demo: [\n")
    before = agent_file(f)
    refused(put(f, "local:box/qwen"), 422, "MODEL_REFUSED")
    assert agent_file(f) == before


def test_the_model_it_already_has_is_not_committed_again(build):  # noqa: F811
    f = build
    f.ok(put(f, "opus"))
    refused(put(f, "opus"), 409, "MODEL_SAME")
    f.ok(put(f, None))
    refused(put(f, None), 409, "MODEL_SAME")


@pytest.mark.parametrize("headers", [{}, {"sec-fetch-site": "cross-site", "origin": "http://evil.example"}],
                         ids=["an agent or a script", "another web page"])
def test_only_the_moshpit_page_changes_a_model(build, headers):  # noqa: F811
    f = build
    before = agent_file(f)
    assert put(f, "opus", headers).status_code == 403 and agent_file(f) == before


def test_an_uncommitted_change_of_the_file_is_not_committed_along(build):  # noqa: F811
    f = build
    file = f.repo / ".moshpit" / "agents" / "A-05.md"
    file.write_text(file.read_text() + "planted by a run\n")
    before, at = agent_file(f), head(f)
    refused(put(f, "opus"), 409, "AGENT_UNCOMMITTED")
    assert agent_file(f) == before and head(f) == at


def test_a_folder_off_its_main_branch_is_left_alone(build):  # noqa: F811
    f = build
    git(f, "checkout", "-qb", "other")
    before = agent_file(f)
    refused(put(f, "opus"), 409, "NOT_ON_MAIN")
    assert agent_file(f) == before


@pytest.mark.parametrize("text", ["no front matter\n", "---\nid: A-05\nstage_name: G\nrole: backend-dev\nnew: 1\n---\n",
                                  "---\n[\n---\n", "---\nid: A-06\nstage_name: G\nrole: backend-dev\n---\n",
                                  "note ---\nid: A-05\nstage_name: G\nrole: backend-dev\n---\n",
                                  "---\nid: A-05\nstage_name: G\nrole: backend-dev\n"],
                         ids=["no front matter", "an unknown key", "broken YAML", "another id", "text before it", "not closed"])
def test_a_damaged_file_is_not_rewritten(build, text):  # noqa: F811
    f = build
    (f.repo / ".moshpit" / "agents" / "A-05.md").write_text(text)
    git(f, "commit", "-qam", "damaged")
    at = head(f)
    refused(put(f, "opus"), 409, "AGENT_UNREADABLE")
    assert agent_file(f) == text and head(f) == at


@pytest.mark.parametrize("value", ["a\\x2d--b", "x: \\x2d--"], ids=["another value", "not YAML"])
def test_a_value_that_would_not_read_back_is_not_written(build, value):  # noqa: F811
    f = build
    file = f.repo / ".moshpit" / "agents" / "A-05.md"
    lines = [x for x in file.read_text().split("\n") if not x.startswith("stage_name:")]
    lines.insert(1, f'stage_name: "{value}"')  # YAML reads `---`; written back it would end the front matter
    file.write_text("\n".join(lines))
    git(f, "commit", "-qam", "escaped")
    before, at = agent_file(f), head(f)
    refused(put(f, "opus"), 409, "MODEL_NOT_SAVED")
    assert agent_file(f) == before and head(f) == at


def test_the_model_in_the_file_is_taken_again_over_what_a_handoff_wrote(build):  # noqa: F811  # noqa: F811
    f = build
    f.ok(put(f, "opus"))
    at = head(f)
    sql(f, "UPDATE agent SET model = 'haiku' WHERE id = 'A-05'")
    assert f.ok(put(f, "opus"))["model"] == "opus" and head(f) == at


@pytest.mark.parametrize("content", [None, b"---\nid: A-05\n\xff\n---\n"], ids=["missing", "not UTF-8"])
def test_a_file_that_cannot_be_read_is_not_written(build, content):  # noqa: F811
    f = build
    file = f.repo / ".moshpit" / "agents" / "A-05.md"
    file.unlink() if content is None else file.write_bytes(content)
    at = head(f)
    refused(put(f, "opus"), 409, "AGENT_UNREADABLE")
    assert head(f) == at and (not file.exists() if content is None else file.read_bytes() == content)


def test_a_change_waits_for_whoever_holds_the_repo(build):  # noqa: F811
    f = build
    at, got, before = head(f), [], agent_file(f)
    change = threading.Thread(target=lambda: got.append(put(f, "opus")), daemon=True)
    with REPO_LOCK:
        change.start()
        change.join(1)  # long enough for a change that does not wait
        assert change.is_alive() and head(f) == at and agent_file(f) == before  # not even the file is written
    change.join(30)
    assert got[0].status_code == 200 and head(f) != at


def test_two_changes_at_once_make_one_commit_each_way(build):  # noqa: F811
    f = build
    at, got = head(f).strip(), []
    both = [threading.Thread(target=lambda: got.append(put(f, "opus").status_code), daemon=True) for _ in range(2)]
    for t in both:
        t.start()
    for t in both:
        t.join(30)
    assert sorted(got) == [200, 409] and len(git(f, "rev-list", f"{at}..HEAD").split()) == 1


def test_an_agent_that_is_not_there_or_retired_has_no_model_to_change(build):  # noqa: F811
    f = build
    refused(put(f, "opus", url="/agents/A-99/model"), 404, "AGENT_NOT_FOUND")
    sql(f, "UPDATE agent SET def_status = 'retired' WHERE id = 'A-05'")
    refused(put(f, "opus"), 409, "AGENT_GONE")


def test_a_commit_that_fails_puts_the_file_back(build):  # noqa: F811
    f = build
    hook = f.repo / ".git" / "index.lock"
    before = agent_file(f)
    hook.write_text("")
    refused(put(f, "opus"), 409, "MODEL_NOT_SAVED")
    assert agent_file(f) == before and detail(f)["model"] == "sonnet"


def test_a_change_the_database_missed_is_loaded_without_a_second_commit(build):  # noqa: F811
    f = build
    f.ok(put(f, "opus"))
    at = head(f)
    sql(f, "UPDATE agent SET setup = '{}' WHERE id = 'A-05'")  # as after a crash between git and the database
    assert f.ok(put(f, "opus"))["model"] == "opus" and head(f) == at
