"""The source, decision, agent and upload writers: two writers at once, a link in place of a folder, and what
each commit holds. The agent and upload writers are routes of moshpit.api and moshpit.flow.routes."""

import threading

import pytest
import yaml

from moshpit import db
from moshpit.flow import po, sources
from moshpit.flow.gitio import REPO_LOCK
from moshpit.gates.errors import GateError
from tests.conftest import run_git
from tests.flow_env import make_api


def during_next_write(monkeypatch, other, module=yaml, name="safe_dump") -> tuple[threading.Thread, list]:
    """Run `other` in a second thread in the middle of the next writer's turn: right after its call of
    `module.name` (by default the YAML dump, made after the read and before the write).
    Returns the thread and the list that gets what `other` returned or raised."""
    real = getattr(module, name)
    out: list = []

    def run():
        try:
            out.append(other())
        except Exception as e:
            out.append(e)

    thread = threading.Thread(target=run)

    def paused(*args, **kw):
        monkeypatch.setattr(module, name, real)
        result = real(*args, **kw)
        thread.start()
        thread.join(timeout=1)  # a writer that takes its turn cannot finish: this is the time to reach the lock
        return result

    monkeypatch.setattr(module, name, paused)
    return thread, out


def finished(thread: threading.Thread, out: list):
    thread.join(timeout=30)
    assert not thread.is_alive()
    return out[0]


def linked_source(repo) -> tuple[dict, str]:
    p = {"repo_path": str(repo)}
    return p, sources.add(p, "discord", "https://discord.com/channels/1/2", added_by="t")["id"]


def test_two_new_sources_at_once_are_both_kept(repo, monkeypatch):
    p = {"repo_path": str(repo)}
    thread, out = during_next_write(monkeypatch, lambda: sources.add(p, "text", "", added_by="t", content="second"))
    first = sources.add(p, "text", "", added_by="t", content="first")
    second = finished(thread, out)
    assert first["id"] != second["id"]
    assert sorted(sources.read(repo, s["id"])[1] for s in (first, second)) == ["first", "second"]


def test_a_snapshot_saved_while_the_source_is_marked_failed_is_kept(repo, monkeypatch):
    p, sid = linked_source(repo)
    thread, out = during_next_write(monkeypatch, lambda: sources.save_snapshot(p, sid, "T", "the text", fetched_by="b"))
    sources.mark_failed(p, sid, "timed out", fetched_by="a")
    finished(thread, out)
    meta, body = sources.read(repo, sid)
    assert (meta["status"], body) == ("fetched", "the text")


def test_a_snapshot_saved_during_a_retry_is_kept(repo, monkeypatch):
    p, sid = linked_source(repo)
    sources.mark_failed(p, sid, "timed out", fetched_by="a")
    thread, out = during_next_write(monkeypatch, lambda: sources.save_snapshot(p, sid, "T", "the text", fetched_by="b"))
    sources.retry(p, sid)
    finished(thread, out)
    meta, body = sources.read(repo, sid)
    assert (meta["status"], body) == ("fetched", "the text")


def test_a_failure_reported_during_a_snapshot_is_refused(repo, monkeypatch):
    p, sid = linked_source(repo)
    thread, out = during_next_write(monkeypatch, lambda: sources.mark_failed(p, sid, "late", fetched_by="b"))
    sources.save_snapshot(p, sid, "T", "the text", fetched_by="a")
    refused = finished(thread, out)
    assert isinstance(refused, GateError) and refused.code == "SOURCE_ALREADY_FETCHED"
    assert sources.read(repo, sid)[0]["status"] == "fetched"


def test_an_empty_snapshot_is_refused_and_the_source_stays_pending(repo):
    p, sid = linked_source(repo)
    with pytest.raises(GateError) as e:
        sources.save_snapshot(p, sid, "T", "  \n", fetched_by="a")
    assert e.value.code == "SOURCE_EMPTY" and sources.read(repo, sid)[0]["status"] == "pending"


def test_only_a_failed_source_can_be_retried(repo):
    p, sid = linked_source(repo)
    sources.save_snapshot(p, sid, "T", "the text", fetched_by="a")
    with pytest.raises(GateError) as e:
        sources.retry(p, sid)
    assert e.value.code == "SOURCE_NOT_FAILED" and sources.read(repo, sid)[0]["status"] == "fetched"


def move_out_and_link(folder, outside):
    folder.rename(outside)
    folder.symlink_to(outside, target_is_directory=True)


def test_a_source_is_not_written_through_a_linked_folder(repo, tmp_path):
    p = {"repo_path": str(repo)}
    sources.add(p, "text", "", added_by="t", content="first")
    outside = tmp_path / "outside"
    move_out_and_link(repo / ".moshpit" / "discovery" / "sources", outside)
    with pytest.raises(GateError) as e:
        sources.add(p, "text", "", added_by="t", content="second")
    assert e.value.code == "SOURCE_NOT_SAVED" and str(repo) not in e.value.message
    assert [f.name for f in outside.iterdir()] == ["S-001.md"]


