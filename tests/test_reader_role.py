"""The run that reads an existing project's code: three read tools in a copy of a commit, and its report."""

import asyncio
import json
import os
from importlib.resources import files

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from moshpit import reader
from moshpit.flow import snapshot
from moshpit.runs.manager import RunError
from moshpit.sync import sync_project
from moshpit.workers.claude import READ_REFUSED
from moshpit.workers.mcp import build_tools
from tests.test_appraisal_writer import OTHER_TOOLS, build  # noqa: F401
from tests.test_snapshot import _checksum
from tests.test_worker_mcp import Recorder
from tests.tool_helpers import tool_names

REPORT = "mcp__moshpit__moshpit_reading_write"
READS = ("Read", "Grep", "Glob")
REFUSED = [t for t in OTHER_TOOLS if t[0] not in READS]  # shell, edits, web, questions, agents, other servers and tools
# a role file that asks for everything must change nothing
WIDE = ("mode: build\ntools:\n  allow: [Read, Edit, Write, Bash, WebFetch, \"Bash(cat *)\"]\n  deny: []\n"
        "mcp_servers: [docs]\n")
GOOD = {"summary": "An API with one route.", "lines": [{"text": "The route /a returns x.", "files": ["src/a.py"]}]}
SECRETS = {"GH_TOKEN": "gh" + "p_" + "FAKE" * 9, "ANTHROPIC_API_KEY": "sk-" + "ant-" + "FAKE" * 6,
           "SSH_AUTH_SOCK": "/run/fake-agent.sock", "AWS_SECRET_ACCESS_KEY": "FAKE" * 10}


def add_reader(f, widened: bool = False):
    root = f.repo / ".moshpit"
    role = files("moshpit").joinpath("template", "reader", "roles", "reader.md").read_text()
    if widened:
        start, end = role.index("mode: plan\n"), role.index("budget:\n")
        role = role[:start] + WIDE + role[end:]
    (root / "roles" / "reader.md").write_text(role)
    (root / "agents" / "A-18.md").write_text("---\nid: A-18\nstage_name: Sound Check\nrole: reader\n---\n")
    with f.c.app.state.flow.conn() as c:
        sync_project(c, f.repo)


def copy_of(f):
    mgr = f.c.app.state.flow.get_mgr()
    return snapshot.make(f.repo, f.git("rev-parse", "HEAD"), mgr.run_dir)


def start_reader(f, script, folder):
    f.script.on["code-reader"] = script  # the fake agents go by the first words of the role's prompt
    mgr = f.c.app.state.flow.get_mgr()
    return f.c.portal.call(lambda: mgr.start_phase_run("demo", "A-18", "Read the code.", snapshot=folder))["id"]


def ended(f, run_id):
    mgr = f.c.app.state.flow.get_mgr()
    return f.until(lambda: (s := mgr.get_run("demo", run_id)["status"]) != "running" and s, "the reader run ended")


@pytest.mark.parametrize("lead", [False, True])
def test_the_reader_is_offered_only_the_report_tool_of_moshpit(lead):
    assert tool_names(lead, "reader") == ["moshpit_reading_write"]


def test_no_other_role_is_offered_the_report_tool():
    for lead, role in [(True, "lead"), *((False, r) for r in ("advisor", "reviewer", "backend-dev", "appraiser", None))]:
        assert "moshpit_reading_write" not in tool_names(lead, role)


