"""Test setup for the project flow: the real app with a fake SDK client, and scripted agents.

A scripted agent is a function `fn(client, text, tools)`. It is picked by the role named in the system
prompt ("You are the analyst on this project"). `tools` is the moshpit tools object of the run, so a
script calls `await tools.brief_update(...)` like the model would call the MCP tool. Discovery prompts start
with "Discovery for project", challenge prompts with "Challenge round", the lead's with a digest.
"""

import json
import os
import re
import shutil
import sqlite3
import stat
import struct
import zlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit.flow import render
from moshpit.runs import manager as manager_mod
from moshpit.runs.manager import RunManager
from moshpit.template import write_template
from tests import command_store
from tests.conftest import init_repo, run_git
from tests.fakes import FakeSDK, init_msg, result_msg, text_msg
from tests.run_env import OkAdapter
from tests.waiting import until

CHECK_PY = "import add\nassert add.add(1, 2) == 3\nprint('ok')\n"
GOOD_ADD = "def add(a, b):\n    return a + b\n"
BAD_ADD = "def add(a, b):\n    return a - b\n"


PLAN = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "Add function", "spec": "Context: a toy.\n\n1. add(1, 2) returns 3.\n2. add(0, 0) returns 0.",
     "tasks": [{"title": "Implement add()", "owns": ["add.py"], "description": "Write add.py.", "role": "backend-dev"}]},
]}]}


def tools_of(client):
    return client.options.mcp_servers["moshpit"]["tools"]


def role_of(client) -> str:
    m = re.search(r"You are the (.+?) on this project", client.options.system_prompt["append"])
    name = m.group(1).replace(" ", "-") if m else "?"
    return {"backend-developer": "backend-dev", "frontend-developer": "frontend-dev", "source-fetcher": "fetcher", "business-advisor": "advisor"}.get(name, name)


class Script:
    """Fake agents. Set `script.on['analyst'] = fn`. Every call is kept in `script.calls`."""

    def __init__(self, sdk: FakeSDK):
        self.on: dict = {}
        self.calls: list[tuple] = []
        sdk.behavior = self.behavior

    async def behavior(self, client, text):
        yield init_msg()
        role = role_of(client)
        self.calls.append((role, text))
        fn = self.on.get(role)
        if fn:
            await fn(client, text, tools_of(client))
        yield text_msg(f"{role} here")
        yield result_msg()


def commit_in(path, files: dict[str, str], message="work"):
    for name, body in files.items():
        (Path(path) / name).write_text(body)
    run_git(path, "add", ".")
    run_git(path, "commit", "-q", "-m", message)


def main_counts_as_checked(f, approval_id: str) -> None:
    """Store that the merge check of this card passed on what main is now. A conflict with that main is then found by
    the merge itself, and not by a second merge check."""
    from moshpit.flow import merge
    from moshpit.gates import approvals

    with f.c.app.state.flow.conn() as c:
        merge.record_checked(c, "demo", approvals.get(c, "demo", approval_id), run_git(f.repo, "rev-parse", "main").strip())
        c.commit()


def builder(files: dict[str, str]):
    """A builder that writes files in its worktree, commits and reports done."""
    async def fn(client, text, tools):
        if text.startswith("Task"):
            commit_in(client.options.cwd, files)
            await tools.done("implemented", [])
    return fn


async def noop(client, text, tools):
    return None


def make_project(repo: Path, eval_command: str | None = None, test_command: str = "python3 check.py",
                 acceptance: bool = False, acceptance_command: str | None = None) -> None:
    """The default template plus a test command, a check script and (optionally) an eval for the agentic engineer.
    the acceptance flow is off here unless asked for, so the older flow tests stay focused."""
    write_template(repo, "Demo", "demo")
    p = repo / ".moshpit" / "project.yaml"
    extra = "" if acceptance else "acceptance: false\n"
    if acceptance_command:
        extra += f"acceptance_command: {json.dumps(acceptance_command)}\n"
    p.write_text(p.read_text() + f"test_command: {test_command}\n" + extra)
    if eval_command:
        r = repo / ".moshpit" / "roles" / "agentic-engineer.md"
        r.write_text(r.read_text().replace("mcp_servers: []", f"mcp_servers: []\neval_command: {eval_command}", 1))
    (repo / "check.py").write_text(CHECK_PY)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "toy project")


