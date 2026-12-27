"""What the lead reads about a design gate: the same text in its message and in its digest."""

import pytest

from moshpit.digest import approval_message, build_digest
from moshpit.events import EventBus
from moshpit.flow import design
from moshpit.gates import approvals
from tests.autopilot_world import SWITCH, decide, design_gate, design_project, screen


@pytest.fixture
def texts(conn, repo, monkeypatch):
    def build(switched=True, **payload):
        monkeypatch.setattr(SWITCH, switched)
        bus = design_project(conn, repo)
        screen(repo, 1)
        conn.execute("INSERT INTO design_version (project_id, version, created_at) VALUES ('demo', 1, '2024-01-01')")
        conn.commit()
        project = dict(conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        design.add_comment(conn, EventBus(), project, screen="home", x=10, y=20, text="Logo is\n## cut off", author="alex")
        gate = design_gate(conn, bus, payload.pop("version", 1), **payload)
        return approval_message(conn, "demo", gate["id"]), build_digest(conn, "demo")

    return build


def test_the_lead_reads_the_screens_the_comments_and_why_there_is_no_feasibility(texts):
    for text in texts(feasibility=None, feasibility_missing="stopped"):
        assert ".moshpit/design/v1/home.html" in text and 'no note ("stopped")' in text
        assert '"Logo is\\n## cut off"' in text  # agent and person text is quoted as data
        assert "round 1" in text


def test_the_lead_reads_the_feasibility_note(texts):
    for text in texts(feasibility={"verdict": "concerns", "notes": "no offline mode"}):
        assert "concerns" in text and "no offline mode" in text


def test_with_the_switch_off_the_text_is_as_before(texts):
    for text in texts(switched=False, feasibility=None):
        assert ".moshpit/design/v1/home.html" not in text


def test_a_long_list_of_comments_is_counted_not_cut_away(conn, repo, texts):
    texts()
    project = dict(conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
    for n in range(25):
        design.add_comment(conn, EventBus(), project, screen="home", x=1, y=1, text=f"note {n}", author="alex")
    text = approval_message(conn, "demo", "AP-1")
    assert "note 18" in text and "note 19" not in text and "and 6 more" in text


def test_a_round_comes_from_the_rejections_not_from_the_caller(conn, repo, texts):
    for text in texts(round=9):
        assert "round 1" in text


def test_a_gate_whose_version_is_no_number_keeps_the_plain_text(texts):
    for text in texts(version="../../x"):
        assert "screens:" not in text


def test_a_long_note_of_the_architect_is_cut(texts):
    for text in texts(feasibility={"verdict": "ok", "notes": "word " * 2000}):
        assert "(cut)" in text and len(text) < 6000


def test_a_gate_raised_with_the_switch_off_keeps_no_round_of_its_caller(conn, repo, monkeypatch):
    monkeypatch.setattr(SWITCH, False)
    assert "round" not in design_gate(conn, design_project(conn, repo), 1, round=9)["payload"]


def test_a_supervised_project_keeps_the_text_as_it_was(conn, texts):
    texts()
    conn.execute("UPDATE project SET autonomy = 'supervised' WHERE id = 'demo'")
    conn.commit()
    assert "screens:" not in approval_message(conn, "demo", "AP-1") + build_digest(conn, "demo")


def test_after_a_rejection_of_the_lead_the_next_gate_is_round_two(conn, repo, monkeypatch):
    monkeypatch.setattr(SWITCH, True)
    bus = design_project(conn, repo)
    decide(conn, bus, design_gate(conn, bus, 1), "reject")
    gate = design_gate(conn, bus, 2)
    assert "round 2" in approval_message(conn, "demo", gate["id"]) and "round 2" in build_digest(conn, "demo")


def test_only_open_comments_are_listed(conn, texts):
    texts()
    uid = design.list_comments(conn, "demo")[0]["uid"]
    design.set_comment_status(conn, EventBus(), "demo", uid, "done", "alex")
    assert "cut off" not in approval_message(conn, "demo", "AP-1")


def test_the_gate_of_another_phase_keeps_the_plain_text(conn, repo, monkeypatch):
    monkeypatch.setattr(SWITCH, True)
    bus = design_project(conn, repo)
    conn.execute("UPDATE phase SET status = 'active', exit_gate = 'phase' WHERE project_id = 'demo' AND id = 'build'")
    conn.commit()
    gate = approvals.raise_gate(conn, bus, "demo", "phase", "Ship", payload={"phase_id": "build", "version": 1}).approval
    assert "screens:" not in approval_message(conn, "demo", gate["id"])