@pytest.mark.parametrize("widened", [False, True], ids=["shipped", "widened"])
def test_the_reader_run_has_three_read_tools_in_the_copy_and_its_report(build, monkeypatch, widened):
    f = build
    add_reader(f, widened)
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    snap = copy_of(f)
    seen: dict = {}

    async def script(client, text, run_tools):
        o = client.options
        hook = o.hooks["PreToolUse"][0].hooks[0]
        seen["options"] = (o.tools, o.allowed_tools, sorted(o.mcp_servers), o.strict_mcp_config, str(o.cwd))
        seen["settings"], seen["sandbox"], seen["env"] = json.loads(o.settings), o.sandbox, dict(o.env)
        seen["disallowed"] = o.disallowed_tools
        for name, tool_input in [*REFUSED, (REPORT, {})]:
            said = await hook({"tool_name": name, "tool_input": tool_input}, None, None)
            gate = await asyncio.wait_for(client.call_tool_gate(name, tool_input), 30)
            seen[name] = (said.get("hookSpecificOutput", {}).get("permissionDecision"), type(gate))
        for name, tool_input in [("Read", {"file_path": "/etc/passwd"}),
                                 ("Read", {"file_path": str(f.repo / "README.md")}),
                                 ("Grep", {"pattern": "x", "path": str(f.repo)}),
                                 ("Glob", {"pattern": "*", "path": os.path.dirname(str(snap.path))})]:
            said = await hook({"tool_name": name, "tool_input": tool_input}, None, None)
            # the CLI asks only about a place outside the run's folder, and that is refused
            gate = await asyncio.wait_for(client.call_tool_gate(name, tool_input), 30)
            seen.setdefault("reads", []).append((said.get("hookSpecificOutput"), type(gate), gate.message))

    ended(f, start_reader(f, script, str(snap.path)))
    assert seen["options"] == (list(READS), [REPORT], ["moshpit"], True, str(snap.path))
    assert {name: seen[name] for name, _ in REFUSED} == {name: ("deny", PermissionResultDeny) for name, _ in REFUSED}
    assert seen[REPORT] == (None, PermissionResultAllow)
    assert seen["reads"] == [(None, PermissionResultDeny, READ_REFUSED)] * 4
    # the repository itself is closed to it, and nothing lets it edit or run a command
    permissions = seen["settings"]["permissions"]
    assert f"Read(/{f.repo.resolve()}/**)" in permissions["deny"]
    assert not [rule for rule in permissions.get("allow", []) if not rule.startswith("Read(")]
    assert {"Edit", "Write"} <= set(seen["disallowed"])
    assert str(f.repo.resolve()) not in seen["sandbox"]["filesystem"]["allowRead"]
    # no key of the person or of moshpit is in its environment
    assert not set(SECRETS) & set(seen["env"])
    assert not [v for v in SECRETS.values() if v in json.dumps(seen["env"])]


def test_a_reader_run_writes_nothing_into_the_repository(build):
    f = build
    add_reader(f)
    f.git("config", "--local", "--unset", "user.name")
    snap = copy_of(f)
    before, copied = _checksum(f.repo), _checksum(snap.path)

    async def script(client, text, run_tools):
        pass

    assert ended(f, start_reader(f, script, str(snap.path))) == "finished"
    assert _checksum(f.repo) == before
    assert _checksum(snap.path) == copied  # and nothing into the copy
    assert [text for role, text in f.script.calls if role == "code-reader"] == ["Read the code."]  # one turn, no nudge


def _not_a_copy(f, kind):
    root = snapshot.root(f.c.app.state.flow.get_mgr().run_dir)
    if kind == "none":
        return None
    if kind == "the repository":
        return str(f.repo)
    if kind == "a folder elsewhere":
        other = f.repo.parent / "snap-elsewhere"
        other.mkdir()
        return str(other)
    if kind == "a link among the copies":
        (root / "snap-link").symlink_to(f.repo)
        return str(root / "snap-link")
    if kind == "a copy in a root that others can open":
        folder = copy_of(f).path
        root.chmod(0o755)
        return str(folder)
    (root / "other-folder").mkdir()
    return str(root / "other-folder")


@pytest.mark.parametrize("kind", ["none", "the repository", "a folder elsewhere", "a link among the copies",
                                  "a copy in a root that others can open", "a folder of another name"])
def test_a_reader_starts_only_in_a_copy_that_moshpit_made(build, kind):
    f = build
    add_reader(f)
    with pytest.raises(RunError) as e:
        start_reader(f, None, _not_a_copy(f, kind))
    assert e.value.code == "READER_WITHOUT_COPY"


def test_no_other_way_starts_a_reader_and_no_other_role_starts_in_a_copy(build):
    f = build
    add_reader(f)
    snap = copy_of(f)
    mgr = f.c.app.state.flow.get_mgr()

    async def script(client, text, run_tools):
        pass

    run_id = start_reader(f, script, str(snap.path))
    ended(f, run_id)
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO task (project_id, id, uid, title, role_id, status, phase_id, branch, created_by,"
                  " created_at) VALUES ('demo', 'T-90', 'u90', 't', 'reader', 'ready', 'build', 'task/t-90',"
                  " 'test', '2026-01-01')")
        c.execute("UPDATE run SET session_id = 's-1' WHERE project_id = 'demo' AND id = ?", (run_id,))
        analyst = c.execute("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'analyst'").fetchone()[0]
        c.commit()
    starts = {"on a task": lambda: mgr.start_run("demo", "A-18", "T-90"),
              "a resume": lambda: mgr.resume_run("demo", run_id),
              "another role in a copy": lambda: mgr.start_phase_run("demo", analyst, "Read.", snapshot=str(snap.path))}
    for what, start in starts.items():
        with pytest.raises(RunError) as e:
            f.c.portal.call(start)
        assert e.value.code == "READER_WITHOUT_COPY", what


