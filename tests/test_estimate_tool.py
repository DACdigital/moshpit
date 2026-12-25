"""The architect's estimate tool says what an estimate looks like, and refuses nothing before moshpit's own check."""

import jsonschema
import pytest

from moshpit.flow import discovery
from moshpit.workers import mcp

FULL = {"epics": [{"id": "E1", "title": "Core", "conditional": False, "tasks": [{"id": "T1", "title": "Add"}]}]}


def schema():
    (tool,) = [t for t in mcp.build_tools(None, role_id="architect") if t.name == "moshpit_estimate_write"]
    return tool.input_schema


def test_the_schema_names_every_field_of_an_epic_and_of_a_task():
    shaped = discovery.normalize_estimate(FULL)
    epic = schema()["properties"]["estimate"]["properties"]["epics"]["items"]["properties"]
    assert set(epic) == set(shaped["epics"][0])
    task = epic["tasks"]["items"]["properties"]
    assert set(task) == set(shaped["epics"][0]["tasks"][0])
    assert all(field["description"] for field in [*epic.values(), *task.values()])


@pytest.mark.parametrize("estimate", [
    FULL,
    {"epics": "none yet"},
    {"epics": []},
    {"epics": ["E1"]},
    {"epics": [{"title": "no id", "tasks": "T1"}]},
    {"epics": [{"id": 1, "title": 2, "conditional": "yes", "tasks": [{"id": 3, "title": 4, "hours": "5", "refs": "R1",
                                                                     "role": None, "priority": "Must", "other": 1}]}]},
    {"epics": [{"id": "E1", "title": "x", "tasks": ["T1", {}]}]},
    {},
])
def test_what_moshpit_checks_itself_is_not_refused_before(estimate):
    jsonschema.validate({"estimate": estimate}, schema())