class AcceptingClient(TestClient):
    """Creating a project also accepts the commands of its files, as an operator would before the work starts."""

    def post(self, url, **kw):
        r = super().post(url, **kw)
        if url == "/v1/projects" and r.status_code == 201:
            with self.app.state.flow.conn() as c:
                command_store.accept(c, r.json()["id"])
        return r


class Flow:
    """HTTP helpers on top of a TestClient."""

    def __init__(self, c: TestClient, sdk: FakeSDK, script: Script, repo: Path):
        self.c, self.sdk, self.script, self.repo = c, sdk, script, repo
        self.p = "/v1/projects/demo"

    def get(self, path, **kw):
        return self.c.get(self.p + path, **kw)

    def post(self, path, json=None, **kw):
        return self.c.post(self.p + path, json=json, **kw)

    def ok(self, r, status=None):
        assert r.status_code == (status or r.status_code) and r.status_code < 300, r.text
        return r.json()

    def until(self, cond, what="condition", wait_s=None):
        """Poll until cond() is truthy (see tests/waiting.py)."""
        return until(cond, what, wait_s)

    def phase(self):
        return {x["id"]: x["status"] for x in self.get("").json()["phases"]}

    def approvals(self, gate=None, status="open"):
        items = self.get("/approvals", params={"status": status}).json()["items"]
        return [a for a in items if gate in (None, a["gate"])]

    def decide(self, approval_id, outcome="approve", **kw):
        if outcome == "approve" and "seen" not in kw:  # as the Discovery page: sign the text it shows
            if self.get(f"/approvals/{approval_id}").json().get("payload", {}).get("phase_id") == "discovery":
                kw["seen"] = self.get("/discovery").json()["fingerprint"]
        return self.post(f"/approvals/{approval_id}/decide", {"outcome": outcome, **kw})

    def task(self, tid):
        return next(t for t in self.get("/tasks").json()["items"] if t["id"] == tid)

    def run_idle(self, run_id):
        r = self.get(f"/runs/{run_id}").json()
        return r["status"] != "running" or r["state"] in ("waiting",) or any(e["kind"] == "turn_end" for e in r["events"])

    def sql(self, query, *args):
        with self.c.app.state.flow.conn() as c:
            return [dict(r) for r in c.execute(query, args)]

    def git(self, *args):
        return run_git(self.repo, *args)

    def design_saved(self):
        """The designer's first screen is saved and its commit has ended: the audit row comes after `git commit`
        returns. The commit shows in `git log` earlier, while git still holds the index lock."""
        self.until(lambda: self.sql("SELECT 1 FROM audit_event WHERE action = 'wrote mockup' AND object_id LIKE 'v1/%'"),
                   "v1 saved")

    # flow steps, each leaves the project at the start of the next phase ---------------------------

    def sign_discovery(self):
        """Discovery with scripted agents: both write their documents, challenge, the lead gives a verdict, sign."""
        self.script.on.setdefault("analyst", _analyst_script)
        self.script.on.setdefault("architect", _architect_script)
        self.script.on.setdefault("lead", _lead_script)
        self.ok(self.post("/discovery/messages", {"text": "A tiny add function."}), 202)
        self.until(lambda: self.get("/discovery").json()["stage"] == "ready", "discovery ready")
        a = self.ok(self.post("/discovery/sign"), 201)["approval"]
        self.ok(self.decide(a["id"]))
        assert self.phase()["design"] == "active"

    def approve_design(self):
        self.script.on["designer"] = _designer_script
        self.ok(self.post("/design/start"), 201)
        self.until(lambda: self.get("/design").json()["versions"], "design v1")
        self.until(lambda: self.get("/design").json()["versions"][0]["screens"], "screen saved")
        a = self.ok(self.post("/design/approve"), 201)["approval"]
        self.ok(self.decide(a["id"]))
        assert self.phase()["build"] == "active"

    def plan_and_approve_specs(self, plan=PLAN):
        async def planner(client, text, tools):
            await tools.plan_write(plan)
        self.script.on["planner"] = planner
        self.ok(self.post("/planning/start"), 201)
        ids = until(lambda: [a["id"] for a in self.approvals("spec")], "spec gates", observe=self.why_no_plan)
        for aid in ids:
            self.ok(self.decide(aid))
        return [t["id"] for t in self.get("/tasks").json()["items"]]

    def why_no_plan(self) -> dict:
        """For the timeout text: what became of the runs. A plan write that fails reaches only the run's events."""
        errors = self.sql("SELECT run_id, payload FROM run_event WHERE kind = 'error' ORDER BY rowid DESC LIMIT 2")
        return {"errors": [(e["run_id"], json.loads(e["payload"]).get("message", "")[:120]) for e in errors],
                "runs": [tuple(r.values()) for r in self.sql("SELECT id, status, exit_reason FROM run")],
                "queued": [r["run_id"] for r in self.c.app.state.runs.queued()]}

    def wait_task(self, tid, status):
        return self.until(lambda: (t := self.task(tid))["status"] == status and t, f"{tid} {status}")


