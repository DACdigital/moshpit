"""The home card that offers Start planning: what it says after the planner failed, and what it says about the
reason. The reason is stored text: it is cleaned like every other agent text, and the codes a failed start leaves
are said in words."""

import json

import pytest

from moshpit import db
from moshpit.flow import next_action
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.command_store import clear, set_command

TS = "2026-01-01T00:00:00+00:00"
PLAIN = "The planner turns the brief and the design into a roadmap."


@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    set_command(conn, "test", "true")  # without one the card asks for it
    conn.commit()
    return "demo"


def planner_run(conn, pid, status="failed", exit_reason=None, message=None, rid="R-1"):
    """One planner run: with an exit reason and, when given, a last error event. The card reads the newest by rowid."""
    agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'planner'", (pid,)).fetchone()[0]
    conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, ended_at, created_at)"
                 " VALUES (?,?,?,?,?,?,?,?,?)", (pid, rid, db.new_uid(), agent, "plan", status, TS, TS, TS))
    if exit_reason is not None:
        conn.execute("UPDATE run SET exit_reason = ? WHERE id = ?", (exit_reason, rid))
    if message is not None:
        conn.execute("INSERT INTO run_event (project_id, run_id, seq, uid, ts, kind, payload, created_at)"
                     " VALUES (?,?,?,?,?,?,?,?)",
                     (pid, rid, 1, db.new_uid(), TS, "error", json.dumps({"message": message}), TS))
    conn.commit()


@pytest.mark.parametrize("status,exit_reason", [("finished", None), ("interrupted", "interrupted by restart")],
                         ids=["finished", "interrupted"])
def test_a_later_planner_run_shows_the_normal_card_text(conn, pid, status, exit_reason):
    planner_run(conn, pid)  # the planner failed once
    planner_run(conn, pid, status=status, exit_reason=exit_reason, rid="R-2")  # a later run ended without failing
    act = next_action.compute(conn, pid)["action"]
    assert (act["kind"], act["title"], act["detail"], act["do"]) == ("plan", "Start planning", PLAIN, "plan")


@pytest.mark.parametrize("message,exit_reason,detail", [
    pytest.param("boom \x1b[31m\u202e token=abc123secret Bearer abcdefgh12345678", None,
                 "Planning failed: boom [31m token=<secret>. Start planning to try again.", id="controls-and-secrets"),
    pytest.param(None, "fell \u202eover now\u0007",
                 "Planning failed: fell over now. Start planning to try again.", id="controls-in-exit-reason"),
    pytest.param("one\n\ttwo \u200b three", None,
                 "Planning failed: one two three. Start planning to try again.", id="one-line"),
    pytest.param("a" * 400, None, "Planning failed: " + "a" * 200 + ". Start planning to try again.", id="capped"),
    pytest.param("first line\nsecond line", None,
                 "Planning failed: first line second line. Start planning to try again.", id="line-break-joins"),
    pytest.param("token\u200b=abc123secret", None,
                 "Planning failed: token=<secret>. Start planning to try again.", id="zero-width-in-token"),
    pytest.param("Bear\u200ber abcdefgh12345678", None,
                 "Planning failed: Bearer <secret>. Start planning to try again.", id="zero-width-in-bearer"),
    pytest.param("pass\x00word=hunter22", None,
                 "Planning failed: password=<secret>. Start planning to try again.", id="nul-in-word"),
    pytest.param("read /var/lib/demo/id_rsa with ghp_" + "a" * 36, None,
                 "Planning failed: read <path>. Start planning to try again.", id="path-and-key"),
    pytest.param(None, "start", "Planning failed: the planner did not start. Start planning to try again.",
                 id="code-start"),
    pytest.param(None, "auth", "Planning failed: the seat login failed. Start planning to try again.", id="code-auth"),
    pytest.param(None, "no seat", "Planning failed: no seat. Start planning to try again.", id="free-text"),
    pytest.param("the planner fell over.", None,
                 "Planning failed: the planner fell over. Start planning to try again.", id="trailing-dot"),
    pytest.param(" \u200b ", None, "Planning failed. Start planning to try again.", id="empty-after-cleaning"),
    pytest.param(None, None, "Planning failed. Start planning to try again.", id="no-reason"),
])
def test_the_card_says_the_reason_cleaned_and_in_words(conn, pid, message, exit_reason, detail):
    planner_run(conn, pid, exit_reason=exit_reason, message=message)
    act = next_action.compute(conn, pid)["action"]
    assert act["kind"] == "plan"
    assert act["detail"] == detail


def test_the_setup_card_that_offers_the_planner_says_the_last_run_failed(conn, pid):
    clear(conn, "test")  # the setup card asks for a command, and can still offer the planner
    planner_run(conn, pid, message="the planner fell over")
    act = next_action.compute(conn, pid)["action"]
    assert act["kind"] == "setup"
    assert act["also"] == {"do": "plan", "primary": "Start planning"}
    assert "Planning failed: the planner fell over." in act["detail"]


def test_the_setup_card_says_nothing_about_a_planner_that_never_ran(conn, pid):
    clear(conn, "test")
    act = next_action.compute(conn, pid)["action"]
    assert act["kind"] == "setup"
    assert act["also"] == {"do": "plan", "primary": "Start planning"}
    assert "Planning failed" not in act["detail"] and "None" not in act["detail"]
