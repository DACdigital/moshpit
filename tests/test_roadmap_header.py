"""roadmap.yaml is rewritten from scratch on every plan write, hold and reorder. PyYAML has no round-trip
mode and no round-trip writer is a dependency, so comments in the old file are lost; every write site
therefore puts a generated-file header on top, so the file says what it is."""

import pytest
import yaml

from moshpit.flow import plan

PLAN = {"milestones": [
    {"id": "M0", "name": "Proof", "items": [
        {"id": "R-1", "title": "Measure it", "spec": "1. A runbook exists.",
         "tasks": [{"title": "Write runbook", "owns": ["runbook.md"]}]},
        {"id": "R-2", "title": "Add function", "after": ["R-1"], "spec": "1. add(1, 2) returns 3.",
         "tasks": [{"title": "Build add", "owns": ["build_add.py"]}]}]},
    {"id": "M1", "name": "Build", "after": ["R-2"], "items": [
        {"id": "R-3", "title": "Hints", "spec": "1. A hint is shown.", "tasks": [{"title": "Hint", "owns": ["hint.py"]}]}]},
]}


@pytest.fixture
def planned(build_api):
    client, f = build_api()
    with client:
        f.plan_and_approve_specs(PLAN)
        yield f


def text(f):
    return (f.repo / ".moshpit/roadmap.yaml").read_text()


def test_the_dump_helper_puts_one_header_line_over_the_document():
    doc = {"milestones": [{"id": "M0", "name": "Proof", "items": []}]}
    t = plan.roadmap_text(doc)
    assert t.startswith("# Generated file")
    assert not t.splitlines()[1].startswith("#")  # exactly one header line, then the document
    assert yaml.safe_load(t) == doc  # the header is a comment: the document survives it


def test_write_plan_starts_the_file_with_the_generated_header(planned):
    assert text(planned).startswith("# Generated file")


def test_set_after_keeps_the_header(planned):
    r = planned.c.put("/v1/projects/demo/roadmap/item/R-3/after", json={"after": ["R-2"]})
    assert r.status_code == 200, r.text
    assert text(planned).startswith("# Generated file")
    assert yaml.safe_load(text(planned))["milestones"][1]["items"][0]["after"] == ["R-2"]


def test_reorder_keeps_the_header(planned):
    r = planned.c.put("/v1/projects/demo/roadmap/order",
                      json={"kind": "milestone", "id": "M1", "position": 1, "reason": "Ship proof first"})
    assert r.status_code == 200, r.text
    assert text(planned).startswith("# Generated file")