BRIEF = {
    "goal": "Stated: an add function. Real goal: let developers sum two numbers without writing it again.",
    "metric": "Calls per week: 20 by month 3.", "owner": "Owner: Sam Example.",
    "users": "Developers.", "scope": "Phase 1: add(a, b) only.", "out_of_scope": "Subtraction, big numbers.",
    "acceptance": "1. add(1, 2) returns 3.", "requirements": "FR-01 add two ints.\nNFR-01 runs in under 1 ms.",
    "extras": "A CLI wrapper.",
    "prework": "- Repo access. owner: Sam Example, date: 2026-01-15",
}
ARCH = {
    "current_state": "Existing system check: nothing exists, greenfield. Python 3 only.",
    "decisions": "ADR-01: pure function. Alternative: class. Simpler.", "risks": "None open; assumption: ints only. Effect if false: floats need a new test.",
    "roadmap": "Phase 1: add().",
}
ESTIMATE = {"epics": [{"id": "E1", "title": "Core", "conditional": False, "tasks": [
    {"id": "E1-T1", "title": "Implement add", "role": "backend-dev", "hours": 8, "priority": "must",
     "input": "spec", "output": "add.py with tests", "refs": ["FR-01"], "blocker": None, "assumption": None}]}]}


async def _analyst_script(client, text, tools):
    if text.startswith("Discovery for project"):
        for k, v in BRIEF.items():
            await tools.brief_update(k, v, True)
        await tools.discovery_ready("brief done")
    elif text.startswith("Challenge round"):
        await tools.challenge_write("The architecture serves the goal.", "ok")


async def _architect_script(client, text, tools):
    if text.startswith("Discovery for project"):
        for k, v in ARCH.items():
            await tools.architecture_update(k, v, True)
        await tools.estimate_write(ESTIMATE)
        await tools.discovery_ready("architecture done")
    elif text.startswith("Challenge round"):
        await tools.challenge_write("The brief is testable.", "ok")


async def _lead_script(client, text, tools):
    if "Discovery verdict" in text:
        await tools.verdict_write(True, "Small and clear.", ["Floats later"])


MOCKUP = "<html><body style='font-family:sans-serif'><h1>Calculator</h1><button>Add</button></body></html>"


async def _designer_script(client, text, tools):
    if text.startswith("Design for project"):
        await tools.design_write("home", MOCKUP, "Home")


def _fake_render_png(repo: Path, folder, name: str, png_name: str, size=render.DESKTOP) -> None:
    """Same contract as render.render_png: a PNG of the asked size at `repo/folder/png_name`, an old one removed first."""
    png = Path(repo).joinpath(*folder) / png_name
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    png.parent.mkdir(parents=True, exist_ok=True)
    png.unlink(missing_ok=True)
    header = struct.pack(">IIBBBBB", size[0], size[1], 8, 2, 0, 0, 0)
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IEND", b""))


