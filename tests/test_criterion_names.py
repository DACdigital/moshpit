"""The planner may give each acceptance criterion a short name. roadmap.yaml keeps the names."""

import pytest
import yaml

from tests.test_flow import build_flow, flow  # noqa: F401  (fixtures)
from tests.test_plan_coverage import doc, task, tasks_of, write


def named(names):
    plan = doc([task("Hints")])
    plan["milestones"][0]["items"][0]["criteria_names"] = names
    return plan


def written_item(f):
    return yaml.safe_load((f.repo / ".moshpit/roadmap.yaml").read_text())["milestones"][0]["items"][0]


def test_the_names_are_written_to_the_roadmap_file(build_flow):
    f = build_flow
    out = write(f, [named({"1": "  Show a\nhint ", "3": "x" * 30})])  # not every criterion needs one
    assert out[0].startswith("ok"), out[0]
    assert written_item(f)["criteria_names"] == {1: "Show a hint", 3: "x" * 30}


def test_a_plan_without_names_is_written_without_them(build_flow):
    f = build_flow
    assert write(f, [doc([task("Hints")])])[0].startswith("ok")
    assert "criteria_names" not in written_item(f)


@pytest.mark.parametrize("names,says", [
    ({"2": "x" * 31}, "criterion 2 of R-1 must be 1 to 30 characters"),
    ({"2": "  "}, "criterion 2 of R-1 must be 1 to 30 characters"),
    ({"2": 7}, "criterion 2 of R-1 must be 1 to 30 characters"),
    ({"9": "Nine"}, "R-1 names criterion '9', which its spec does not have"),
    (["Show a hint"], "criteria_names of R-1 must be an object"),
], ids=["too-long", "blank", "not-text", "unknown-criterion", "not-an-object"])
def test_a_bad_name_is_refused_and_nothing_is_written(build_flow, names, says):
    f = build_flow
    out = write(f, [named(names)])
    assert out[0].startswith("ERROR") and says in out[0], out[0]
    assert tasks_of(f) == {}
