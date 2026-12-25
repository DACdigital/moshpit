"""Every tool result and audit row that carries process output or exception text: no absolute path and no raw output.
All names are invented."""

import asyncio
import json
import subprocess
from functools import partial

import pytest

from moshpit import sandbox
from moshpit.flow import deps, design, mobilecheck, render
from moshpit.gates.errors import GateError
from moshpit.integrations import forge, review_post
from moshpit.privacy import agent_text, short_reason
from moshpit.runs.manager import RunError, _short_reason
from moshpit.sandbox import RunResult
from moshpit.template import write_template
from tests.flow_env import GOOD_ADD, builder, make_api
from tests.test_control_mcp import Mcp
from tests.raised_gates import approve_review
from tests.test_flow import manual  # noqa: F401  (fixture)
from tests.test_lead import Crew, env, lead_agent  # noqa: F401  (env is a fixture)
from tests.test_review_post import CHANGES, FakeForge, proj  # noqa: F401

LEAK = "/srv/My Data/alex/objects"


def clean(text: str) -> bool:
    return not any(part in text for part in ("My Data", "alex", "secret"))


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f


def details(f, action):
    return "\n".join(r["detail"] for r in f.sql("SELECT detail FROM audit_event WHERE action = ?", action))


def open_merge_gate(f, autonomy=None) -> str:
    """A merge approval of one checked task, in a repo where the merge then fails with git naming a path."""
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = f.plan_and_approve_specs()[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post(f"/tasks/{tid}/assign"), 201)
    f.wait_task(tid, "review")
    f.ok(f.post(f"/tasks/{tid}/checks/run"))
    approve_review(f, tid)
    if autonomy:
        with f.c.app.state.flow.conn() as c:
            c.execute("UPDATE project SET autonomy = ? WHERE id = 'demo'", (autonomy,))
            c.commit()
    approval = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["id"]
    (f.repo / ".git" / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (f.repo / ".git" / "objects" / "info" / "alternates").write_text(LEAK + "\n")
    (f.repo / ".git" / "index").write_bytes(b"garbage")
    return approval


def check_merge_failed(out: dict) -> None:
    merge = out["effects"]["merge"]
    assert merge["outcome"] == "failed" and merge["code"] == "GIT_FAILED", merge
    assert merge["message"] == "git status failed", merge


def test_control_decide_gives_no_git_output_of_a_failed_merge(manual):  # noqa: F811
    approval = open_merge_gate(manual)
    manual.ok(manual.c.put(manual.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    check_merge_failed(Mcp(manual).ok("decide", project_id="demo", approval_id=approval, outcome="approve", reason="x"))


def test_lead_decide_gives_no_git_output_of_a_failed_merge(manual):  # noqa: F811
    approval = open_merge_gate(manual, autonomy="autonomous")
    gate = manual.c.app.state.gate_client
    check_merge_failed(manual.c.portal.call(partial(gate.decide, approval, "approve", "x", "A-01", project_id="demo")))


def test_control_discovery_post_gives_a_clean_reason_for_the_agent_that_did_not_start(flow, monkeypatch):
    mgr = flow.c.app.state.runs
    start, calls = mgr.start_phase_run, []

    async def second_fails(*a, **kw):
        calls.append(a)
        if len(calls) > 1:
            raise RunError(409, "WORKTREE_FAILED", f"git worktree add {LEAK} -b t failed: fatal: secret line")
        return await start(*a, **kw)

    monkeypatch.setattr(mgr, "start_phase_run", second_fails)
    out = Mcp(flow).ok("discovery_post", project_id="demo", text="hello", to="both")
    assert out["failed"] == {"architect": "git worktree add failed"}, out


def test_control_create_project_gives_clean_source_and_first_message_errors(flow, monkeypatch, tmp_path):
    def bad_source(*a, **kw):
        raise GateError(422, "SOURCE_UNREADABLE", f"cannot read {LEAK}/notes.txt")

    async def bad_start(*a, **kw):
        raise RunError(409, "WORKTREE_FAILED", f"setup command failed (2): {LEAK} secret line")

    monkeypatch.setattr(flow.c.app.state.flow, "add_source", bad_source)
    monkeypatch.setattr(flow.c.app.state.runs, "start_phase_run", bad_start)
    out = Mcp(flow).ok("create_project", name="Two", repo_path=str(tmp_path / "two"), create_repo=True,
                       first_message="build it", sources=[{"kind": "text", "ref": "n", "text": "x"}])
    assert out["sources"]["failed"][0]["message"] == "cannot read <path>", out
    assert out["first_message_error"]["message"] == "setup command failed (2)", out


def test_control_create_project_gives_no_line_of_a_sources_file_that_does_not_parse(flow, tmp_path):
    (tmp_path / "three").mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path / "three")], check=True)
    write_template(tmp_path / "three", "Three")  # a repo that already has its .moshpit files
    kinds = tmp_path / "three" / ".moshpit" / "discovery" / "sources.yaml"
    kinds.parent.mkdir(parents=True, exist_ok=True)
    kinds.write_text("kinds:\n  private secret line: [")  # no newline: the parser quotes this line
    out = Mcp(flow).ok("create_project", name="Three", repo_path=str(tmp_path / "three"),
                       sources=[{"kind": "text", "ref": "n", "text": "x"}])
    message = out["sources"]["failed"][0]["message"]
    assert message.startswith("sources.yaml does not parse") and clean(message), out


