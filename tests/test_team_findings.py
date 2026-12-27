"""Team findings: short facts a builder leaves on moshpit_done for later builders. On unless switched off."""

import json

import pytest
from mcp import types

from moshpit.flow import team_findings
from moshpit.integrations import config
from moshpit.workers.mcp import build_server, build_tools
from tests.flow_env import GOOD_ADD, commit_in

GOOD = {"fact": "add() takes ints only", "checked": "ran check.py", "files": ["add.py"]}


@pytest.fixture
def flow(build_api):
    client, f = build_api()
    with client:
        yield f


def switch_on(f, value="true"):
    path = f.c.app.state.runs.data_dir / "integrations.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"demo:\n  team_findings:\n    enabled: {value}\n")


def rows(f):
    return f.sql("SELECT * FROM team_finding ORDER BY rowid")


def build(f, findings_per_round):
    """One task; each builder round calls done with the next findings. A review asks for changes between rounds."""
    replies, offered, rounds, total = [], [], list(findings_per_round), len(findings_per_round)

    async def backend(client, text, tools):
        schema = next(t for t in build_tools(tools, role_id="backend-dev") if t.name == "moshpit_done").input_schema
        offered.append("findings" in schema["properties"])
        commit_in(client.options.cwd, {"add.py": GOOD_ADD + f"# round {len(replies)}\n"})
        replies.append(await tools.done("implemented", [], rounds.pop(0)))

    async def reviewer(client, text, tools):
        if rounds:
            await tools.review_report("changes", "again", [{"severity": "blocking", "file": "add.py", "line": 1,
                                                            "text": "round two"}])
        else:
            await tools.review_report("approve", "ok", [])

    f.script.on["backend-dev"] = backend
    f.script.on["reviewer"] = reviewer
    tid = f.plan_and_approve_specs()[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: len(f.get(f"/tasks/{tid}/checks").json()["reviews"]) == total
            and f.task(tid)["status"] == "review", "reviewed")
    return tid, replies, offered


def done_through_the_server(tools, arguments):
    """Call moshpit_done as an agent does: the server checks the input against the schema first."""
    server = build_server(tools, False, "backend-dev")["instance"]
    handler = server.get_request_handler("tools/call").handler
    return handler(None, types.CallToolRequestParams(name="moshpit_done", arguments=arguments))


@pytest.mark.parametrize("findings", [
    None, "add.py is nice", {}, ["a string"], [{"fact": "f", "files": ["add.py"]}], [{**GOOD, "files": "add.py"}],
    [{**GOOD, "files": [1]}], [{**GOOD, "fact": 1}],
])
def test_a_wrong_shape_never_refuses_the_done_call(flow, findings):
    switch_on(flow)

    async def backend(client, text, tools):
        commit_in(client.options.cwd, {"add.py": GOOD_ADD})
        await done_through_the_server(tools, {"summary": "implemented", "findings": findings})

    flow.script.on["backend-dev"] = backend
    tid = flow.plan_and_approve_specs()[0]
    flow.until(lambda: flow.task(tid)["status"] == "ready", "ready")
    flow.ok(flow.post("/build/dispatch"))
    flow.until(lambda: flow.task(tid)["status"] == "review", "review")
    assert rows(flow) == []


def test_on_without_any_setting(flow):
    _, _, offered = build(flow, [[GOOD]])
    assert [r["fact"] for r in rows(flow)] == [GOOD["fact"]] and offered == [True]


def test_switched_off_keeps_nothing_and_offers_no_field(flow):
    switch_on(flow, "false")
    _, replies, offered = build(flow, [[GOOD]])
    assert rows(flow) == [] and offered == [False]
    assert "finding" not in replies[0].lower()


