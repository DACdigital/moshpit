"""What the planner said each task covers, and the criteria names, stay after planning: in the database, in the
roadmap API and in roadmap.yaml."""

import yaml

from moshpit import db
from tests.test_flow import build_flow, flow  # noqa: F401  (fixtures)
from tests.test_plan_coverage import SPEC, doc, task, write


def item(f):
    return f.get("/roadmap").json()["milestones"][0]["items"][0]


def covers(f):
    return {t["title"]: t["covers"] for t in item(f)["tasks"]}


def yaml_covers(f):
    tasks = yaml.safe_load((f.repo / ".moshpit/roadmap.yaml").read_text())["milestones"][0]["items"][0]["tasks"]
    return {t["title"]: t.get("covers") for t in tasks}


def test_covers_and_names_are_kept_and_a_replan_replaces_them(build_flow):
    f = build_flow
    first = doc([task("Show hint", "1-3"), task("Log hint", "4")])
    first["milestones"][0]["items"][0]["criteria_names"] = {"1": "Show"}
    out = write(f, [first])
    assert out[0].startswith("ok"), out[0]
    assert covers(f) == yaml_covers(f) == {"Show hint": [1, 2, 3], "Log hint": [4]}
    assert item(f)["criteria_names"] == {"1": "Show"}

    out = write(f, [doc([task("Show hint", "1"), task("Log hint", [2, 3, 4])])])
    assert out[0].startswith("ok"), out[0]
    assert covers(f) == {"Show hint": [1], "Log hint": [2, 3, 4]}
    assert item(f)["criteria_names"] == {}


def test_the_only_task_of_an_item_covers_every_criterion(build_flow):
    f = build_flow
    assert write(f, [doc([task("Hints")])])[0].startswith("ok")
    assert covers(f) == {"Hints": [1, 2, 3, 4]}


def test_a_changed_spec_drops_the_covers_of_a_task_the_plan_leaves_out(build_flow):
    f = build_flow
    write(f, [doc([task("Show hint", "1-3"), task("Log hint", "4")])])
    out = write(f, [doc([task("Show hint", "1-2")], spec=SPEC.split("\n3.")[0] + "\n3. Hints can be turned off."),
                    ])
    assert out[0].startswith("ERROR")  # criterion 3 has no task
    out = write(f, [doc([task("Show hint", "1-3")], spec=SPEC.split("\n3.")[0] + "\n3. Hints can be turned off.")])
    assert out[0].startswith("ok"), out[0]
    assert covers(f) == {"Show hint": [1, 2, 3], "Log hint": None}  # its numbers meant other criteria


def test_an_old_database_gets_the_columns_and_keeps_its_rows(tmp_path):
    path = tmp_path / "db" / "old.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("ALTER TABLE task DROP COLUMN covers")
    c.execute("ALTER TABLE roadmap_item DROP COLUMN criteria_names")
    c.execute("DELETE FROM schema_version")
    c.execute("INSERT INTO schema_version VALUES (37)")
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    c.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path)"
              " VALUES ('p', 'R-1', 'M1', 'Old item', 0, 'specs/R-1.md')")
    c.execute("INSERT INTO task (project_id, id, uid, phase_id, title, branch, created_by, created_at)"
              " VALUES ('p', 'T-1', 'tu', 'build', 'Old task', 'task/T-1', 'm', 't')")
    c.commit()
    c.close()
    db.init_db(path)
    c = db.connect(path)
    assert c.execute("SELECT title, covers FROM task").fetchone()[:] == ("Old task", None)
    assert c.execute("SELECT title, criteria_names FROM roadmap_item").fetchone()[:] == ("Old item", None)
    c.close()