def test_a_failed_dependency_install_tells_the_agent_and_the_audit_one_clean_line(flow, monkeypatch):
    service = flow.c.app.state.flow
    told = []

    async def install(*a):
        return False, f"secret line\nerror: Permission denied: '{LEAK}/x'\n"

    async def deliver(pid, run_id, text):
        told.append(text)

    monkeypatch.setattr(deps, "install", install)
    monkeypatch.setattr(service.get_mgr(), "deliver", deliver)
    flow.c.portal.call(service.install_dependency, "demo", {"id": "AP-1", "run_id": "r1",
                                                    "payload": {"package": "httpx", "version": "0.27.2"}})
    row = details(flow, "dependency install failed")
    assert clean(told[0]) and "Permission denied: '<path>'" in told[0], told
    assert clean(row) and json.loads(row)["output"] == "error: Permission denied: '<path>'", row


# what `uv pip install -q` prints for a package it cannot find, wrapped as it wraps it
UV_NOT_FOUND = """  × No solution found when resolving dependencies:
  ╰─▶ Because nosuch-pkg-xyz was not found in the provided package locations
      and you require nosuch-pkg-xyz==9.9, we can conclude that your
      requirements are unsatisfiable.
"""
UV_REASON = ("× No solution found when resolving dependencies: ╰─▶ Because nosuch-pkg-xyz was not found in the provided "
             "package locations and you require nosuch-pkg-xyz==9.9, we can conclude that your requirements are "
             "unsatisfiable.")


# `uv` wraps its message at about 80 columns, also inside a path with spaces
UV_BROKEN_WHEEL = """  × Failed to read `broken @
  │ file:///srv/My%20Data/alex/broken-1.0-py3-none-any.whl`
  ├─▶ Failed to read metadata:
  │   `/srv/uploads of the whole team/My Data/alex/secret
  │   plans/broken-1.0-py3-none-any.whl`
  ├─▶ Failed to read from zip file
  ╰─▶ unable to locate the end of central directory record
"""
UV_WHEEL_REASON = ("× Failed to read `broken @ <path>` ├─▶ Failed to read metadata: `<path>` ├─▶ Failed to read from "
                   "zip file ╰─▶ unable to locate the end of central directory record")


@pytest.mark.parametrize("output, expected", [
    (UV_NOT_FOUND, UV_REASON),
    (UV_BROKEN_WHEEL, UV_WHEEL_REASON),
    ('error: cannot read the build settings file: "/srv/uploads/Client Alpha/secret\nplans/build settings.toml"',
     'error: cannot read the build settings file: "<path>"'),
    ("error: cannot read the build settings file: /srv/uploads/Client Alpha/secret\nplans/build settings.toml",
     "error: cannot read the build settings file: <path>"),
    ("error: cannot open /srv/My\nData/alex/x", "error: cannot open <path>"),
    ("error: bad token glpat-" + "a" * 20, "error: bad token <secret>"),
    ("error: bad key " + "Ab1" * 10, "error: bad key <secret>"),  # a key of no known shape
    ("error: Failed to fetch: `http://127.0.0.1:9/simple/?key=abc123`\n  Caused by: refused",
     "error: Failed to fetch: `http://127.0.0.1:9/simple/` Caused by: refused"),
    (f"warning: secret line\nerror: cannot open {LEAK}\n  caused by: denied", "error: cannot open <path> caused by: denied"),
    ("secret line\ndid not run: no network", "did not run: no network"),
    ("error: bad token ghp_" + "a" * 36, "error: bad token <secret>"),
    ("error: " + "word " * 200, ("error: " + "word " * 200)[:300]),
])
def test_a_failed_install_keeps_the_error_block(flow, monkeypatch, output, expected):
    service = flow.c.app.state.flow
    told = []

    async def install(*a):
        return False, output

    async def deliver(pid, run_id, text):
        told.append(text)

    monkeypatch.setattr(deps, "install", install)
    monkeypatch.setattr(service.get_mgr(), "deliver", deliver)
    flow.c.portal.call(service.install_dependency, "demo", {"id": "AP-1", "run_id": "r1",
                                                    "payload": {"package": "nosuch-pkg-xyz", "version": "9.9"}})
    assert json.loads(details(flow, "dependency install failed"))["output"] == expected
    assert f"the install failed: {expected.rstrip('. ')}. Tell the PO" in told[0], told


