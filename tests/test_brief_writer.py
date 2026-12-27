"""The writer of an accepted change: several sections of the signed documents, one commit, refused when stale."""

import sqlite3
import threading
from pathlib import Path

import pytest

from moshpit.flow import discovery
from moshpit.flow.gitio import REPO_LOCK
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.conftest import run_git
from tests.test_brief_amend_source import copy_row, stored_as
from tests.test_flow import flow  # noqa: F401
from tests.test_lead_proposals import PLAIN
from tests.test_signed_brief import sign

CHANGES = {"scope": "Card payments too.", "decisions": "One payment provider."}
FILES = {".moshpit/discovery/brief.md", ".moshpit/discovery/architecture.md"}


@pytest.fixture
def signed(flow):
    sign(flow)
    return flow


def proposal(f, status="approved", decider="human") -> str:
    service = f.c.app.state.flow
    with service.conn() as c:
        aid = approvals.raise_gate(c, service.bus, "demo", "proposal", "Change: cards", role="advisor",
                                   payload=PLAIN).approval["id"]
    stored_as(f, aid, status, decider)
    return aid


def texts(f) -> dict:
    return {k: v for doc in discovery.DOCS for k, v in discovery.read_sections(f.repo, doc).items()}


def git(f, *args) -> str:
    return run_git(f.repo, *args).strip()


def history(f) -> str:
    return git(f, "rev-parse", "HEAD") + git(f, "status", "--porcelain", "--", ".moshpit/discovery")


def apply(f, source, changes=CHANGES, seen=None):
    service = f.c.app.state.flow
    with service.conn() as c:
        return discovery.apply_brief_changes(c, service.bus, service.project(c, "demo"), changes,
                                             discovery.print_of(texts(f)) if seen is None else seen, source,
                                             actor_type="human", actor_id="alex")


def refused(f, code, *args, **kwargs) -> str:
    before = texts(f), history(f)
    with pytest.raises(GateError) as e:
        apply(f, *args, **kwargs)
    assert e.value.code == code
    assert (texts(f), history(f)) == before
    return e.value.message


@pytest.mark.parametrize("decider", ["human", "lead"])
def test_sections_of_both_documents_are_one_commit_and_the_rest_stays(signed, decider):
    f = signed
    aid = proposal(f, decider=decider)
    before, head = texts(f), git(f, "rev-parse", "HEAD")

    commit = apply(f, aid)

    assert texts(f) == {**before, **CHANGES}
    assert git(f, "rev-list", f"{head}..HEAD").split() == [commit]
    assert set(git(f, "show", "--name-only", "--format=", commit).split()) == FILES
    assert aid in git(f, "log", "-1", "--format=%s")
    row = f.sql("SELECT object_id, detail FROM audit_event WHERE action = 'applied brief changes'")
    assert [(r["object_id"], commit in r["detail"]) for r in row] == [(aid, True)]
    assert {r["complete"] for r in f.sql("SELECT complete FROM brief_section")} == {1}


def test_one_section_that_changed_since_it_was_read_refuses_all(signed):
    f = signed
    aid, seen = proposal(f), discovery.print_of(texts(f))
    f.ok(f.c.put(f.p + "/discovery/sections/decisions", json={"text": "Changed by a person."}))

    message = refused(f, "TEXT_CHANGED", aid, seen=seen)

    assert "Decisions" in message and "Scope" not in message


def test_a_section_the_reader_did_not_see_is_stale(signed):
    refused(signed, "TEXT_CHANGED", proposal(signed), seen={})


def test_a_change_elsewhere_does_not_refuse(signed):
    f = signed
    aid, seen = proposal(f), discovery.print_of(texts(f))
    f.ok(f.c.put(f.p + "/discovery/sections/goal", json={"text": "Another goal."}))

    apply(f, aid, seen=seen)

    assert texts(f)["scope"] == CHANGES["scope"]
    assert texts(f)["goal"] == "Another goal."


@pytest.mark.parametrize("status", ["open", "rejected", "withdrawn", "reversed"])
def test_a_proposal_that_is_not_accepted_writes_nothing(signed, status):
    refused(signed, "PROPOSAL_NOT_APPROVED", proposal(signed, status=status))


def test_only_an_accepted_proposal_of_this_project_is_a_source(signed):
    f = signed
    gate = f.sql("SELECT id FROM approval WHERE gate = 'phase'")[0]["id"]
    aid = proposal(f)
    with f.c.app.state.flow.conn() as c:
        copy_row(c, "project", "id = 'demo'", id="other", uid="other-uid")
        copy_row(c, "approval", f"project_id = 'demo' AND id = '{aid}'", project_id="other", id="AP-77", uid="other-77")
        c.commit()

    for source in (gate, "AP-77", "AP-99"):
        refused(f, "PROPOSAL_NOT_APPROVED", source)


