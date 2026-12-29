"""An autonomous demo project in the Design phase, with the switch of the autonomous flow set by the test."""

from pathlib import Path

from moshpit.events import EventBus
from moshpit.gates import approvals
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.test_approvals import LEAD, set_rules

SWITCH = "moshpit.flow.autopilot.AUTOPILOT"


def design_project(conn, repo: Path, autonomy: str = "autonomous") -> EventBus:
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    set_rules(conn, "demo", ("phase", "human", None, None), autonomy=autonomy)
    conn.execute("UPDATE phase SET status = 'done' WHERE project_id = 'demo' AND id = 'discovery'")
    conn.execute("UPDATE phase SET status = 'active' WHERE project_id = 'demo' AND id = 'design'")
    conn.execute("UPDATE project SET current_phase = 'design' WHERE id = 'demo'")
    conn.commit()
    return EventBus()


def design_gate(conn, bus, version: int, **payload) -> dict:
    return approvals.raise_gate(conn, bus, "demo", "phase", f"Approve design v{version}",
                                payload={"phase_id": "design", "version": version, **payload}).approval


def decide(conn, bus, gate: dict, outcome: str, note: str = "tighten the spacing", by: str = "lead") -> dict:
    return approvals.decide(conn, bus, "demo", gate["id"], outcome, decider_kind=by,
                            decider_id=LEAD if by == "lead" else "alex", note=note)


def screen(repo: Path, version: int, name: str = "home") -> None:
    folder = repo / ".moshpit" / "design" / f"v{version}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.html").write_text("<h1>x</h1>")
    (folder / "screens.yaml").write_text(
        f"screens:\n- {{id: {name}, title: Home, file: {name}.html, png: {name}.png, phone_png: {name}.phone.png}}\n")