@pytest.mark.parametrize("result, expected", [
    (RunResult(1, "", f"Traceback\nsecret line\nOSError: cannot open {LEAK}/app.log\n"),
     "the mobile check script failed: OSError: cannot open <path>"),
])
def test_a_crashed_mobile_check_gives_one_clean_line(monkeypatch, tmp_path, result, expected):
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    monkeypatch.setattr(mobilecheck.sandbox, "run_project_command", lambda cmd, **kw: result)
    out = mobilecheck.run_project({"start": ["true"], "config": {"url": "http://127.0.0.1:{port}/"},
                                   "viewports": ["phone"]}, tmp_path)
    assert out["message"] == expected, out


def test_a_broken_page_check_gives_no_path_in_the_finding(monkeypatch, capsys):
    def broken(*a, **kw):
        raise OSError(f"cannot open {LEAK}/page")

    monkeypatch.setattr(mobilecheck, "check_pages", broken)
    assert mobilecheck.main(["http://127.0.0.1:1/"]) == 0
    detail = json.loads(capsys.readouterr().out)["findings"][0]["detail"]
    assert detail == "page did not load: OSError: cannot open <path>", detail


def test_a_failed_render_gives_no_path_in_the_tool_result_or_the_audit(flow, monkeypatch):
    def fail(*a, **kw):
        raise render.RenderError(f"Chrome said: cannot write {LEAK}/a.png")

    monkeypatch.setattr(render, "render_png", fail)
    service = flow.c.app.state.flow
    with service.conn() as c:
        c.execute("UPDATE project SET current_phase = 'design' WHERE id = 'demo'")  # screens are written only in Design
        c.commit()
        p = service.project(c, "demo")
        written = design.write_mockup(c, service.bus, p, "home", "<p>hi</p>", actor_type="agent", actor_id="a")
        again = design.rerender(c, service.bus, p, written["version"], actor_id="a")
    assert written["warning"] == "Chrome said: cannot write <path>", written
    assert again["errors"] == ["home: Chrome said: cannot write <path>"], again
    assert clean(details(flow, "rendered design"))


def test_the_review_post_audit_has_no_path(proj, tmp_path):  # noqa: F811
    class Boom(FakeForge):
        def post_review(self, pr, review, uid=None, done=None, on_comment=None):
            raise forge.ForgeError(f"gh api failed with ghp_{'a' * 36}: cannot read {LEAK}/x")

    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", Boom())
    detail = proj.execute("SELECT detail FROM audit_event WHERE action = 'review not posted'").fetchone()["detail"]
    assert clean(detail.replace("<secret>", "")) and "gh api failed" in detail, detail
    assert "ghp_" not in detail and "failed with <secret>" in detail, detail  # the site's own removal, not only the audit log's


def test_an_unparsable_handoff_setting_is_audited_without_a_line_of_the_file(env):  # noqa: F811
    env.mgr.data_dir.mkdir(parents=True, exist_ok=True)
    Crew(env)

    async def go():
        lead = lead_agent(env)
        await lead.ensure("demo")
        # broken only now: the run itself refuses to start on a file it cannot read
        (env.mgr.data_dir / "integrations.yaml").write_text("demo: a: secret line\n")  # the parser quotes this line
        await lead.tick()
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    rows = env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff skipped'")
    assert len(rows) == 1 and clean(rows[0]["detail"]) and "cannot be read" in rows[0]["detail"], rows


def test_a_sandbox_that_cannot_start_gives_one_clean_line(tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "bwrap"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\necho \"bwrap: cannot open '{LEAK}/x'\" >&2\necho 'secret line' >&2\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent))
    ok, why = sandbox.available()
    assert not ok and clean(why) and "bwrap: cannot open '<path>'" in why, why


@pytest.mark.parametrize("text, expected", [
    ("WorktreeError: git worktree add /srv/a b -b t failed: fatal: secret line", "WorktreeError: git worktree add failed"),
    ("setup command failed (2): secret line", "setup command failed (2)"),
])
def test_the_audit_reason_of_a_failed_start_has_no_git_or_setup_output(text, expected):
    assert _short_reason(text) == expected and short_reason(text) == expected


def test_a_git_command_with_a_very_long_path_keeps_no_output():
    text = f"git worktree add {'/' + 'd' * 3000} -b t failed: fatal: secret line"
    assert agent_text(text) == "git worktree add failed"


def test_a_long_run_of_spaces_after_a_path_is_read_in_linear_time():
    # Quadratic matching takes many minutes on this size, so the per-test timeout fails it without reading a clock.
    assert agent_text("/a" + " " * 400_000 + "x") == "<path>"