OFF = {"date": "demo: {team_findings: {enabled: 2020-13-45}}", "unclosed": "[unclosed", "list": "- demo",
       "project-not-a-mapping": "demo: off", "word": "demo: {team_findings: yes}", "bare-false": "demo: {team_findings: false}",
       "text": "demo: {team_findings: {enabled: 'true'}}", "false": "demo: {team_findings: {enabled: false}}",
       "misspelt": "demo: {team_findings: {enable: false}}"}
ON = {"empty-file": "", "other-project": "other: {team_findings: {enabled: false}}", "other-key": "demo: {plane: {}}",
      "no-value": "demo: {team_findings: }", "empty": "demo: {team_findings: {}}", "no-project-value": "demo: ",
      "bad-value-elsewhere": "other: {x: 2020-13-45}\ndemo: {}"}


@pytest.mark.parametrize("text,on", [(t, False) for t in OFF.values()] + [(t, True) for t in ON.values()],
                         ids=[*OFF, *ON])
def test_on_unless_switched_off_or_not_understood(tmp_path, text, on):
    (tmp_path / "integrations.yaml").write_text(text)
    assert team_findings.enabled(tmp_path, "demo", "backend-dev") is on


@pytest.mark.parametrize("text", [OFF["list"], OFF["project-not-a-mapping"]], ids=["list", "project-not-a-mapping"])
def test_the_setting_of_a_file_of_the_wrong_shape_reads_as_off(tmp_path, text):
    (tmp_path / "integrations.yaml").write_text(text)
    assert config.team_findings_enabled(tmp_path, "demo") is False


def test_a_role_that_does_not_build_has_no_findings(tmp_path):
    (tmp_path / "integrations.yaml").write_text("demo: {team_findings: {enabled: true}}")
    assert team_findings.enabled(tmp_path, "demo", "backend-dev")
    assert not team_findings.enabled(tmp_path, "demo", "reviewer")


