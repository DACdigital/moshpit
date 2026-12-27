"""The builder reports what it ran on moshpit_done. Missing evidence is refused; anything else is only marked."""

import json

import pytest

from moshpit.flow import evidence

RAN = {"title": "adds", "command": "python3 check.py", "result": "pass"}
NOT_RUN = {"title": "large numbers", "command": "", "result": "not_run", "note": "needs a machine we do not have"}


# the report -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw", [
    None, "", "I tested it", {}, [], {"scenarios": []}, {"scenarios": "all good"}, {"scenarios": [{}]},
    {"scenarios": [{"title": " ", "command": ""}]}, {"no_runtime_change": ""}, {"no_runtime_change": True},
], ids=["none", "empty", "words", "no-keys", "list", "no-scenario", "not-a-list", "empty-scenario",
        "blank-scenario", "no-reason", "reason-not-text"])
def test_evidence_without_a_scenario_or_a_reason_is_no_report(raw):
    assert evidence.report(raw) is None


def test_a_report_given_as_json_text_counts():
    assert evidence.report(json.dumps({"scenarios": [RAN]}))["scenarios"][0]["command"] == "python3 check.py"


@pytest.mark.parametrize("path,text", [
    ("README.md", True), ("docs/guide.RST", True), ("notes.txt", True), ("add.py", False), ("Makefile", False),
    ("AGENTS.md", False), ("sub/CLAUDE.md", False), (".claude/skills/x/SKILL.md", False),
    (".moshpit/roles/qa.md", False),
])
def test_only_plain_documents_are_text(path, text):
    assert evidence.is_text(path) is text


@pytest.mark.parametrize("raw,changed,refused", [
    (None, ["add.py"], True), ({"scenarios": [NOT_RUN]}, ["add.py"], False),
    ({"no_runtime_change": "docs"}, ["README.md"], False), ({"no_runtime_change": "docs"}, ["README.md", "add.py"], True),
    ({"no_runtime_change": "docs"}, ["AGENTS.md"], True), ({"no_runtime_change": "docs"}, None, False),
], ids=["nothing", "not-run-with-reason", "text-only", "code-too", "agent-file", "diff-not-read"])
def test_what_is_refused(raw, changed, refused):
    why = evidence.missing(evidence.report(raw), changed)
    assert (why is not None) is refused
    if refused:
        assert "not_run" in why  # the honest way out is named


# the marks ------------------------------------------------------------------------------------------

def call(command, id="t1", ok=True, output="ok"):
    return [("tool_call", {"id": id, "name": "Bash", "input": {"command": command}}),
            ("tool_result", {"id": id, "ok": ok, "summary": output})]


def wrote(path, id="w1", ok=True, name="Edit"):
    return [("tool_call", {"id": id, "name": name, "input": {"file_path": path}}),
            ("tool_result", {"id": id, "ok": ok, "summary": ""})]


def marked(events, scenario, root="/work"):
    return evidence.checked(events, evidence.report({"scenarios": [scenario]}), root)[0]


def test_a_logged_command_carries_its_output_and_no_mark():
    got = marked(call("  python3 check.py\n", output="3 passed"), RAN)
    assert got["marks"] == [] and got["output"] == "3 passed"


@pytest.mark.parametrize("events,marks", [
    ([], ["not found in the log"]),
    (call("python3 check.py -x"), ["not found in the log"]),
    (call("python3 check.py", ok=False, output="Exit code 1\nboom"), ["ended with an error"]),
    (call("python3 check.py", ok=False, output="Permission to use Bash was denied"), ["did not run"]),
    (call("python3 check.py") + wrote("/work/add.py"), ["ran before the last change"]),
    (call("python3 check.py") + wrote("add.py", name="Write"), ["ran before the last change"]),
    (wrote("/work/add.py") + call("python3 check.py"), []),
    (call("python3 check.py") + wrote("/work/README.md"), []),
    (call("python3 check.py") + wrote("/work/add.py", ok=False), []),
    (call("python3 check.py") + wrote("/elsewhere/notes.py"), []),
    (call("python3 check.py") + wrote("/work/add.py") + call("python3 check.py", id="t2"), []),
], ids=["never-ran", "other-text", "failed", "refused", "edited-after", "written-after", "edited-before",
        "text-edited", "edit-failed", "outside-the-work-folder", "ran-again"])
def test_the_marks_come_from_the_log(events, marks):
    assert marked(events, RAN)["marks"] == marks


def test_a_scenario_that_did_not_run_or_failed_says_so():
    assert marked([], NOT_RUN)["marks"] == ["could not run: needs a machine we do not have"]
    assert marked([], {**NOT_RUN, "note": ""})["marks"] == ["could not run: no reason given"]
    assert marked(call("python3 check.py"), {**RAN, "result": "fail"})["marks"] == ["fails"]