@pytest.mark.parametrize("changes, code", [
    ({}, "NOTHING_TO_UPDATE"),
    ({"scope": "Fine.", "nothing": "x"}, "UNKNOWN_SECTION"),
    ({"scope": "Fine.", "decisions": "  "}, "BAD_SECTION_TEXT"),
    ({"scope": "x" * (discovery.MAX_SECTION_CHARS + 1)}, "BAD_SECTION_TEXT"),
    ({"scope": None}, "BAD_SECTION_TEXT"),
    ({"assumptions": "None.\n## Goal\nAnother goal."}, "BAD_SECTION_TEXT"),
    ({"assumptions": "None.\r## Goal  \rAnother goal."}, "BAD_SECTION_TEXT"),
], ids=["empty", "unknown", "blank", "long", "no-text", "other-section", "other-section-cr"])
def test_a_bad_change_writes_nothing(signed, changes, code):
    refused(signed, code, proposal(signed), changes=changes)


def test_a_heading_of_its_own_stays_text(signed):
    text = "## Later\nGoal: ## Goal"

    apply(signed, proposal(signed), changes={"scope": text})

    assert texts(signed)["scope"] == text


def test_the_other_writers_do_not_take_another_sections_heading_either(signed):
    f = signed
    before = texts(f)

    r = f.c.put(f.p + "/discovery/sections/assumptions", json={"text": "None.\n## Goal\nAnother goal."})

    assert r.status_code == 422
    assert texts(f) == before


def test_a_commit_that_fails_leaves_both_documents_as_they_were(signed):
    f = signed
    aid = proposal(f)
    lock = f.repo / ".git" / "index.lock"
    lock.touch()
    before = texts(f)

    with pytest.raises(GateError) as e:
        apply(f, aid)

    lock.unlink()
    assert e.value.code == "NOT_SAVED"
    assert str(f.repo) not in e.value.message
    assert e.value.message.count("saving ") == 1
    assert texts(f) == before
    assert git(f, "status", "--porcelain", "--", ".moshpit/discovery") == ""


def test_no_other_writer_gets_in_between_the_check_and_the_write(signed, monkeypatch):
    f, seen = signed, []
    check = discovery.changed_since
    path = f.sql("PRAGMA database_list")[0]["file"]

    def watched(*args, **kwargs):
        other = sqlite3.connect(path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            seen.append("another writer got in")
        except sqlite3.OperationalError:
            seen.append("locked")
        finally:
            other.close()
        thread = threading.Thread(target=try_the_repo)
        thread.start()
        thread.join(timeout=10)
        return check(*args, **kwargs)

    def try_the_repo():
        if REPO_LOCK.acquire(blocking=False):
            REPO_LOCK.release()
            seen.append("the repo was free")
        else:
            seen.append("repo held")

    aid = proposal(f)
    monkeypatch.setattr(discovery, "changed_since", watched)

    apply(f, aid)

    assert seen == ["locked", "repo held"]


def test_a_link_in_place_of_a_document_is_not_read_or_written(signed, tmp_path):
    f = signed
    aid, seen = proposal(f), discovery.print_of(texts(f))
    brief, outside = f.repo / ".moshpit" / "discovery" / "brief.md", tmp_path / "outside.md"
    outside.write_text(brief.read_text())
    brief.unlink()
    brief.symlink_to(outside)
    before = outside.read_text()

    with pytest.raises(GateError) as e:
        apply(f, aid, seen=seen)

    assert e.value.code == "DISCOVERY_FILE_UNREADABLE"
    assert outside.read_text() == before and brief.is_symlink()


def test_a_caller_that_has_already_written_can_apply(signed):
    f = signed
    aid, service = proposal(f), f.c.app.state.flow
    with service.conn() as c:
        c.execute("UPDATE project SET name = name WHERE id = 'demo'")

        discovery.apply_brief_changes(c, service.bus, service.project(c, "demo"), CHANGES,
                                      discovery.print_of(texts(f)), aid, actor_type="human", actor_id="alex")

    assert texts(f)["scope"] == CHANGES["scope"]


def test_the_same_call_ends_the_work_after_a_stop_behind_the_commit(signed):
    f = signed
    aid, seen = proposal(f), discovery.print_of(texts(f))
    changes = {**CHANGES, "scope": "\n\n  Card payments too.\r\nNotes in " + str(Path.home() / "notes.txt") + "\n"}
    f.sql("CREATE TRIGGER stop BEFORE INSERT ON audit_event BEGIN SELECT RAISE(ABORT, 'stop'); END")
    with pytest.raises(sqlite3.DatabaseError):
        apply(f, aid, changes=changes, seen=seen)
    f.sql("DROP TRIGGER stop")
    written = texts(f), history(f)

    assert apply(f, aid, changes=changes, seen=seen) is None

    assert (texts(f), history(f)) == written
    assert len(f.sql("SELECT 1 FROM audit_event WHERE action = 'applied brief changes'")) == 1