def test_saved_replaced_by_the_next_list_and_stamped_at_merge(flow):
    switch_on(flow)
    second = {**GOOD, "fact": "add() is tested by check.py"}
    tid, replies, offered = build(flow, [[GOOD], [second]])
    assert offered == [True, True] and "refused" not in replies[0]
    old, new = rows(flow)
    assert (old["id"], old["state"], old["state_by"]) == ("F-1", "replaced", new["agent_id"])
    assert (new["id"], new["state"], new["task_id"], new["base_commit"]) == ("F-2", "active", tid, None)
    assert new["fact"] == second["fact"] and json.loads(new["files"]) == ["add.py"] and new["run_id"]
    a = flow.ok(flow.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    flow.ok(flow.decide(a["id"]))
    old, new = rows(flow)
    assert new["base_commit"] == flow.git("rev-parse", "main") and old["base_commit"] is None


def test_bad_findings_are_named_and_the_good_one_is_kept(flow):
    switch_on(flow)
    bad = ["add.py is nice", {**GOOD, "files": ["gone.py"]}, GOOD, GOOD]
    tid, replies, _ = build(flow, [bad])
    assert [r["id"] for r in rows(flow)] == ["F-1"] and flow.task(tid)["status"] == "review"
    for part in ("#1: not an object", "#2: gone.py", "#4: only 3"):
        assert part in replies[0]


@pytest.mark.parametrize("change", [
    {"fact": ""}, {"fact": None}, {"fact": "x" * 301}, {"checked": "x" * 151}, {"checked": "\u200b"}, {"files": []},
    {"files": "add.py"}, {"files": [1]}, {"files": ["add.py"] * 6}, {"files": ["../add.py"]}, {"files": ["."]},
    {"files": ["*.py"]}, {"files": [".moshpit"]},
    {"files": ["\ud800.py"]}, {"fact": "/a " * 100},
])
def test_refused_finding(flow, change):
    switch_on(flow)
    _, replies, _ = build(flow, [[{**GOOD, **change}]])
    assert rows(flow) == [] and "#1:" in replies[0] and "ready for review" in replies[0]


def test_text_is_cleaned_to_one_line_without_secrets(flow):
    switch_on(flow)
    key = "gh" + "p_" + "a1B2" * 9
    value = "hunter" + "2222"
    fact = f"one\ntwo\u202e\x07 \ud800{key[:6]}\u200b{key[6:]} end /home/someone/x.py DATABASE_PASSWORD={value}"
    build(flow, [[{**GOOD, "fact": fact, "files": ["./check.py", "add.py"]}]])
    (row,) = rows(flow)
    assert row["fact"].startswith("one two <secret>") and " end " in row["fact"]
    assert key[:6] not in row["fact"] and "someone" not in row["fact"] and value not in row["fact"]
    assert json.loads(row["files"]) == ["check.py", "add.py"]


def test_something_that_is_not_a_list_changes_nothing(flow):
    switch_on(flow)
    _, replies, _ = build(flow, [[GOOD], "add.py is nice"])
    assert [r["state"] for r in rows(flow)] == ["active"] and "not a list" in replies[1]


def test_a_failing_save_does_not_block_the_report(flow):
    switch_on(flow)
    with flow.c.app.state.flow.conn() as c:
        c.execute("CREATE TRIGGER no_findings BEFORE INSERT ON team_finding BEGIN SELECT RAISE(ABORT, 'full'); END")
        c.commit()
    tid, replies, _ = build(flow, [[GOOD]])
    assert "were not saved" in replies[0] and flow.task(tid)["status"] == "review"


def test_a_failing_log_does_not_block_the_review(flow):
    switch_on(flow)
    with flow.c.app.state.flow.conn() as c:
        c.execute("CREATE TRIGGER no_findings BEFORE INSERT ON team_finding BEGIN SELECT RAISE(ABORT, 'full'); END")
        c.execute("CREATE TRIGGER no_log BEFORE INSERT ON run_event WHEN NEW.payload LIKE '%findings_not_saved%'"
                  " BEGIN SELECT RAISE(ABORT, 'full'); END")
        c.commit()
    tid, replies, _ = build(flow, [[GOOD]])
    assert "were not saved" in replies[0] and flow.task(tid)["status"] == "review"


def test_the_tool_shows_the_form_and_calls_it_notes(flow):
    switch_on(flow)
    seen = []

    async def backend(client, text, tools):
        seen.append(next(t for t in build_tools(tools, role_id="backend-dev") if t.name == "moshpit_done"))

    start(flow, backend)
    flow.until(lambda: seen, "offered")
    shown = seen[0].input_schema["properties"]["findings"]["anyOf"][0]
    assert shown["type"] == "array" and shown["items"]["required"] == ["fact", "checked", "files"]
    assert set(shown["items"]["properties"]) == {"fact", "checked", "files"}
    assert "notes" in seen[0].description and team_findings.EXAMPLE in seen[0].description


def start(f, backend):
    f.script.on["backend-dev"] = backend
    tid = f.plan_and_approve_specs()[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    return tid


def send(f, *sends, between=None):
    """One builder run that reports done with each of `sends` through the tool server. Returns (task, answers,
    review starts, takes of the task branch), the last two counted from the run's start."""
    answers, reviews, takes, done = [], [], [], []
    service = f.c.app.state.flow

    async def backend(client, text, tools):
        commit_in(client.options.cwd, {"add.py": GOOD_ADD})
        service.on_task_review = lambda *a: reviews.append(a)
        take = tools.m._take_over
        tools.m._take_over = lambda *a: (takes.append(a), take(*a))
        for n, findings in enumerate(sends):
            if n and between:
                between()
            args = {"summary": "implemented"} | ({} if findings is None else {"findings": findings})
            out = await done_through_the_server(tools, args)
            assert not out.is_error
            answers.append(out.content[0].text)
        done.append(len(takes))  # here: after the turn the run's end may read the branch too

    tid = start(f, backend)
    f.until(lambda: done, "sent")
    return tid, answers, len(reviews), done[0]


@pytest.mark.parametrize("wrong, why", [
    ("add() takes ints only, checked with check.py", "not a list"),
    ("{}", "not a list"),
    (["a string"], "#1: not an object"),
    ([{"fact": "f", "files": ["add.py"]}], "checked is missing or not a string"),
    ([{**GOOD, "files": "add.py"}], "files is missing or not a list of strings"),
], ids=["string", "empty-object", "entry-string", "no-checked", "files-string"])
def test_a_wrong_form_gets_one_more_try(flow, wrong, why):
    switch_on(flow)
    tid, answers, reviews, takes = send(flow, wrong, [GOOD], [GOOD])
    assert why in answers[0] and team_findings.EXAMPLE in answers[0] and "once more" in answers[0]
    assert "ready for review" in answers[0] and "Stop now." not in answers[0]
    assert answers[1] == "ok. Team notes saved. Stop now." and answers[2] == "ok. Stop now."
    assert [(r["fact"], r["state"]) for r in rows(flow)] == [(GOOD["fact"], "active")]
    assert (reviews, takes) == (1, 1) and flow.task(tid)["status"] == "review"


def test_a_list_written_as_json_in_a_string_is_read(flow):
    switch_on(flow)
    _, answers, _, _ = send(flow, json.dumps([GOOD]))
    assert answers == ["ok. The task is marked ready for review. Stop now."]
    assert [r["fact"] for r in rows(flow)] == [GOOD["fact"]]


def test_a_second_wrong_form_ends_it(flow):
    switch_on(flow)
    _, answers, reviews, _ = send(flow, "nice", ["still nice"], [GOOD])
    assert "not an object" in answers[1] and "once more" not in answers[1] and answers[1].endswith("Stop now.")
    assert answers[2] == "ok. Stop now." and rows(flow) == [] and reviews == 1


def test_a_second_send_keeps_the_good_note_of_the_first_when_it_has_none(flow):
    switch_on(flow)
    send(flow, [GOOD, "nice"], ["nice"])
    assert [r["state"] for r in rows(flow)] == ["active"]


def test_an_empty_second_list_says_that_nothing_is_new(flow):
    switch_on(flow)
    _, answers, _, _ = send(flow, [GOOD, "nice"], [])
    assert answers[1] == "ok. No new team notes. Stop now."
    assert [r["state"] for r in rows(flow)] == ["active"]


def test_a_done_without_notes_leaves_the_try_open(flow):
    switch_on(flow)
    _, answers, reviews, _ = send(flow, "nice", None, [GOOD])
    assert answers[1] == "ok. Stop now." and len(rows(flow)) == 1 and reviews == 1


@pytest.mark.parametrize("status", ["done", "cancelled"])
def test_no_second_send_for_a_closed_task(flow, status):
    switch_on(flow)

    def close():
        with flow.c.app.state.flow.conn() as c:
            c.execute("UPDATE task SET status = ?", (status,))
            c.commit()

    _, answers, _, _ = send(flow, "nice", [GOOD], between=close)
    assert "the task is closed" in answers[1] and rows(flow) == []


def test_refused_content_shows_the_form_and_offers_no_try(flow):
    switch_on(flow)
    _, answers, _, _ = send(flow, [{**GOOD, "files": ["gone.py"]}], [GOOD])
    assert team_findings.EXAMPLE in answers[0] and "once more" not in answers[0]
    assert answers[1] == "ok. Stop now." and rows(flow) == []


def test_no_second_send_after_the_setting_is_switched_off(flow):
    switch_on(flow)
    _, answers, _, _ = send(flow, "nice", [GOOD], between=lambda: switch_on(flow, "false"))
    assert answers[1] == "ok. Stop now." and rows(flow) == []


def test_a_deeply_nested_string_is_not_a_list():
    assert team_findings.wrong_form("[" * 100_000)