def test_a_decision_is_not_written_through_a_linked_folder(repo, tmp_path):
    db.init_db(tmp_path / "po.db")
    conn = db.connect(tmp_path / "po.db")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, current_phase, created_at) VALUES ('p','u','P',?,'x',?)",
                 (str(repo), db.now()))
    outside = tmp_path / "outside"
    (repo / ".moshpit").mkdir(exist_ok=True)
    move_out_and_link(repo / ".moshpit", outside)
    with pytest.raises(GateError) as e:
        po.add(conn, {"id": "p", "repo_path": str(repo)}, "Q?", "Yes.", by="human")
    assert e.value.code == "DECISIONS_NOT_SAVED" and str(repo) not in e.value.message
    assert not (outside / "decisions.md").exists()


# the API ----------------------------------------------------------------------------------------------

@pytest.fixture
def api(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        detail = f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield client, detail["roles"][0]["id"]


def create_agent(client, role, name):
    return client.post("/v1/projects/demo/agents", json={"role": role, "stage_name": name})


def upload(client, data=b"Slots are 90 minutes."):
    return client.post("/v1/projects/demo/discovery/material?filename=notes.txt", content=data)


def test_two_agents_created_at_once_are_both_kept(api, repo, monkeypatch):
    client, role = api
    thread, out = during_next_write(monkeypatch, lambda: create_agent(client, role, "Second"))
    first = create_agent(client, role, "First")
    second = finished(thread, out)
    assert first.status_code == 201 and second.status_code == 201, (first.text, second.text)
    for r, name in ((first, "First"), (second, "Second")):
        assert f"stage_name: {name}" in (repo / ".moshpit" / "agents" / f"{r.json()['id']}.md").read_text()


def test_an_agent_is_not_written_through_a_linked_folder(api, repo, tmp_path):
    client, role = api
    outside = tmp_path / "outside"
    move_out_and_link(repo / ".moshpit" / "agents", outside)
    before = sorted(f.name for f in outside.iterdir())
    r = create_agent(client, role, "Linked")
    assert r.status_code == 422 and r.json()["error"]["code"] == "AGENT_NOT_SAVED", r.text
    assert sorted(f.name for f in outside.iterdir()) == before


def test_an_agent_refused_by_the_definitions_leaves_no_file(api, repo):
    client, role = api
    (repo / ".moshpit" / "agents" / "A-90.md").write_text("no header\n")
    before = sorted(f.name for f in (repo / ".moshpit" / "agents").iterdir())
    r = create_agent(client, role, "Refused")
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_DEFINITION", r.text
    assert sorted(f.name for f in (repo / ".moshpit" / "agents").iterdir()) == before


def test_two_decisions_overridden_at_once_are_both_kept(api, repo, monkeypatch):
    client, _ = api
    (repo / ".moshpit" / "decisions.md").write_text(
        "# Decisions\n\n### D-1: First?\n- Answer: no\n- Kind: question\n\n### D-2: Second?\n- Answer: no\n- Kind: question\n")

    def override(did, answer):
        return client.post(f"/v1/projects/demo/decisions/{did}/override", json={"answer": answer})

    thread, out = during_next_write(monkeypatch, lambda: override("D-2", "second answer"), db, "next_id")
    first = override("D-1", "first answer")
    second = finished(thread, out)
    assert first.status_code == 201 and second.status_code == 201, (first.text, second.text)
    answers = [d["answer"] for d in po.list_decisions(repo)]
    assert "first answer" in answers and "second answer" in answers


@pytest.mark.parametrize("name", ["server.log", "cache.pyc"])
def test_an_upload_the_project_ignores_is_still_committed(api, repo, name):
    client, _ = api
    (repo / ".gitignore").write_text("*.log\n*.pyc\n")
    r = client.post(f"/v1/projects/demo/discovery/material?filename={name}", content=b"a line")
    assert r.status_code == 201, r.text
    committed = run_git(repo, "log", "--format=", "--name-only", "--", ".moshpit/discovery/material").split()
    assert committed == [f".moshpit/discovery/material/{name}"]


def test_an_upload_commits_its_own_file_only(api, repo):
    client, _ = api
    material = repo / ".moshpit" / "discovery" / "material"
    material.mkdir(parents=True, exist_ok=True)
    (material / "other.bin").write_bytes(b"half of anoth")  # another upload, still being written
    assert upload(client).status_code == 201
    committed = run_git(repo, "log", "--format=", "--name-only", "--", ".moshpit/discovery/material").split()
    assert committed == [".moshpit/discovery/material/notes.txt"]


def test_an_upload_writes_nothing_while_another_writer_has_the_repo(api, repo):
    client, _ = api
    target = repo / ".moshpit" / "discovery" / "material" / "notes.txt"
    out: list = []
    thread = threading.Thread(target=lambda: out.append(upload(client)))
    with REPO_LOCK:
        thread.start()
        thread.join(timeout=1)
        assert not target.exists()
    assert finished(thread, out).status_code == 201 and target.exists()


def test_an_upload_that_cannot_be_committed_leaves_no_file(api, repo):
    client, _ = api
    (repo / ".git" / "index.lock").write_text("")
    r = upload(client)
    assert r.status_code == 409 and r.json()["error"]["code"] == "GIT_FAILED", r.text
    assert not (repo / ".moshpit" / "discovery" / "material" / "notes.txt").exists()
    events = client.get("/v1/projects/demo/audit").json()["items"]
    assert "attached material" not in [e["action"] for e in events] and sources.list_sources(repo) == []