def make_api(tmp_path, repo, monkeypatch, *, eval_command=None, auto_review=True, auto_merge_request=False,
             dispatch_auto=False, acceptance=False, acceptance_command=None, existing_project=False,
             real_render=False, accept=True, **flow_kw):
    """Returns (TestClient context manager, Flow). Use `with` on the first.
    `existing_project`: tmp_path already holds the project (a copy of a template), so only the app is built.
    `accept`: the operator accepts the project's commands as soon as it is created.
    `real_render`: mockups are rendered by the installed Chrome. By default a fake writes the pictures: two browser
    starts per screen took longer than any wait on a loaded machine, in tests that are not about pictures."""
    if not real_render:
        monkeypatch.setattr(render, "render_png", _fake_render_png)
    monkeypatch.setattr(manager_mod, "build_server",
                        lambda tools, lead=False, role_id=None, done_only=False: {
                            "type": "sdk", "name": "moshpit", "tools": tools, "done_only": done_only})
    if not existing_project:
        make_project(repo, eval_command, acceptance=acceptance, acceptance_command=acceptance_command)
    app = create_app(tmp_path / "db" / "api.db")
    sdk = FakeSDK()
    # the app's own gate, as the server gives it to its runs: a lead's decision has the same effects as a person's
    app.state.runs = RunManager(app.state.db_path, app.state.bus, OkAdapter(sdk), app.state.gate_client,
                                tmp_path / "data", auth_check=False, idle_nudge=False)
    # and its lead hooks: a lead's crash reaches the lead agent (it starts no new one here: auto start is off), and the
    # lead learns of a run that ended or worked
    app.state.runs.lead_exit_hook = app.state.lead.on_lead_exit
    app.state.runs.lead_gone_hook = app.state.lead.escalate_run_ended
    app.state.runs.lead_worked_hook = app.state.lead.lead_worked
    app.state.flow.auto_review = auto_review
    app.state.flow.auto_merge_request = auto_merge_request  # tests ask for the merge themselves
    app.state.flow.feasibility_delay_s = 0.05
    app.state.flow.advisor_auto = False  # tests that need the advisor triggers turn them on
    for k, v in flow_kw.items():
        setattr(app.state.flow, k, v)
    app.state.runs.flow = app.state.flow
    if dispatch_auto:  # the dispatcher listens to the bus; no tick in tests
        app.state.flow.dispatcher.tick_s = 0
        app.router.on_startup.append(app.state.flow.dispatcher.start)
        app.router.on_shutdown.append(app.state.flow.dispatcher.stop)
    script = Script(sdk)
    client = (AcceptingClient if accept else TestClient)(app)
    return client, Flow(client, sdk, script, repo)


# Shared Build-state templates -------------------------------------------------------------------
# Many tests start from "project at Build" (project, template sync, discovery signed, design approved). Building
# that takes seconds, so it is built once per session in a template dir and each test gets its own copy.
# The template is never opened after the build: its files are made read-only and tests only see the copy.

PROJECT_KEYS = ("eval_command", "acceptance", "acceptance_command")
# make_api options the template is built with. They are part of the cache key, so a test that asks for other
# values gets a template built with those values, never a copy built for the defaults.
BUILD_DEFAULTS = {"auto_review": True, "dispatch_auto": False, "advisor_auto": False}
_NO_WRITE = ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)


def _read_only(root: Path) -> None:
    """Files and directories, so nothing can be added to or removed from the template either."""
    for p in root.rglob("*"):
        if not p.is_symlink():
            p.chmod(p.stat().st_mode & _NO_WRITE)
    root.chmod(root.stat().st_mode & _NO_WRITE)


def _writable_tree(root: Path) -> None:
    """Undo _read_only, so pytest can remove the tree."""
    for p in [root, *root.rglob("*")]:
        if not p.is_symlink():
            p.chmod(p.stat().st_mode | stat.S_IWUSR)


def _writable_copy(src, dst, *, follow_symlinks=True):
    out = shutil.copy2(src, dst, follow_symlinks=follow_symlinks)
    if not os.path.islink(out):
        os.chmod(out, os.stat(out).st_mode | stat.S_IWUSR)
    return out


def _copytree_writable(src: Path, dst: Path) -> None:
    """copytree copies directory modes last, so read-only template dirs would give read-only copies."""
    shutil.copytree(src, dst, copy_function=_writable_copy, symlinks=True)
    for d in [dst, *(p for p in dst.rglob("*") if p.is_dir() and not p.is_symlink())]:
        d.chmod(d.stat().st_mode | stat.S_IWUSR)


def _retarget_db(db_file: Path, old: str, new: str) -> None:
    """Replace the template path by the test's path in every text column of the copied database."""
    con = sqlite3.connect(db_file)
    try:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for t in tables:
            for col in [r[1] for r in con.execute(f'PRAGMA table_info("{t}")')]:
                con.execute(f'UPDATE "{t}" SET "{col}" = replace("{col}", ?, ?) WHERE typeof("{col}") = \'text\' AND instr("{col}", ?) > 0',
                            (old, new, old))
        con.commit()
    finally:
        con.close()


