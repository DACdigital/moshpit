"""A plan that changes only part of a roadmap keeps what the timeline reads of the rest."""

import json
from pathlib import Path

import yaml

from moshpit.flow.plan_scope import Scope
from tests.test_flow import build_flow, plan_db  # noqa: F401  (fixtures)
from tests.test_plan_scope import BASE, item, items, only, write

SCOPE = Scope(items=frozenset({"R-2"}), new_in=frozenset({"M2"}))


def test_a_scoped_plan_keeps_the_names_and_covers_of_the_items_it_does_not_send(plan_db):  # noqa: F811
    doc = json.loads(json.dumps(BASE))
    doc["milestones"][0]["items"][0]["criteria_names"] = {"1": "Show"}
    write(plan_db, doc)
    write(plan_db, only(("M2", item("R-2", spec="1. More."))), SCOPE)
    assert items(plan_db)["R-1"][1]["criteria_names"] == {"1": "Show"}
    conn, project = plan_db
    covers = conn.execute("SELECT covers FROM task WHERE item_id = 'R-1'").fetchone()[0]
    assert json.loads(covers) == [1]
    saved = yaml.safe_load((Path(project["repo_path"]) / ".moshpit/roadmap.yaml").read_text())
    kept = saved["milestones"][0]["items"][0]
    assert kept["criteria_names"] == {1: "Show"} or kept["criteria_names"] == {"1": "Show"}
    assert kept["tasks"][0]["covers"] == [1]


def test_a_loop_among_kept_items_does_not_stop_a_scoped_plan(plan_db):  # noqa: F811
    write(plan_db, BASE)
    conn, _ = plan_db
    for a, b in (("R-1", "R-3"), ("R-3", "R-1")):  # a loop from before loops were refused
        conn.execute("UPDATE roadmap_item SET after_items = ? WHERE id = ?", (json.dumps([b]), a))
    conn.commit()
    out = write(plan_db, only(("M2", item("R-2", spec="1. More."))), SCOPE)
    assert out["specs_changed"] == ["R-2"]
