"""The Discovery writers under two writers at once, and with a link planted after their check."""

import json
import threading

import pytest

from moshpit.flow import discovery
from moshpit.flow.gitio import REPO_LOCK
from moshpit.gates.errors import GateError
from tests.test_discovery_save_failure import AGENT, WRITERS, Bus, call, flow  # noqa: F401  (flow is a fixture)

PLAIN_WRITERS = ["section", "estimate", "challenge", "verdict"]


def run_both(f, *writes) -> None:
    """Start the writers while this thread holds the repo lock, so each gets as far as it can without it."""
    errors: list[Exception] = []

    def run(write):
        try:
            call(f, Bus(), write)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=run, args=(w,)) for w in writes]
    with REPO_LOCK:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=1)  # they cannot finish: this is the time to reach the lock
    for t in threads:
        t.join(timeout=30)
    assert not errors and not any(t.is_alive() for t in threads)


def test_two_section_writers_keep_both_edits(flow):
    f = flow
    run_both(f, *(lambda c, b, p, k=k: discovery.update_section(c, b, p, k, f"Text of {k}", **AGENT)
                  for k in ("goal", "users")))
    brief = (f.repo / ".moshpit" / "discovery" / "brief.md").read_text()
    assert "Text of goal" in brief and "Text of users" in brief


def test_two_challenge_writers_keep_both_entries(flow):
    f = flow
    run_both(f, *(lambda c, b, p, r=r: discovery.write_challenge(c, b, p, r, f"Note of {r}", "ok", actor_id="a1")
                  for r in ("analyst", "architect")))
    text = (f.repo / ".moshpit" / "discovery" / "challenge.md").read_text()
    assert "Note of analyst" in text and "Note of architect" in text


def test_a_text_write_keeps_a_complete_flag_set_meanwhile(flow, monkeypatch):
    f = flow
    call(f, Bus(), lambda c, b, p: discovery.update_section(c, b, p, "goal", "First", **AGENT))
    new_uid = discovery.db.new_uid

    def mark_complete_meanwhile():  # runs between the text writer's look at the row and its own write of it
        monkeypatch.setattr(discovery.db, "new_uid", new_uid)
        call(f, Bus(), lambda c, b, p: discovery.update_section(c, b, p, "goal", complete=True, **AGENT))
        return new_uid()

    monkeypatch.setattr(discovery.db, "new_uid", mark_complete_meanwhile)
    call(f, Bus(), lambda c, b, p: discovery.update_section(c, b, p, "goal", "Second", **AGENT))
    assert f.sql("SELECT complete FROM brief_section WHERE section = 'goal'")[0]["complete"] == 1


def plant_after_check(monkeypatch, plant) -> list:
    """Run `plant` right after the writer has checked that its file is not a link. The list is filled when it ran."""
    snapshot = discovery.snapshot
    ran: list = []

    def checked(repo, path):
        old = snapshot(repo, path)
        monkeypatch.setattr(discovery, "snapshot", snapshot)
        plant()
        ran.append(True)
        return old

    monkeypatch.setattr(discovery, "snapshot", checked)
    return ran


@pytest.mark.parametrize("writer", PLAIN_WRITERS)
def test_a_link_planted_at_the_file_is_not_written_through(flow, tmp_path, monkeypatch, writer):
    f = flow
    name, write = WRITERS[writer]
    target = tmp_path / "outside.txt"
    target.write_text("outside\n")
    path = f.repo / ".moshpit" / "discovery" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    planted = plant_after_check(monkeypatch, lambda: path.symlink_to(target))
    call(f, Bus(), write("one"))
    assert planted
    assert target.read_text() == "outside\n"
    assert not path.is_symlink() and path.is_file()


@pytest.mark.parametrize("writer", PLAIN_WRITERS)
def test_a_link_planted_at_the_folder_is_not_written_through(flow, tmp_path, monkeypatch, writer):
    f = flow
    _, write = WRITERS[writer]
    outside = tmp_path / "outside"
    outside.mkdir()
    folder = f.repo / ".moshpit" / "discovery"

    def plant():
        if folder.exists():
            folder.rename(tmp_path / "moved")
        folder.symlink_to(outside)

    plant_after_check(monkeypatch, plant)
    with pytest.raises(GateError) as e:
        call(f, Bus(), write("one"))
    assert e.value.code == "NOT_SAVED" and str(tmp_path) not in e.value.message
    assert list(outside.iterdir()) == []


def save(f, data: bytes) -> dict:
    return call(f, Bus(), lambda c, b, p: discovery.save_material(p, "note.txt", data))


def test_an_attachment_is_not_written_through_a_linked_material_folder(flow, tmp_path):
    f = flow
    outside = tmp_path / "outside"
    outside.mkdir()
    folder = f.repo / ".moshpit" / "discovery" / "material"
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.symlink_to(outside)
    with pytest.raises(GateError) as e:
        save(f, b"one")
    assert e.value.code == "DISCOVERY_FILE_UNREADABLE" and str(tmp_path) not in e.value.message
    assert list(outside.iterdir()) == []


def test_an_attachment_takes_the_next_name_when_a_link_holds_the_first(flow, tmp_path):
    f = flow
    folder = f.repo / ".moshpit" / "discovery" / "material"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "note.txt").symlink_to(tmp_path / "nowhere")
    assert save(f, b"one")["name"] == "note-2.txt"
    assert (folder / "note-2.txt").read_bytes() == b"one" and not (tmp_path / "nowhere").exists()


def test_two_verdict_writers_leave_the_file_and_the_row_agreeing(flow, monkeypatch):
    f = flow

    def write(summary):
        return lambda c, b, p: discovery.write_verdict(c, b, p, True, summary, [], actor_id="a1")

    second = threading.Thread(target=lambda: call(f, Bus(), write("Second")))
    set_state = discovery.set_state

    def second_writer_first(*args, **kwargs):  # runs between the first writer's file and its database row
        monkeypatch.setattr(discovery, "set_state", set_state)
        second.start()
        second.join(timeout=1)  # without one step for both, it is done long before this
        set_state(*args, **kwargs)

    monkeypatch.setattr(discovery, "set_state", second_writer_first)
    call(f, Bus(), write("First"))
    second.join(timeout=30)
    assert not second.is_alive()
    row = json.loads(f.sql("SELECT verdict FROM discovery")[0]["verdict"])
    assert f"yes: {row['summary']}\n" in (f.repo / ".moshpit" / "discovery" / "verdict.md").read_text()


def test_a_second_ensure_row_writes_nothing(flow):
    """The guard in ensure_row: once the row is there a second call must not run an INSERT. An ignored INSERT still
    holds the database lock until commit or close, so the guard returns before it reaches the INSERT."""
    f = flow

    def run(conn, _bus, project):
        discovery.ensure_row(conn, project)  # the row is there from here on
        seen = []
        conn.set_trace_callback(seen.append)
        try:
            discovery.ensure_row(conn, project)
        finally:
            conn.set_trace_callback(None)
        assert seen, "the second call ran no statement at all"
        assert not [s for s in seen if s.lstrip().upper().startswith("INSERT")], seen

    call(f, Bus(), run)
