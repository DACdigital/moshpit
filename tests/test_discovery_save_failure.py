"""A Discovery writer whose commit fails leaves no trace: the old file back (a new one removed), nothing staged,
no audit row, no event, and an error without the repository path. Then the same checks for a draft that is saved."""

import json
import threading

import pytest

from moshpit.flow import discovery
from moshpit.flow.gitio import REPO_LOCK
from moshpit.gates.errors import GateError
from tests.flow_env import ESTIMATE, make_api
from tests.test_roadmap_draft_format import good


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f


class Bus:
    def __init__(self):
        self.events = []

    def publish(self, event):
        self.events.append(event)


def call(f, bus, fn):
    """Run `fn(conn, bus, project)` on the app's database."""
    service = f.c.app.state.flow
    with service.conn() as c:
        return fn(c, bus, service.project(c, f.sql("SELECT id FROM project")[0]["id"]))


def draft(name: str) -> dict:
    d = good()
    d["phases"][0]["name"] = name
    return d


AGENT = {"actor_type": "agent", "actor_id": "a1"}

# writer name -> (file it writes, a call that writes content marked with `v`)
WRITERS = {
    "section": ("architecture.md", lambda v: lambda c, bus, p: discovery.update_section(
        c, bus, p, "roadmap", f"Phase {v}", True, **AGENT)),
    "estimate": ("estimate.yaml", lambda v: lambda c, bus, p: discovery.write_estimate(
        c, bus, p, {"epics": [{**ESTIMATE["epics"][0], "title": f"Epic {v}"}]}, **AGENT)),
    "roadmap draft": ("roadmap-draft.yaml", lambda v: lambda c, bus, p: discovery.write_roadmap_draft(
        c, bus, p, draft(f"Phase {v}"), **AGENT)),
    "challenge": ("challenge.md", lambda v: lambda c, bus, p: discovery.write_challenge(
        c, bus, p, "architect", f"Note {v}", "ok", actor_id="a1")),
    "verdict": ("verdict.md", lambda v: lambda c, bus, p: discovery.write_verdict(
        c, bus, p, True, f"Summary {v}", [], actor_id="a1")),
}


def state(f) -> tuple:
    return tuple(f.sql(f"SELECT * FROM {t}") for t in ("audit_event", "brief_section", "discovery"))


@pytest.mark.parametrize("had_file", [False, True], ids=["new file", "earlier file"])
@pytest.mark.parametrize("writer", WRITERS)
def test_a_failed_commit_leaves_no_trace(flow, writer, had_file):
    f = flow
    name, write = WRITERS[writer]
    path = f.repo / ".moshpit" / "discovery" / name
    if had_file:
        call(f, Bus(), write("one"))
    old = path.read_bytes() if path.exists() else None
    assert (old is not None) == had_file
    before, status = state(f), f.git("status", "--porcelain")
    bus = Bus()
    lock = f.repo / ".git" / "index.lock"
    lock.touch()
    try:
        with pytest.raises(GateError) as e:
            call(f, bus, write("two"))
    finally:
        lock.unlink()
    assert name in e.value.message and str(f.repo) not in e.value.message and "index.lock" not in e.value.message
    assert (path.read_bytes() if path.exists() else None) == old
    assert f.git("status", "--porcelain") == status
    assert state(f) == before and bus.events == []


def draft_audit(f) -> list[dict]:
    return f.sql("SELECT actor_type, actor_id, action, object_id, detail FROM audit_event"
                 " WHERE object_type = 'roadmap_draft'")


def test_a_saved_draft_is_audited_and_announced(flow):
    f = flow
    bus = Bus()
    assert call(f, bus, WRITERS["roadmap draft"][1]("one")) == []
    [row] = draft_audit(f)
    head = str(f.git("rev-parse", "HEAD")).strip()
    assert (row["actor_type"], row["actor_id"], row["action"], row["object_id"]) == (
        "agent", "a1", "wrote roadmap draft", "roadmap_draft")
    detail = json.loads(row["detail"])
    assert detail == {"phases": 2, "items": 2, "commit": head}
    [event] = bus.events
    assert (event["kind"], event["doc"]) == ("discovery", "roadmap_draft")


def test_a_refused_draft_is_neither_audited_nor_announced(flow):
    bus = Bus()
    assert call(flow, bus, lambda c, b, p: discovery.write_roadmap_draft(c, b, p, {"phases": []}, **AGENT))
    assert draft_audit(flow) == [] and bus.events == []


def test_the_draft_is_not_written_while_another_writer_holds_the_repo(flow):
    f = flow
    path = f.repo / ".moshpit" / "discovery" / "roadmap-draft.yaml"
    got: list = []
    writer = threading.Thread(target=lambda: got.append(call(f, Bus(), WRITERS["roadmap draft"][1]("one"))))
    with REPO_LOCK:
        writer.start()
        writer.join(timeout=1)  # without the lock the file is on disk long before this
        assert writer.is_alive() and not path.exists()
    writer.join(timeout=30)
    assert got == [[]] and path.exists()


@pytest.mark.parametrize("writer", WRITERS)
def test_a_link_in_place_of_the_file_is_refused_and_not_written_through(flow, tmp_path, writer):
    f = flow
    name, write = WRITERS[writer]
    target = tmp_path / "outside.txt"
    target.write_text("outside\n")
    path = f.repo / ".moshpit" / "discovery" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    with pytest.raises((GateError, ValueError)):
        call(f, Bus(), write("one"))
    assert target.read_text() == "outside\n" and path.is_symlink()