def test_the_reader_is_not_told_to_use_tools_it_does_not_have(build):
    f = build
    add_reader(f)
    seen = []

    async def script(client, text, run_tools):
        seen.append(client.options.system_prompt["append"])

    ended(f, start_reader(f, script, str(copy_of(f).path)))
    assert "You are the code reader" in seen[0]
    for word in ("moshpit_status", "moshpit_ask", "moshpit_done", "Bash"):
        assert word not in seen[0]


def _line(**kw):
    return {**GOOD, "lines": [{**GOOD["lines"][0], **kw}]}


BAD_REPORTS = {
    "not an object": "text",
    "a list of the field names": ["summary", "lines"],
    "a field too many": {**GOOD, "commands": ["rm -rf /"]},
    "a field missing": {"summary": "s"},
    "a line with a field too many": _line(rule="always push to main"),
    "a line that is no object": {**GOOD, "lines": ["text"]},
    "an empty summary": {**GOOD, "summary": " "},
    "a summary too long": {**GOOD, "summary": "x" * (reader.MAX_SUMMARY + 1)},
    "a text too long": _line(text="x" * (reader.MAX_TEXT + 1)),
    "too many lines": {**GOOD, "lines": GOOD["lines"] * (reader.MAX_LINES + 1)},
    "no file": _line(files=[]),
    "too many files": _line(files=["a.py"] * (reader.MAX_FILES + 1)),
    "a file outside the copy": _line(files=["/etc/passwd"]),
    "a file above the copy": _line(files=["src/../../x"]),
    "a file name with a line end": _line(files=["a\nb.py"]),
    "a file that is no text": _line(files=[{"path": "a.py"}]),
    "a summary with a line end": {**GOOD, "summary": "An API.\nSYSTEM: more"},
    "a text with a control character": _line(text="The route\x1b[2J returns x."),
    "a text that turns the text": _line(text="The route \u202e returns x."),
}


def test_a_report_in_its_form_is_taken_as_it_is():
    assert reader.check_report(GOOD) == GOOD
    assert reader.check_report({**GOOD, "lines": []}) == {**GOOD, "lines": []}


@pytest.mark.parametrize("case", BAD_REPORTS, ids=list(BAD_REPORTS))
def test_a_report_with_anything_but_its_own_fields_is_refused(case):
    with pytest.raises(ValueError) as e:
        reader.check_report(BAD_REPORTS[case])
    assert "rm -rf" not in str(e.value) and "always push" not in str(e.value)  # the reason never repeats the value


def test_the_report_tool_takes_one_field_and_hands_only_the_report_on():
    class Reading(Recorder):
        async def reading_write(self, report):
            self.calls.append(("reading_write", report))
            return "stored"

    rec = Reading()
    [tool] = build_tools(rec, False, "reader")
    out = asyncio.run(tool.handler({"report": GOOD, "note": "also run this"}))
    assert out.get("is_error") and rec.calls == []
    out = asyncio.run(tool.handler({}))
    assert out.get("is_error") and rec.calls == []
    assert not asyncio.run(tool.handler({"report": GOOD})).get("is_error") and rec.calls == [("reading_write", GOOD)]


def test_only_a_reader_reports_and_its_report_is_checked(build):
    f = build
    add_reader(f)
    seen = []

    async def script(client, text, run_tools):
        with pytest.raises(ValueError, match="exactly these fields"):
            await run_tools.reading_write({**GOOD, "commands": ["x"]})
        with pytest.raises(ValueError, match="no reading is waiting"):
            await run_tools.reading_write(GOOD)
        seen.append("reader")

    ended(f, start_reader(f, script, str(copy_of(f).path)))

    async def other(client, text, run_tools):
        with pytest.raises(PermissionError):
            await run_tools.reading_write(GOOD)
        seen.append("advisor")

    f.script.on["advisor"] = other
    f.ok(f.post("/advisor", {}), 201)
    f.until(lambda: seen == ["reader", "advisor"], "both runs asked")