def _retarget_files(root: Path, old: str, new: str) -> None:
    """Same for small text files outside git objects (project config, state files)."""
    ob, nb = old.encode(), new.encode()
    for p in root.rglob("*"):
        if (not p.is_file() or p.is_symlink() or ".git" in p.parts or p.name.startswith("api.db")
                or p.stat().st_size > 1_000_000):
            continue
        data = p.read_bytes()
        if ob in data:
            p.write_bytes(data.replace(ob, nb))


class FlowTemplates:
    """Build-state templates, built on first use, one per project setting (eval command, acceptance) and per
    make_api option in BUILD_DEFAULTS (auto_review, dispatch_auto, advisor_auto). A template is built with
    exactly the options its key names; options a test does not pass take the make_api defaults, which are the
    values in BUILD_DEFAULTS. The options are in the key, not rejected, because tests do ask for other values.
    Any other make_api option is applied to the copy only and must not change what the build leaves on disk."""

    def __init__(self, base: Path):
        self.base = base
        self.dirs: dict[tuple, Path] = {}

    def get(self, **kw) -> Path:
        opts = {**dict.fromkeys(PROJECT_KEYS), **BUILD_DEFAULTS, **{k: v for k, v in kw.items() if k in PROJECT_KEYS or k in BUILD_DEFAULTS}}
        key = tuple(opts.values())
        if key not in self.dirs:
            root = self.base / f"t{len(self.dirs)}"
            root.mkdir()
            self._build(root, opts)
            _read_only(root)
            self.dirs[key] = root
        return self.dirs[key]

    def release(self) -> None:
        """Make the templates writable again so the temp dir can be removed."""
        for root in self.dirs.values():
            _writable_tree(root)

    @staticmethod
    def _build(root: Path, project_kw: dict) -> None:
        from moshpit.workers import claude

        repo = init_repo(root / "repo")
        with pytest.MonkeyPatch.context() as mp:  # the autouse fixtures of conftest are per test
            cfg = root / "no-user-config" / "config.yaml"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(f"fs:\n  roots: ['{root}']\n")
            mp.setenv("MOSHPIT_CONFIG", str(cfg))
            mp.setattr(claude, "sandbox_missing", lambda: [])
            client, f = make_api(root, repo, mp, **project_kw)
            with client:
                f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
                f.sign_discovery()
                f.approve_design()


def make_build_api(templates: FlowTemplates, tmp_path, repo, monkeypatch, **kw):
    """Like make_api, with the project already at Build (discovery signed, design approved), from a private
    copy of the shared template. Same result as `sign_discovery()` and `approve_design()` on a fresh project.
    The template is built with the same project settings and the same auto_review, dispatch_auto and
    advisor_auto as this call (make_api defaults when not passed), see FlowTemplates."""
    project_kw = {k: kw.pop(k) for k in PROJECT_KEYS if k in kw}
    tpl = templates.get(**project_kw, **{k: kw[k] for k in BUILD_DEFAULTS if k in kw})
    shutil.rmtree(repo)  # the `repo` fixture made an empty one
    for item in tpl.iterdir():
        if item.name == "no-user-config":
            continue
        dest = repo if item.name == "repo" else tmp_path / item.name  # the project's repo sits beside tmp_path
        if item.is_dir():
            _copytree_writable(item, dest)
        else:
            _writable_copy(item, dest)
    _retarget_db(tmp_path / "db" / "api.db", str(tpl / "repo"), str(repo))
    _retarget_db(tmp_path / "db" / "api.db", str(tpl), str(tmp_path))
    _retarget_files(tmp_path, str(tpl / "repo"), str(repo))
    _retarget_files(tmp_path, str(tpl), str(tmp_path))
    client, f = make_api(tmp_path, repo, monkeypatch, existing_project=True, **project_kw, **kw)
    # what the flow steps leave in the script
    f.script.on.setdefault("analyst", _analyst_script)
    f.script.on.setdefault("architect", _architect_script)
    f.script.on.setdefault("lead", _lead_script)
    f.script.on["designer"] = _designer_script
    return client, f
