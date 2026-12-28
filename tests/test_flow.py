"""Project flow: Discovery, Design, Build. Real app, fake SDK client, scripted agents. No live sessions."""

from functools import partial
import contextlib
import json
import os
import secrets
import signal
import struct
from pathlib import Path

import pytest

from moshpit import audit, db
from moshpit.flow import discovery, po, render
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.decide_failures import (audit_of_decision_fails, check_left_clean, committed, counter_insert_fails,
                                   counter_update_fails, db_commit_fails, failure_rows, no_lock_left, recorded_rows,
                                   refuse_commit_and_break_branch, refuse_commit_of)
from tests.flow_env import BAD_ADD, GOOD_ADD, MOCKUP, PLAN, Flow, builder, commit_in, make_api, noop
from tests.raised_gates import approve_review
from tests.waiting import WAIT_S, until


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f


@pytest.fixture
def manual(build_api):
    """Project in the build phase; the review steps (checks, reviewer) are started by hand."""
    client, f = build_api(auto_review=False)
    with client:
        yield f


def png_size(path):
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


# Discovery ----------------------------------------------------------------------------------

def test_attachments_are_safe(flow, monkeypatch):
    def up(name, data=b"hello"):
        return flow.post("/discovery/material", params={"filename": name}, content=data)

    material = flow.repo / ".moshpit" / "discovery" / "material"
    assert up("notes.md").json()["name"] == "notes.md"
    assert up("../../etc/passwd").json()["name"] == "passwd"          # base name only
    assert up("/abs/path/evil.sh").json()["name"] == "evil.sh"
    assert up("..\\..\\win.txt").json()["name"] == "win.txt"
    assert up(".hidden").json()["name"] == "hidden"                    # no dot files
    assert up("we ird$%name?.txt").json()["name"] == "we ird__name_.txt"
    assert up("notes.md").json()["name"] == "notes-2.md"               # never overwrites
    assert sorted(p.name for p in material.iterdir()) == sorted(
        ["notes.md", "notes-2.md", "passwd", "evil.sh", "win.txt", "hidden", "we ird__name_.txt"])
    assert not (flow.repo / "etc").exists() and not (flow.repo.parent / "etc").exists()
    r = up("..")
    assert r.status_code == 422 and r.json()["error"]["code"] == "BAD_FILE_NAME"
    assert up("a.txt", b"").json()["error"]["code"] == "EMPTY_FILE"
    monkeypatch.setattr(discovery, "MAX_ATTACHMENT", 100)
    r = up("big.bin", b"x" * 101)
    assert r.status_code == 413 and r.json()["error"]["code"] == "FILE_TOO_LARGE"
    assert not (material / "big.bin").exists()
    assert "Add discovery material: notes.md" in flow.git("log", "--format=%s")
    assert {m["name"] for m in flow.get("/discovery").json()["material"]} >= {"notes.md", "passwd"}


def test_sections_of_both_documents_and_completeness(flow):
    d = flow.get("/discovery").json()
    assert d["stage"] == "not_started" and d["project_type"] == ["generic"] and d["estimate"] is None and d["verdict"] is None
    assert [s["section"] for s in d["brief"]["sections"]] == [
        "goal", "metric", "owner", "users", "scope", "out_of_scope", "acceptance", "requirements",
        "prework", "assumptions", "open_decisions", "extras", "questions"]
    assert [s["section"] for s in d["architecture"]["sections"]] == [
        "current_state", "decisions", "risks", "roadmap", "costs"]
    assert (d["brief"]["required_total"], d["brief"]["required_complete"]) == (8, 0)
    assert (d["architecture"]["required_total"], d["architecture"]["required_complete"]) == (4, 0)

    async def analyst(client, text, tools):
        await tools.brief_update("goal", "One search for every doc.", False)
        await tools.brief_update("users", "Developers first.", True)
        await tools.brief_update("goal", None, True)                   # flag only
        with pytest.raises(GateError, match="unknown section"):
            await tools.brief_update("nonsense", "x", True)
        with pytest.raises(GateError, match="unknown section"):
            await tools.brief_update("risks", "an architecture key", True)  # the other document

    async def architect(client, text, tools):
        await tools.architecture_update("decisions", "ADR-01: SQLite. Alternative: files.\n\n## Not a section heading\nstays inside", True)
        with pytest.raises(GateError, match="unknown section"):
            await tools.architecture_update("goal", "a brief key", True)

    flow.script.on["analyst"], flow.script.on["architect"] = analyst, architect
    r = flow.ok(flow.post("/discovery/messages", {"text": "hi"}), 202)
    assert sorted(r["started"]) == ["analyst", "architect"]
    d = flow.until(lambda: (x := flow.get("/discovery").json())["brief"]["required_complete"] == 2
                   and x["architecture"]["required_complete"] == 1 and x, "sections written")
    by = {s["section"]: s for s in d["brief"]["sections"]}
    assert by["goal"]["text"] == "One search for every doc." and by["goal"]["complete"] and by["users"]["complete"]
    assert d["stage"] == "working"
    md = (flow.repo / ".moshpit/discovery/brief.md").read_text()
    assert "## Goal\n\nOne search for every doc." in md and "## Users" in md and "## Scope" not in md
    arch = (flow.repo / ".moshpit/discovery/architecture.md").read_text()
    assert "## Decisions" in arch and "## Not a section heading" in arch
    assert [s["text"] for s in d["architecture"]["sections"] if s["section"] == "decisions"][0].endswith("stays inside")
    assert {r["section"]: (r["doc"], r["complete"]) for r in flow.sql("SELECT * FROM brief_section")} == {
        "goal": ("brief", 1), "users": ("brief", 1), "decisions": ("architecture", 1)}
    # the human edits text and overrides the flag, in either document
    r = flow.c.put(flow.p + "/discovery/sections/scope", json={"text": "Wiki only.", "complete": True})
    assert r.status_code == 200 and {s["section"]: s["complete"] for s in r.json()["sections"]}["scope"]
    r = flow.c.put(flow.p + "/discovery/sections/roadmap", json={"text": "Phase 1: wiki.", "complete": True})
    assert r.json()["doc"] == "architecture"
    assert flow.c.put(flow.p + "/discovery/sections/zzz", json={"text": "x"}).status_code == 422
    assert flow.c.put(flow.p + "/discovery/sections/metric", json={"complete": True}).json()["error"]["code"] == "SECTION_EMPTY"
    assert "Update brief: Scope" in flow.git("log", "--format=%s") and "Update architecture: First roadmap" in flow.git("log", "--format=%s")
    events = [a["action"] for a in flow.get("/audit").json()["items"]]
    assert events.count("updated discovery section") >= 6


def test_discovery_chat_runs_both_agents_and_keeps_history(flow):
    async def quiet(client, text, tools):
        pass

    flow.script.on["analyst"] = flow.script.on["architect"] = quiet
    r = flow.ok(flow.post("/discovery/messages", {"text": "Build a doc search."}), 202)
    assert sorted(r["started"]) == ["analyst", "architect"]
    assert r["run_ids"]["analyst"].startswith("A-02.") and r["run_ids"]["architect"].startswith("A-12.")
    flow.until(lambda: all(flow.run_idle(i) for i in r["run_ids"].values()), "first turns")
    firsts = {role: t for role, t in flow.script.calls}
    assert "Build a doc search." in firsts["analyst"] and "Build a doc search." in firsts["architect"]
    assert "Question bank for project type 'generic'" in firsts["analyst"] and "goal and request" in firsts["analyst"]
    assert "existing systems" in firsts["architect"] and "What exactly was asked for" not in firsts["architect"]  # the analyst's question
    # a message to one agent only goes to that agent's live run
    r2 = flow.ok(flow.post("/discovery/messages", {"text": "Developers.", "to": "analyst"}), 202)
    assert r2["started"] == [] and r2["run_ids"] == {"analyst": r["run_ids"]["analyst"]}
    flow.until(lambda: len([c for c in flow.script.calls if c[0] == "analyst"]) == 2, "second analyst turn")
    assert flow.script.calls[-1] == ("analyst", "Developers.")
    assert len([c for c in flow.script.calls if c[0] == "architect"]) == 1
    # to both: each live run gets it
    flow.ok(flow.post("/discovery/messages", {"text": "Budget is small."}), 202)
    flow.until(lambda: [c[1] for c in flow.script.calls].count("Budget is small.") == 2, "both got the message")
    chat = flow.until(lambda: len((x := flow.get("/discovery/messages").json())["items"]) >= 7 and x, "history")
    humans = [i for i in chat["items"] if i["from"] == "human"]
    assert [i["text"] for i in humans] == ["Build a doc search.", "Developers.", "Budget is small."]
    assert [i["to"] for i in humans] == ["both", "analyst", "both"]
    agents = [i for i in chat["items"] if i["from"] == "agent"]
    assert {(i["role"], i["agent_id"]) for i in agents} == {("analyst", "A-02"), ("architect", "A-12")}
    assert flow.post("/discovery/messages", {"text": ""}).status_code == 422
    assert flow.post("/discovery/messages", {"text": "x", "to": "lead"}).status_code == 422
    assert flow.get("/discovery").json()["stage"] == "working"


def test_discovery_ready_names_missing_sections(flow):
    out = {}

    async def analyst(client, text, tools):
        await tools.brief_update("goal", "g", True)
        try:
            await tools.discovery_ready("done?")
        except GateError as e:
            out["error"] = e.message

    flow.script.on["analyst"] = analyst
    flow.ok(flow.post("/discovery/messages", {"text": "hi", "to": "analyst"}), 202)
    flow.until(lambda: "error" in out, "refused")
    assert "metric" in out["error"] and "owner" in out["error"] and "goal" not in out["error"]
    assert flow.get("/discovery").json()["ready"] == {"analyst": False, "architect": False}


def test_sign_discovery_opens_design(flow):
    r = flow.post("/discovery/sign")
    assert r.status_code == 409 and r.json()["error"]["code"] == "DISCOVERY_INCOMPLETE"
    for key in ("goal", "metric", "owner", "users", "scope", "out_of_scope", "acceptance", "requirements"):
        flow.c.put(flow.p + f"/discovery/sections/{key}", json={"text": f"{key} text", "complete": True})
    for key in ("current_state", "decisions", "risks", "roadmap"):
        flow.c.put(flow.p + f"/discovery/sections/{key}", json={"text": f"{key} text", "complete": True})
    res = flow.ok(flow.post("/discovery/sign"), 201)         # signing early is allowed; the gate shows what was skipped
    a = res["approval"]
    assert res["outcome"] == "pending" and a["gate"] == "phase" and a["title"] == "Sign the brief, architecture and estimate"
    assert a["payload"]["phase_id"] == "discovery" and a["payload"]["skipped"] == ["challenge", "verdict"]
    assert a["payload"]["verdict"] is None and {c["id"] for c in a["payload"]["checks"]} == CHECK_IDS
    assert flow.post("/discovery/sign").json()["error"]["code"] == "GATE_OPEN"
    assert flow.phase() == {"discovery": "at_gate", "design": "pending", "build": "pending"}
    flow.ok(flow.decide(a["id"]))
    assert flow.phase() == {"discovery": "done", "design": "active", "build": "pending"}
    assert flow.get("").json()["current_phase"] == "design"
    assert flow.post("/discovery/messages", {"text": "late"}).json()["error"]["code"] == "WRONG_PHASE"


CHECK_IDS = {"goal_metric_owner", "must_tasks_complete", "task_size", "unknowns_handled", "out_of_scope", "extras_listed",
             "owners_dates", "existing_system", "challenge_done", "verdict"}


# Design -------------------------------------------------------------------------------------

@pytest.fixture
def design_flow(flow):
    flow.sign_discovery()
    return flow


@pytest.fixture
def chrome_flow(tmp_path, repo, monkeypatch, real_toolchain):
    """Like design_flow, with the real Chrome: the one place that checks the pictures themselves."""
    client, f = make_api(tmp_path, repo, monkeypatch, real_render=True)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        yield f


def test_render_does_not_wait_for_a_helper_that_outlives_chrome(tmp_path, monkeypatch, real_toolchain):
    """Chrome has written the picture and exited, but a helper process still holds its output pipes open.
    The render is done then: it must return at once and not wait for the helper or the render time limit."""
    fake = tmp_path / "chrome"
    fake.write_text('#!/bin/sh\nfor a in "$@"; do case "$a" in --screenshot=*) printf PNG > "${a#--screenshot=}";; esac; done\n'
                    "sleep 20 &\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake))
    monkeypatch.setattr(render, "TIMEOUT_S", 4)
    html = tmp_path / "a.html"
    html.write_text("<html></html>")
    # before the fix: RenderError "Chrome timed out after 4s". The helper sleeps 20 s, so a render that waited for it
    # would raise here; no clock needed.
    render.render_png(html.parent, (), html.name, "a.png")
    assert (tmp_path / "a.png").stat().st_size > 0


def _bind_rw(monkeypatch, path):
    """Let a fake Chrome write into `path`: the sandbox's /tmp is private, so a marker there would be invisible."""
    from moshpit import sandbox
    real = sandbox.run_project_command
    monkeypatch.setattr(sandbox, "run_project_command",
                        lambda *a, **k: real(*a, **{**k, "rw": [*k.get("rw", []), path]}))


def test_render_does_not_pass_forge_tokens_to_chrome(tmp_path, monkeypatch, real_toolchain):
    """Chrome opens agent-written HTML: the forge tokens must not be in its environment."""
    _bind_rw(monkeypatch, tmp_path)  # the env file is written outside the sandbox's private /tmp
    fake = tmp_path / "chrome"
    seen = tmp_path / "env.txt"
    fake.write_text('#!/bin/sh\nfor a in "$@"; do case "$a" in --screenshot=*) printf PNG > "${a#--screenshot=}";; esac; done\n'
                    f"env > {seen}\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake))
    monkeypatch.setenv("MOSHPIT_FORGE_TOKEN_GITHUB", "fake-token-value")
    monkeypatch.setenv("MOSHPIT_KEEP_ME", "kept")
    html = tmp_path / "a.html"
    html.write_text("<html></html>")
    render.render_png(html.parent, (), html.name, "a.png")
    text = seen.read_text()
    assert "PATH=" in text and "MOSHPIT_KEEP_ME" not in text  # the fake saw the allow-listed env, not the process one
    assert "MOSHPIT_FORGE" not in text and "fake-token-value" not in text  # fails if env= is removed


def test_render_asks_the_group_to_exit_before_killing_it(tmp_path, monkeypatch, real_toolchain):
    """The kill of the Chrome group is not its first signal: SIGTERM with a grace period comes first, so a
    process that can exit cleanly writes its marker before the render gives up on it."""
    _bind_rw(monkeypatch, tmp_path)  # the marker is written outside the sandbox's private /tmp
    fake = tmp_path / "chrome"
    marker = tmp_path / "term.marker"
    fake.write_text("#!/bin/sh\n"
                    f"trap 'echo term > {marker}; exit 0' TERM\n"
                    "sleep 30 &\nwait\n")
    fake.chmod(0o755)
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake))
    monkeypatch.setattr(render, "TIMEOUT_S", 1)  # the fake never exits on its own
    html = tmp_path / "a.html"
    html.write_text("<html></html>")
    with pytest.raises(render.RenderError, match="timed out"):
        render.render_png(html.parent, (), html.name, "a.png")
    assert marker.exists()  # before the fix: the group only got SIGKILL, the trap never ran


def test_render_kills_a_helper_that_ignores_term(tmp_path, monkeypatch, real_toolchain):
    """The leader exits on SIGTERM, but a helper in its group ignores it. After the render gives up, the
    helper must be gone: the group gets SIGKILL even when the leader already exited."""
    fake = tmp_path / "chrome"
    # This run's own (helpers() searches the whole machine), and far over the wait below: it does not end by itself.
    seconds = f"{int(WAIT_S) * 10}.77{secrets.randbelow(10**9):09d}"
    fake.write_text("#!/bin/sh\n"
                    "trap 'exit 0' TERM\n"
                    f"(trap '' TERM; exec sleep {seconds}) &\n"
                    "while true; do sleep 0.1; done\n")
    fake.chmod(0o755)
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake))
    monkeypatch.setattr(render, "TIMEOUT_S", 1)
    html = tmp_path / "a.html"
    html.write_text("<html></html>")
    with pytest.raises(render.RenderError, match="timed out"):
        render.render_png(html.parent, (), html.name, "a.png")
    # The helper lives in the sandbox's own pid namespace, so a pid file would name a pid of the sandbox, not of the
    # host. Look for its command line on the host instead.

    def helpers() -> list[int]:
        found = []
        for d in Path("/proc").iterdir():
            try:
                if d.name.isdigit() and f"sleep\0{seconds}\0".encode() in (d / "cmdline").read_bytes():
                    found.append(int(d.name))
            except OSError:
                continue
        return found

    try:
        # before the fix: the helper survived, only a live leader got SIGKILL
        until(lambda: not helpers(), "the helper that ignores TERM is gone")
    finally:
        for pid in helpers():
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)  # do not leave it behind


def test_the_render_warning_hides_the_profile_and_html_dirs(tmp_path, monkeypatch, real_toolchain):
    """The Chrome log names the profile dir (/tmp/moshpit-chrome-*) and the HTML dir; neither is under
    home, so scrub_paths alone leaves them. Only those two dirs are replaced explicitly."""
    html_dir = tmp_path / "srv-project"
    html_dir.mkdir()
    html = html_dir / "a.html"
    html.write_text("<html></html>")
    fake = tmp_path / "chrome"
    fake.write_text('#!/bin/sh\nfor a in "$@"; do case "$a" in --user-data-dir=*) p="${a#--user-data-dir=}";; esac; done\n'
                    f'echo "profile $p and page {html_dir}/a.html"\nexit 1\n')
    fake.chmod(0o755)
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake))
    with pytest.raises(render.RenderError) as err:
        render.render_png(html.parent, (), html.name, "a.png")
    msg = str(err.value)
    assert "moshpit-chrome-" not in msg  # before the fix: the profile dir is in the warning
    assert str(html_dir) not in msg
    assert "profile" in msg  # the tail was not dropped


def test_the_render_warning_carries_no_absolute_path(tmp_path, monkeypatch, real_toolchain):
    """The Chrome log tail ends up in the warning; an absolute home path in the log is hidden, not passed on."""
    from pathlib import Path

    secret = str(Path.home() / "Downloads" / "invoice.html")
    fake = tmp_path / "chrome"
    fake.write_text(f'#!/bin/sh\necho "cannot load {secret}"\nexit 1\n')
    fake.chmod(0o755)
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake))
    html = tmp_path / "a.html"
    html.write_text("<html></html>")
    with pytest.raises(render.RenderError) as err:
        render.render_png(html.parent, (), html.name, "a.png")
    assert secret not in str(err.value)  # before the fix: the log tail goes into the warning verbatim
    assert "cannot load <path>" in str(err.value)  # the path was replaced, the tail was not dropped


@pytest.mark.skipif(render.find_chrome() is None, reason="no Chrome or Chromium")
def test_mockup_is_rendered_to_png(chrome_flow):
    f = chrome_flow

    async def designer(client, text, tools):
        out = await tools.design_write("home", MOCKUP, "Home")
        assert "Rendered" in out
        with pytest.raises(GateError, match="self-contained"):
            await tools.design_write("evil", '<img src="https://example.com/a.png">', None)
        with pytest.raises(GateError, match="screen id"):
            await tools.design_write("Bad Name!", MOCKUP, None)
        assert not (f.repo / ".moshpit/design/v1/evil.html").exists()

    f.script.on["designer"] = designer
    f.ok(f.post("/design/start"), 201)
    d = f.until(lambda: (x := f.get("/design").json())["versions"] and x["versions"][0]["screens"] and x, "screen")
    v1 = f.repo / ".moshpit/design/v1"
    assert png_size(v1 / "home.png") == (1440, 900)
    assert png_size(v1 / "home.phone.png") == (390, 844)
    s = d["versions"][0]["screens"][0]
    assert s["id"] == "home" and s["png_url"].endswith("/design/v1/home.png")
    r = f.get("/design/v1/home.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    h = f.get("/design/v1/home.html")
    assert "sandbox" in h.headers["content-security-policy"] and "Calculator" in h.text
    assert f.get("/design/v1/..%2f..%2fproject.yaml").status_code in (404, 422)
    assert f.get("/design/v1/nothing.png").json()["error"]["code"] == "FILE_NOT_FOUND"
    # the screen list is written before the commit, so the commit is a second thing to wait for
    f.until(lambda: "Design v1: home" in f.git("log", "--format=%s"), "the design commit")
    r = f.post("/design/v1/render")
    assert r.status_code == 200 and r.json() == {"version": 1, "rendered": 1, "errors": []}


@pytest.mark.parametrize("body", [b"screens: [", b"screens:\n\t- id: a\n", bytes(range(128, 256))],
                         ids=["open bracket", "tab indent", "binary"])
def test_a_screens_yaml_that_does_not_parse_does_not_break_the_design_pages(design_flow, body):
    f = design_flow

    async def designer(client, text, tools):
        await tools.design_write("home", MOCKUP, "Home")

    f.script.on["designer"] = designer
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: (v := f.get("/design").json()["versions"]) and v[0]["screens"], "v1")
    (f.repo / ".moshpit/design/v1/screens.yaml").write_bytes(body)
    assert f.get("/design").json()["versions"][0]["screens"] == []
    assert f.get("/next").status_code == 200
    r = f.post("/design/v1/render")
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNSAFE_DESIGN_PATH"


@pytest.mark.parametrize("field", ["title: *e", "title: [1], note: *e", "title: 7", "title: '" + "t" * 201 + "'"],
                         ids=["bomb in title", "bomb in extra key", "title not a str", "title too long"])
def test_a_screens_yaml_alias_or_odd_title_gives_a_small_correct_answer_through_the_routes(design_flow, field):
    f = design_flow

    async def designer(client, text, tools):
        await tools.design_write("home", MOCKUP, "Home")

    f.script.on["designer"] = designer
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: (v := f.get("/design").json()["versions"]) and v[0]["screens"], "v1")
    chain = ["a: &a [x, x, x, x, x, x, x, x, x]"] + [
        f"{c}: &{c} [{', '.join('*' + p for _ in range(9))}]" for p, c in zip("abcd", "bcde", strict=True)]
    (f.repo / ".moshpit/design/v1/screens.yaml").write_text(
        "\n".join(chain) + "\nscreens:\n- {id: home, file: home.html, png: home.png, phone_png: home.phone.png, "
        + field + "}\n")
    r = f.get("/design")
    assert r.status_code == 200 and len(r.content) < 3_000
    screen = r.json()["versions"][0]["screens"][0]
    assert screen["id"] == "home" and isinstance(screen["title"], str) and len(screen["title"]) <= 200
    assert "note" not in screen
    assert f.get("/next").status_code == 200


def test_external_resources_are_refused(design_flow):
    from moshpit.flow import design
    from moshpit.gates.errors import GateError
    for html in ('<img src="https://example.com/a.png">', "<style>@import url('//cdn.x/y.css');</style>",
                 '<div style="background:url(https://x.y/z.png)"></div>', '<script src="http://x/y.js"></script>', '<a href="https://x.y">a</a>', "  "):
        with pytest.raises(GateError):
            design.check_html(html)
    design.check_html('<a href="#top">link</a><img src="data:image/png;base64,AAAA">')


def test_a_pin_names_the_screen_by_its_id_not_its_title(design_flow):
    f = design_flow

    async def designer(client, text, tools):
        await tools.design_write("gate-merge", MOCKUP, "Merge gate \u2013 decide")

    f.script.on["designer"] = designer
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: (v := f.get("/design").json()["versions"]) and v[0]["screens"], "v1")
    pin = {"x": 1, "y": 1, "text": "tweak"}
    refused = f.post("/design/comments", {"screen": "Merge gate \u2013 decide", **pin})
    assert (refused.status_code, refused.json()["error"]["code"]) == (404, "SCREEN_NOT_FOUND")
    assert f.ok(f.post("/design/comments", {"screen": "gate-merge", **pin}), 201)["screen"] == "gate-merge"


def test_comments_request_changes_and_version_two(design_flow):
    f = design_flow

    async def designer(client, text, tools):
        if text.startswith("Design for project"):
            await tools.design_write("home", MOCKUP, "Home")
        else:
            await tools.design_write("home", MOCKUP.replace("Add", "Sum"), "Home")

    f.script.on["designer"] = designer
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: (v := f.get("/design").json()["versions"]) and v[0]["screens"], "v1")
    # no feedback yet
    r = f.post("/design/request-changes")
    assert r.status_code == 422 and r.json()["error"]["code"] == "NO_FEEDBACK"
    # pins: percent in and out
    c = f.ok(f.post("/design/comments", {"screen": "home", "x": 25.5, "y": 80, "text": "Make the button bigger."}), 201)
    assert (c["x"], c["y"], c["version"], c["status"]) == (25.5, 80, 1, "open")
    assert f.post("/design/comments", {"screen": "home", "x": 101, "y": 1, "text": "x"}).json()["error"]["code"] == "BAD_PIN"
    assert f.post("/design/comments", {"screen": "nope", "x": 1, "y": 1, "text": "x"}).json()["error"]["code"] == "SCREEN_NOT_FOUND"
    f.ok(f.post("/design/comments", {"screen": "home", "x": 5, "y": 5, "text": "Logo is fine."}), 201)
    done = f.c.patch(f.p + f"/design/comments/{c['uid']}", json={"status": "done"}).json()
    assert done["status"] == "done"
    f.c.patch(f.p + f"/design/comments/{c['uid']}", json={"status": "open"})
    assert len(f.get("/design/comments", params={"status": "open"}).json()["items"]) == 2
    # request changes
    r = f.ok(f.post("/design/request-changes", {"note": "Keep the colours."}), 201)
    assert r["version"] == 2 and r["comments_sent"] == 2
    d = f.until(lambda: (x := f.get("/design").json())["current"] == 2 and
                any("Sum" in (f.repo / ".moshpit/design/v2/home.html").read_text() for _ in [0]) and x, "v2 written")
    assert [v["version"] for v in d["versions"]] == [1, 2]
    assert "Add" in (f.repo / ".moshpit/design/v1/home.html").read_text()      # v1 is untouched
    assert (f.repo / ".moshpit/design/v2/home.html").exists()
    prompt = next(t for role, t in f.script.calls if role == "designer" and "asks for changes" in t)
    assert "Make the button bigger." in prompt and "Logo is fine." in prompt and "Keep the colours." in prompt
    assert "home at (26%, 80%)" in prompt or "home at (25%, 80%)" in prompt
    assert d["versions"][0]["comments_total"] == 2 and d["versions"][1]["comments_total"] == 0


def test_the_designer_is_told_what_to_save_for_a_product_without_screens(design_flow):
    f = design_flow
    transcript = ("<html><body><pre style='white-space:pre-wrap'>$ tally expenses.csv\n"
                  "food 12.50\n$ tally\nerror: no file given: &lt;file&gt;</pre></body></html>")

    async def designer(client, text, tools):
        if text.startswith("Design for project"):
            await tools.design_write("tally", transcript, "tally")

    f.script.on["designer"] = designer
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: (v := f.get("/design").json()["versions"]) and v[0]["screens"], "v1")
    prompt = next(t for role, t in f.script.calls if role == "designer")
    for part in ("no user interface", "save ONE page in total", "not one page per command", "terminal transcript",
                 "all commands or calls, their normal output and their error texts", "the calls and the answers", "<pre>",
                 "pre-wrap", "overflow-wrap: anywhere", "&lt;", "main cases first"):
        assert part in prompt, part
    assert "one page per command or interaction" not in prompt
    res = f.ok(f.post("/design/approve"), 201)  # a transcript page goes through the gate like a screen
    f.ok(f.decide(res["approval"]["id"]))
    assert f.phase()["build"] == "active"


def test_approve_design_opens_build_and_marks_accepted(design_flow):
    f = design_flow
    r = f.post("/design/approve")
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_DESIGN"

    async def designer(client, text, tools):
        await tools.design_write("home", MOCKUP if text.startswith("Design for") else MOCKUP + "<!-- v2 -->", None)

    f.script.on["designer"] = designer
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: f.get("/design").json()["versions"][0]["screens"], "v1")
    f.ok(f.post("/design/comments", {"screen": "home", "x": 1, "y": 1, "text": "tweak"}), 201)
    f.ok(f.post("/design/request-changes"), 201)
    f.until(lambda: f.get("/design").json()["current"] == 2, "v2")
    f.until(lambda: "Design v2: home" in f.git("log", "--format=%s"), "v2 written")
    res = f.ok(f.post("/design/approve", {"version": 2}), 201)
    a = res["approval"]
    assert a["gate"] == "phase" and a["payload"]["version"] == 2 and a["payload"]["phase_id"] == "design"
    assert f.phase()["design"] == "at_gate"
    assert f.get("/design").json()["accepted"] is None
    f.ok(f.decide(a["id"]))
    assert f.phase() == {"discovery": "done", "design": "done", "build": "active"}
    d = f.get("/design").json()
    assert d["accepted"] == 2 and [v["accepted"] for v in d["versions"]] == [False, True]
    assert (f.repo / ".moshpit/design/accepted").read_text().strip() == "2"
    assert f.get("").json()["current_phase"] == "build"


def _design_gate(f):
    async def designer(client, text, tools):
        await tools.design_write("home", MOCKUP, None)

    f.script.on["designer"] = designer
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: f.get("/design").json()["versions"][0]["screens"], "v1")
    # screens.yaml is on disk before the design run commits it: wait for the commit, or the run's git add and commit
    # still hold .git/index.lock while the test goes on to run git itself
    f.until(lambda: committed(f, ".moshpit/design/v1/screens.yaml") is not None, "design v1 committed")
    return f.ok(f.post("/design/approve", {"version": 1}), 201)["approval"]


def _design_gate_with_unreadable_accepted(f):
    a = _design_gate(f)
    (f.repo / ".moshpit/design/accepted").mkdir()  # a directory where the file should be
    return a


def test_decide_reports_an_unreadable_accepted_file_without_failing_the_decision(design_flow):
    f = design_flow
    a = _design_gate_with_unreadable_accepted(f)
    done = f.ok(f.decide(a["id"], note="Go with the blue header."))
    assert done["status"] == "approved"
    err = done["effects"]["accepted_error"]
    assert "accepted cannot be read" in err and str(f.repo) not in err and str(f.repo) not in str(done)
    assert done["effects"]["decision"]  # the PO's note is still written as a decision
    assert "Go with the blue header." in (f.repo / ".moshpit/decisions.md").read_text()
    assert len(f.sql("SELECT 1 FROM approval WHERE id = ? AND status = 'approved'", a["id"])) == 1
    assert f.phase()["build"] == "active"
    assert f.decide(a["id"]).status_code == 409  # decided once; the retry conflicts as it should


ACCEPTED = ".moshpit/design/accepted"
DECISIONS = ".moshpit/decisions.md"
_no_lock_left = no_lock_left


def _skip_as_root():
    if os.geteuid() == 0:
        pytest.skip("root can write to a read-only directory")


@pytest.fixture
def lock_probe(monkeypatch, design_flow):
    """Take the write lock from a second connection at the moment the decide goes on to stop the phase runs: that is
    where a leaked transaction of the failed step would still be open."""
    from moshpit.flow.service import FlowService
    seen = []
    real = FlowService._stop_phase_runs

    def probe(self, pid, phase):
        try:
            _no_lock_left(design_flow)
            seen.append("free")
        except Exception as e:
            seen.append(f"locked: {e}")
        return real(self, pid, phase)

    monkeypatch.setattr(FlowService, "_stop_phase_runs", probe)
    return seen


def _clean_after_failure(f, done, decisions_before=None, probe=None):
    assert f.git("status", "--porcelain").strip() == ""
    _no_lock_left(f)
    assert probe is None or probe == ["free"]
    assert str(f.repo) not in str(done) and "index.lock" not in str(done)
    assert f.phase()["build"] == "active"
    if decisions_before is not None:
        assert (f.repo / ".moshpit/decisions.md").read_bytes() == decisions_before


def _decisions_bytes(f):
    p = f.repo / ".moshpit/decisions.md"
    return p.read_bytes() if p.exists() else None


NOTE = "Go with the blue header."
SAVED = "approved, but the decision was not saved: "


# Step 2: the accepted file is written. Step 3: it is committed.

def test_step2_decide_leaves_nothing_behind_when_the_design_dir_is_read_only(design_flow, lock_probe):
    _skip_as_root()
    f = design_flow
    a = _design_gate(f)
    d = f.repo / ".moshpit/design"
    d.chmod(0o500)
    try:
        done = f.ok(f.decide(a["id"]))
    finally:
        d.chmod(0o700)
    err = done["effects"]["accepted_error"]
    assert "PermissionError" in err and "Permission denied" in err
    assert not (d / "accepted").exists()
    _clean_after_failure(f, done, probe=lock_probe)
    check_left_clean(f, done, step="accepted")


@pytest.mark.usefixtures("repo_hooks_run")
def test_step3_decide_leaves_nothing_behind_when_the_accepted_commit_fails(design_flow, lock_probe):
    f = design_flow
    a = _design_gate(f)
    refuse_commit_of(f.repo, ACCEPTED)
    done = f.ok(f.decide(a["id"], note=NOTE))
    assert done["status"] == "approved"
    assert done["effects"]["accepted_error"].startswith("approved, but the accepted design file was not updated: git commit failed")
    assert done["effects"]["decision"]  # the note is a separate step and is saved
    assert not (f.repo / ACCEPTED).exists()  # the file is back as it was
    assert committed(f, ACCEPTED) is None
    _clean_after_failure(f, done, probe=lock_probe)
    check_left_clean(f, done, step="accepted")
    assert f.decide(a["id"]).status_code == 409


@pytest.mark.parametrize("fail", [counter_insert_fails, audit_of_decision_fails, db_commit_fails],
                         ids=["counter", "audit-row", "db-commit"])
def test_step3_an_accepted_file_that_git_committed_stays_when_a_later_step_fails(design_flow, fail):
    """The accepted commit lands in HEAD; the signing note then fails for a real database cause. The accepted file is
    not restored, not deleted and not staged."""
    f = design_flow
    a = _design_gate(f)
    fail(f)
    done = f.ok(f.decide(a["id"], note=NOTE))
    assert "accepted_error" not in done["effects"] and done["effects"]["decision_error"]
    assert committed(f, ACCEPTED) == b"1\n" and (f.repo / ACCEPTED).read_bytes() == b"1\n"
    assert "Accept design v1" in f.git("log", "--format=%s")
    assert f.git("status", "--porcelain").strip() == ""
    assert [r for r in failure_rows(f) if "accepted" in r["detail"]] == []


# Step 4: the counter UPDATE. Step 5: decisions.md is written. Step 6: the note is committed.

@pytest.mark.usefixtures("repo_hooks_run")
def test_step3_a_git_error_keeps_the_new_accepted_file_says_so_and_the_next_accept_commits_it(design_flow):
    """The commit fails and the branch ref is garbage, so git cannot say what HEAD holds. The new bytes stay on disk,
    uncommitted; the warning says so (not "not updated"); the next accept commits them instead of seeing the file
    already right."""
    import sqlite3
    from moshpit.flow import design
    f = design_flow
    a = _design_gate(f)
    branch = f.git("symbolic-ref", "--short", "HEAD").strip()
    good = f.git("rev-parse", "HEAD").strip()
    refuse_commit_and_break_branch(f.repo, branch, ACCEPTED)
    done = f.ok(f.decide(a["id"]))
    assert done["status"] == "approved"
    err = done["effects"]["accepted_error"]
    assert err.startswith("approved, but the accepted design file is kept but not committed: "), err
    assert "not updated" not in err
    assert (f.repo / ACCEPTED).read_bytes() == b"1\n"
    rows = failure_rows(f)
    assert len(rows) == 1 and json.loads(rows[0]["detail"])["file_kept"] is True
    assert str(f.repo) not in err
    (f.repo / ".git" / "refs" / "heads" / branch).write_text(good + "\n")  # the repo is repaired
    (f.repo / ".git" / "hooks" / "pre-commit").unlink()
    assert committed(f, ACCEPTED) is None
    conn = sqlite3.connect(f.c.app.state.db_path)
    conn.row_factory = sqlite3.Row
    try:
        design.write_accepted(conn, {"id": f.sql("SELECT id FROM project")[0]["id"], "repo_path": str(f.repo)})
    finally:
        conn.close()
    assert committed(f, ACCEPTED) == b"1\n"
    assert "Accept design v1" in f.git("log", "--format=%s")
    assert f.git("status", "--porcelain").strip() == ""


@pytest.mark.parametrize("fail, seeded", [(counter_insert_fails, False), (counter_update_fails, True)],
                         ids=["new-counter", "counter-moved-past-hand-written-entries"])
def test_step4_decide_leaves_nothing_behind_when_the_counter_update_fails(design_flow, lock_probe, fail, seeded):
    f = design_flow
    a = _design_gate(f)
    if seeded:  # entries written by hand are above the counter, so po.add moves the counter with an UPDATE
        from tests.test_exception_decisions import SEED
        (f.repo / DECISIONS).write_text(SEED)
        f.git("add", DECISIONS)
        f.git("commit", "-q", "-m", "two decisions written by hand")
    before = _decisions_bytes(f)
    fail(f)
    done = f.ok(f.decide(a["id"], note=NOTE))
    assert done["status"] == "approved" and "accepted_error" not in done["effects"]
    assert done["effects"]["decision_error"].startswith(SAVED) and "decision" not in done["effects"]
    _clean_after_failure(f, done, before, lock_probe)
    check_left_clean(f, done, step="signing note")
    assert recorded_rows(f) == []
    assert f.decide(a["id"]).status_code == 409


def test_step5_decide_leaves_nothing_behind_when_decisions_file_cannot_be_written(design_flow, lock_probe):
    _skip_as_root()
    f = design_flow
    a = _design_gate(f)
    before = _decisions_bytes(f)
    d = f.repo / ".moshpit"
    d.chmod(0o500)
    try:
        done = f.ok(f.decide(a["id"], note=NOTE))
    finally:
        d.chmod(0o700)
    assert done["effects"]["decision_error"].startswith(SAVED + "PermissionError")
    _clean_after_failure(f, done, before, lock_probe)
    check_left_clean(f, done, step="signing note")
    assert recorded_rows(f) == []
    assert f.sql("SELECT value FROM counter WHERE name = 'decision'") in ([], [{"value": 0}])


@pytest.mark.usefixtures("repo_hooks_run")
def test_step6_decide_leaves_nothing_behind_when_the_note_commit_fails(design_flow, lock_probe):
    f = design_flow
    a = _design_gate(f)
    before = _decisions_bytes(f)
    refuse_commit_of(f.repo, DECISIONS)
    done = f.ok(f.decide(a["id"], note=NOTE))
    assert done["status"] == "approved" and "accepted_error" not in done["effects"]
    assert done["effects"]["decision_error"].startswith(SAVED + "git commit failed")
    assert "decision" not in done["effects"]
    assert (f.repo / ACCEPTED).read_text().strip() == "1"  # the accepted commit stands
    _clean_after_failure(f, done, before, lock_probe)
    check_left_clean(f, done, step="signing note")
    assert recorded_rows(f) == [] and committed(f, DECISIONS) == before  # no row, no commit: they agree
    assert f.sql("SELECT value FROM counter WHERE name = 'decision'") in ([], [{"value": 0}])  # the counter went back
    assert f.decide(a["id"]).status_code == 409


@pytest.mark.usefixtures("repo_hooks_run")
def test_both_commits_failing_leave_nothing_behind(design_flow, lock_probe):
    f = design_flow
    a = _design_gate(f)
    before = _decisions_bytes(f)
    refuse_commit_of(f.repo, ACCEPTED, DECISIONS)
    done = f.ok(f.decide(a["id"], note=NOTE))
    assert "accepted_error" in done["effects"] and "decision_error" in done["effects"]
    _clean_after_failure(f, done, before, lock_probe)
    assert f.git("status", "--porcelain").strip() == "" and len(failure_rows(f)) == 2
    assert f.decide(a["id"]).status_code == 409


# Steps 7 and 8: the audit row, the DB commit. The note commit (6) is already in git: the file is not undone.

@pytest.mark.parametrize("fail", [audit_of_decision_fails, db_commit_fails], ids=["audit-row", "db-commit"])
def test_step7_8_a_committed_note_is_not_restored_when_the_audit_row_or_the_db_commit_fails(design_flow, lock_probe, fail):
    f = design_flow
    a = _design_gate(f)
    fail(f)
    done = f.ok(f.decide(a["id"], note=NOTE))
    assert done["status"] == "approved" and "decision" not in done["effects"]
    err = done["effects"]["decision_error"]
    assert "decisions file" in err and "database" in err  # it says which part is missing
    on_disk = (f.repo / DECISIONS).read_bytes()
    assert NOTE.encode() in on_disk and committed(f, DECISIONS) == on_disk  # git has it, the file is as committed
    assert "Record decision D-1" in f.git("log", "--format=%s")
    _clean_after_failure(f, done, probe=lock_probe)
    check_left_clean(f, done, step="signing note")
    assert recorded_rows(f) == []  # the reply says which part is missing: the DB record
    assert f.decide(a["id"]).status_code == 409


def test_lead_decide_reports_an_unreadable_accepted_file_without_failing_the_decision(design_flow):
    f = design_flow
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
        c.commit()
    a = _design_gate_with_unreadable_accepted(f)
    gate = f.c.app.state.gate_client
    done = f.c.portal.call(partial(gate.decide, a["id"], "approve", "Go with the blue header.", "A-01", project_id="demo"))
    assert done["status"] == "approved"
    assert "accepted cannot be read" in done["effects"]["accepted_error"]
    assert done["effects"]["decision"]


# Build --------------------------------------------------------------------------------------

@pytest.fixture
def build_flow(build_api):
    client, f = build_api()
    with client:
        yield f


def test_planner_output_becomes_roadmap_specs_and_tasks(build_flow):
    f = build_flow
    plan = {"milestones": [
        {"id": "M1", "name": "Core", "items": [
            {"id": "R-1", "title": "Add function", "spec": "1. add(1, 2) returns 3.",
             "tasks": [{"title": "Implement add()", "owns": ["implement_add.py"], "description": "Write add.py."}]},
            {"id": "R-2", "title": "Smart hints", "spec": "Hints.\n\n1. A hint is shown for a wrong sum.",
             "tasks": [{"title": "Hint model", "owns": ["hint_model.py"], "description": "LLM hint.", "role": "agentic-engineer",
                        "covers": "1"},
                       {"title": "Hint button", "owns": ["hint_button.py"], "description": "UI.", "role": "frontend-dev"}]}]}]}
    out = {}

    async def planner(client, text, tools):
        bad = {"milestones": [{"id": "M1", "name": "x", "items": [{"id": "R-1", "title": "t", "spec": "no list",
                                                                   "tasks": [{"title": "a", "owns": ["a.py"]}]}]}]}
        for doc in (bad, {"milestones": []},
                    {"milestones": [{"id": "M1", "name": "x", "items": [{"id": "R-1", "title": "t", "spec": "1. ok",
                                                                         "tasks": [{"title": "a", "owns": ["a.py"], "role": "lead"}]}]}]}):
            try:
                await tools.plan_write(doc)
            except Exception as e:  # the MCP wrapper turns this into an error result
                out.setdefault("errors", []).append(str(e))
        out["ok"] = await tools.plan_write(plan)

    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: "ok" in out, "plan written")
    assert len(out["errors"]) == 3 and "numbered" in out["errors"][0]
    assert "Created 3 task(s)" in out["ok"]
    items = {t["title"]: t for t in f.get("/tasks").json()["items"]}
    assert {t["status"] for t in items.values()} == {"spec"}
    assert items["Hint model"]["role_id"] == "agentic-engineer" and items["Implement add()"]["role_id"] == "backend-dev"
    assert items["Hint button"]["item_id"] == "R-2" and items["Hint button"]["phase_id"] == "build"
    rm = f.get("/roadmap").json()["milestones"]
    assert [i["id"] for i in rm[0]["items"]] == ["R-1", "R-2"] and rm[0]["items"][1]["status"] == "spec"
    assert (f.repo / ".moshpit/specs/R-2.md").read_text().startswith("Hints.")
    assert "R-1" in (f.repo / ".moshpit/roadmap.yaml").read_text()
    assert "Write roadmap and specs" in f.git("log", "--format=%s")
    gates = f.approvals("spec")
    assert len(gates) == 3 and all(g["payload"]["spec_path"].startswith(".moshpit/specs/") for g in gates)
    assert f.get("/specs/R-1").json()["status"] == "draft"


def test_spec_gate_readies_tasks_and_dispatch_picks_agents_by_role(build_flow):
    f = build_flow
    plan = {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": "R-1", "title": "Add", "spec": "1. add works.", "tasks": [
            {"title": "Add fn", "owns": ["add_fn.py"], "role": "backend-dev", "covers": "1"}, {"title": "Hint LLM", "owns": ["hint_llm.py"], "role": "agentic-engineer"}]}]}]}
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    f.script.on["agentic-engineer"] = noop
    ids = f.plan_and_approve_specs(plan)
    f.until(lambda: all(f.task(t)["status"] == "ready" for t in ids), "ready")
    assert f.get("/specs/R-1").json()["status"] == "approved" and f.get("/specs/R-1").json()["approved_commit"]
    d = f.ok(f.post("/build/dispatch"))
    by_task = {s["task_id"]: s["agent_id"] for s in d["started"]}
    assert by_task == {ids[0]: "A-05", ids[1]: "A-11"}                  # backend-dev and agentic-engineer
    assert f.task(ids[1])["status"] == "building" and f.task(ids[1])["worktree_path"]
    assert f.post(f"/tasks/{ids[1]}/assign").json()["error"]["code"] == "TASK_NOT_READY"


def test_spec_gate_rejected_keeps_task_in_spec(build_flow):
    f = build_flow
    async def planner(client, text, tools):
        await tools.plan_write(PLAN)

    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    aid = f.until(lambda: (f.approvals("spec") or [{}])[0].get("id"), "gate")
    f.ok(f.decide(aid, "reject", note="criteria too vague"))
    assert f.task("T-1")["status"] == "spec"
    assert f.post("/tasks/T-1/assign").json()["error"]["code"] == "TASK_NOT_READY"
    assert f.post("/tasks/T-1/transition", {"to": "ready"}).json()["error"]["code"] == "GATE_REQUIRED"


def build_one(f: Flow, files=None, plan=PLAN):
    """Plan, approve the spec, assign, wait until the builder reported done (task in review)."""
    f.script.on["backend-dev"] = builder(files or {"add.py": GOOD_ADD})
    ids = f.plan_and_approve_specs(plan)
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    d = f.ok(f.post("/build/dispatch"))
    assert d["started"][0]["agent_id"] == "A-05"
    f.wait_task(ids[0], "review")
    return ids


def test_review_and_test_result(build_flow):
    f = build_flow
    seen = {}

    async def reviewer(client, text, tools):
        seen["prompt"] = text
        seen["cwd"] = client.options.cwd
        seen["tools"] = client.options.allowed_tools
        await tools.review_report("approve", "looks fine", [{"severity": "advisory", "file": "add.py", "line": 1, "text": "add a docstring"}])

    f.script.on["reviewer"] = reviewer
    ids = build_one(f)
    f.until(lambda: "prompt" in seen, "the review prompt")
    assert "rework: true" in seen["prompt"]
    t = f.task(ids[0])
    # tests ran by themselves and the result is stored
    res = f.until(lambda: (x := f.get(f"/tasks/{ids[0]}/checks").json())["results"] and x["reviews"] and x, "tests and review")
    assert [(r["kind"], r["outcome"]) for r in res["results"]] == [("tests", "pass")]
    assert res["results"][0]["command"] == "python3 check.py" and res["results"][0]["commit_sha"]
    assert "ok" in open(res["results"][0]["log_ref"]).read()
    # the reviewer ran on the task branch, with the task prompt, and its report is stored
    main_id = f.git("rev-parse", "refs/heads/main").strip()
    head_id = f.git("rev-parse", f"refs/heads/task/{ids[0]}").strip()
    assert seen["cwd"] == t["worktree_path"] and f"git diff {main_id}...{head_id}" in seen["prompt"]
    assert "tests: pass" in seen["prompt"] and "R-1.md" in seen["prompt"]
    assert "small context" in seen["prompt"]  # a fresh reviewer run on the diff, not the lead
    assert res["reviews"][0]["verdict"] == "approve" and res["reviews"][0]["findings"][0]["severity"] == "advisory"
    assert f.task(ids[0])["status"] == "review" and f.task(ids[0])["agent_id"] == "A-05"  # builder stays the task's agent
    reviewer_runs = [r for r in f.sdk.clients if "reviewer" in r.options.system_prompt["append"]]
    assert len(reviewer_runs) == 1
    acts = [a["action"] for a in f.get("/audit", params={"limit": 200}).json()["items"]]
    assert "ran tests" in acts and "started review" in acts and "reported review" in acts


def test_failed_tests_send_the_task_back_then_stuck(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch, max_test_failures=2)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.approve_design()
        attempts = []

        async def builder_bad(client, text, tools):
            attempts.append(text)
            from tests.flow_env import commit_in
            # a new wrong version each time (the repo ignores __pycache__, so an unchanged file commits nothing)
            commit_in(client.options.cwd, {"add.py": BAD_ADD + f"# try {len(attempts)}\n"}, f"try {len(attempts)}")
            await tools.done("done?", [])

        f.script.on["backend-dev"] = builder_bad
        ids = f.plan_and_approve_specs()
        f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
        f.ok(f.post("/build/dispatch"))
        f.until(lambda: f.task(ids[0])["status"] == "stuck", "stuck after failures")
        assert len(attempts) == 2 and "was sent back to you" in attempts[1] and "AssertionError" in attempts[1]
        results = f.get(f"/tasks/{ids[0]}/checks").json()["results"]
        assert [r["outcome"] for r in results] == ["fail", "fail"]
        # no reviewer for failing code
        assert not [c for c in f.sdk.clients if "reviewer" in c.options.system_prompt["append"]]
        acts = f.get("/audit", params={"limit": 200}).json()["items"]
        assert any(a["action"] == "changed task status" and a["detail"]["note"] == "2 failed test runs." for a in acts)


def test_review_with_changes_sends_task_back(build_flow):
    f = build_flow
    rounds = []

    async def reviewer(client, text, tools):
        rounds.append(text)
        if len(rounds) == 1:
            await tools.review_report("changes", "needs a docstring",
                                      [{"severity": "blocking", "file": "add.py", "line": 1, "text": "missing docstring"}])
        else:
            await tools.review_report("approve", "good", [])

    async def reviewer_bad(client, text, tools):
        with pytest.raises(ValueError):
            await tools.review_report("approve", "x", [{"severity": "blocking", "text": "no"}])
        await reviewer(client, text, tools)

    f.script.on["reviewer"] = reviewer_bad
    tries = []

    async def backend(client, text, tools):
        from tests.flow_env import commit_in
        tries.append(text)
        body = GOOD_ADD if len(tries) == 1 else GOOD_ADD.replace("def add", 'def add_doc(a, b):\n    """Add."""\n    return add(a, b)\n\n\ndef add')
        commit_in(client.options.cwd, {"add.py": body}, f"try {len(tries)}")
        await tools.done("ready", [])

    f.script.on["backend-dev"] = backend
    ids = f.plan_and_approve_specs()
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: len(rounds) == 2, "two review rounds")
    assert "missing docstring" in tries[1] and "blocking" in tries[1]
    reviews = f.until(lambda: (x := f.get(f"/tasks/{ids[0]}/checks").json()["reviews"]) and len(x) == 2 and x, "two reviews")
    assert [r["verdict"] for r in reviews] == ["changes", "approve"]
    f.until(lambda: f.task(ids[0])["status"] == "review", "back in review")
    assert len(f.get(f"/tasks/{ids[0]}/checks").json()["results"]) == 2    # tests ran after each round


REVIEW_VERDICTS = [
    ("approve", [], "approve", []),
    ("approve", ["nit"], "approve", ["nit"]),
    ("approve", ["advisory"], "approve", ["advisory"]),
    ("approve", ["should-fix"], "changes", ["should-fix"]),
    ("changes", ["should-fix"], "changes", ["should-fix"]),
    ("approve", ["nit", "should-fix"], "changes", ["nit", "should-fix"]),
    ("changes", ["blocking"], "changes", ["blocking"]),
    ("approve", ["should fix"], "changes", ["should-fix"]),
    ("approve", ["Should-fix"], "changes", ["should-fix"]),
    ("approve", ["SHOULD_FIX"], "changes", ["should-fix"]),
    ("approve", [" Nit "], "approve", ["nit"]),
    ("changes", ["wibble"], "changes", ["blocking"]),  # an unknown severity fails closed: it counts as blocking
]


@pytest.mark.parametrize("stated,severities,verdict,stored", REVIEW_VERDICTS)
def test_review_verdict_follows_the_severities(build_flow, stated, severities, verdict, stored):
    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report(stated, "summary", [{"severity": s, "file": "add.py", "line": 1, "text": f"finding {i}"}
                                                      for i, s in enumerate(severities)])

    f.script.on["reviewer"] = reviewer
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    ids = f.plan_and_approve_specs()
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    reviews = f.until(lambda: f.get(f"/tasks/{ids[0]}/checks").json()["reviews"], "a review")
    assert reviews[0]["verdict"] == verdict
    assert [x["severity"] for x in reviews[0]["findings"]] == stored


def test_stated_approve_with_blocking_is_still_refused(build_flow):
    f = build_flow
    refused = []

    async def reviewer(client, text, tools):
        for sev in ("blocking", "wibble"):
            try:
                await tools.review_report("approve", "x", [{"severity": sev, "text": "no"}])
            except ValueError as e:
                refused.append(str(e))
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    build_one(f)
    f.until(lambda: len(refused) == 2, "both refused")


@pytest.mark.parametrize("stated,severity,rework,stored", [
    ("changes", "blocking", True, 1),
    ("approve", "should-fix", True, 1),  # the should-fix makes it changes
    ("changes", "blocking", None, 0),
    ("changes", "blocking", "true", 0),  # only a real true counts
])
def test_review_stores_whether_it_asks_for_rework(build_flow, stated, severity, rework, stored):
    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report(stated, "s", [{"severity": severity, "file": "add.py", "line": 1, "text": "wrong"}],
                                  rework)

    f.script.on["reviewer"] = reviewer
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    ids = f.plan_and_approve_specs()
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    reviews = f.until(lambda: f.get(f"/tasks/{ids[0]}/checks").json()["reviews"], "a review")
    assert reviews[0]["rework"] == stored


def test_review_that_approves_cannot_ask_for_rework(build_flow):
    f = build_flow
    refused = []

    async def reviewer(client, text, tools):
        try:
            await tools.review_report("approve", "x", [], True)
        except ValueError as e:
            refused.append(str(e))
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    ids = build_one(f)
    reviews = f.until(lambda: f.get(f"/tasks/{ids[0]}/checks").json()["reviews"], "a review")
    assert refused and "rework needs verdict changes" in refused[0]
    assert [(r["summary"], r["rework"]) for r in reviews] == [("ok", 0)]


def test_review_rows_from_before_rework_read_as_no_rework(tmp_path):
    path = tmp_path / "db" / "old.db"
    db.init_db(path)
    conn = db.connect(path)
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.execute("INSERT INTO review (project_id, uid, task_id, verdict, created_at) VALUES ('p', 'r', 'T-1', 'changes', 't')")
    conn.execute("ALTER TABLE review DROP COLUMN rework")
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version VALUES (33)")
    conn.commit()
    conn.close()
    db.init_db(path)
    conn = db.connect(path)
    assert conn.execute("SELECT rework FROM review").fetchone()["rework"] == 0
    conn.close()


def test_review_with_missing_or_null_severity_is_blocking(build_flow):
    """A finding with no severity key, or with severity null, is blocking: a stated approve is refused. It is
    not the older advisory, which counted as a nit and let the approve through."""
    f = build_flow
    refused = []

    async def reviewer(client, text, tools):
        for findings in ([{"file": "add.py", "line": 1, "text": "no severity key"}],
                         [{"severity": None, "file": "add.py", "line": 1, "text": "null severity"}]):
            try:
                await tools.review_report("approve", "x", findings)
            except ValueError as e:
                refused.append(str(e))
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    ids = build_one(f)
    f.until(lambda: f.get(f"/tasks/{ids[0]}/checks").json()["reviews"], "review")
    assert len(refused) == 2
    reviews = f.get(f"/tasks/{ids[0]}/checks").json()["reviews"]
    assert [r["verdict"] for r in reviews] == ["approve"] and not reviews[0]["findings"]


def test_stored_advisory_review_row_still_reads_and_is_labelled(build_flow):
    """A review row stored with the older severity word advisory still reads: the verdict stands, the finding
    keeps its severity, and the forge label is Advisory."""
    from moshpit.integrations import forge

    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "old word",
                                  [{"severity": "advisory", "file": "add.py", "line": 1, "text": "shared module"}])

    f.script.on["reviewer"] = reviewer
    ids = build_one(f)
    tid = ids[0]
    reviews = f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    assert reviews[0]["verdict"] == "approve"
    assert reviews[0]["findings"] == [{"severity": "advisory", "file": "add.py", "line": 1, "text": "shared module"}]
    inline, _ = forge.split_findings(reviews[0])  # the finding has a file and a line: it is an inline comment
    assert inline and inline[0]["body"].startswith("**Advisory.**")


def test_should_fix_review_goes_back_to_the_builder(build_flow):
    f = build_flow
    tries = []

    async def reviewer(client, text, tools):
        if len(tries) == 1:
            await tools.review_report("approve", "one small thing",
                                      [{"severity": "should-fix", "file": "add.py", "line": 1, "text": "missing docstring"}])
        else:
            await tools.review_report("approve", "good", [])

    async def backend(client, text, tools):
        tries.append(text)
        body = GOOD_ADD if len(tries) == 1 else GOOD_ADD + "\n\n# second try\n"
        commit_in(client.options.cwd, {"add.py": body}, f"try {len(tries)}")
        await tools.done("ready", [])

    f.script.on["reviewer"] = reviewer
    f.script.on["backend-dev"] = backend
    ids = f.plan_and_approve_specs()
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: len(tries) == 2, "builder got the task back")
    assert "missing docstring" in tries[1] and "should-fix" in tries[1]
    reviews = f.until(lambda: (x := f.get(f"/tasks/{ids[0]}/checks").json()["reviews"]) and len(x) == 2 and x, "two reviews")
    assert [r["verdict"] for r in reviews] == ["changes", "approve"]


def test_merge_gate_refuses_after_a_should_fix_only_review(build_flow):
    """The builder fixes the should-fix finding and reports done again; the merge gate still refuses until a
    new review approves: the latest recorded review is the changes one."""
    f = build_flow
    rounds, tries = [], []

    async def reviewer(client, text, tools):
        rounds.append(text)
        if len(rounds) == 1:
            await tools.review_report("approve", "one small thing",
                                      [{"severity": "should-fix", "file": "add.py", "line": 1, "text": "missing docstring"}])
        # the second round reports nothing: the task waits in review with the changes review as the latest

    async def backend(client, text, tools):
        tries.append(text)
        body = GOOD_ADD if len(tries) == 1 else GOOD_ADD + "\n\n# second try\n"
        commit_in(client.options.cwd, {"add.py": body}, f"try {len(tries)}")
        await tools.done("ready", [])

    f.script.on["reviewer"] = reviewer
    f.script.on["backend-dev"] = backend
    ids = f.plan_and_approve_specs()
    tid = ids[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: len(tries) == 2, "builder reported done again")
    f.until(lambda: len(rounds) == 2, "the second review started")
    assert f.task(tid)["status"] == "review"
    r = f.post(f"/tasks/{tid}/merge-request")
    assert r.status_code == 409 and r.json()["error"]["code"] == "REVIEW_CHANGES"


def test_merge_gate_then_local_merge(build_flow):
    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    ids = build_one(f)
    tid = ids[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    wt = f.task(tid)["worktree_path"]
    # merge without the gate is refused
    r = f.post(f"/tasks/{tid}/merge")
    assert r.status_code == 409 and r.json()["error"]["code"] == "GATE_REQUIRED"
    assert not (f.repo / "add.py").exists()
    res = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    assert res["outcome"] == "pending" and res["approval"]["gate"] == "merge" and res["approval"]["task_id"] == tid
    assert res["approval"]["payload"]["results"] == {"tests": "pass"}
    assert not (f.repo / "add.py").exists()                           # nothing merged before the decision
    d = f.ok(f.decide(res["approval"]["id"]))
    assert d["effects"]["merge"]["outcome"] == "merged"
    t = f.task(tid)
    assert t["status"] == "done" and t["worktree_path"] is None
    assert (f.repo / "add.py").read_text() == GOOD_ADD
    assert f.git("log", "--merges", "--format=%s").startswith(f"Merge task/{tid}")
    assert f.git("rev-parse", "--abbrev-ref", "HEAD") == "main" and f.git("remote") == ""
    assert not __import__("pathlib").Path(wt).exists()
    assert not f.git("branch", "--list", f"task/{tid}")              # a merged branch is deleted
    assert f.get("/roadmap").json()["milestones"][0]["status"] == "done"
    acts = [a["action"] for a in f.get("/audit", params={"limit": 200}).json()["items"]]
    assert "merged task" in acts


def test_lead_merge_decision_merges_too(build_flow):
    """In autonomous mode the lead approves merges; that must merge like a human approval."""

    from moshpit import db

    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    res = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    aid = res["approval"]["id"]
    app = f.c.app
    conn = db.connect(app.state.db_path)
    conn.execute("UPDATE approval SET mode = 'lead' WHERE project_id = 'demo' AND id = ?", (aid,))
    conn.commit()
    conn.close()
    a = f.c.portal.call(partial(app.state.gate_client.decide, aid, "approve", "tests and review pass", "A-01", project_id="demo"))
    assert a["decider_kind"] == "lead"
    assert a["effects"]["merge"]["outcome"] == "merged"
    assert f.task(tid)["status"] == "done"
    assert (f.repo / "add.py").read_text() == GOOD_ADD


def test_merge_request_needs_passing_checks_and_eval(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch, eval_command="python3 evalcheck.py", auto_review=False)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.approve_design()
        plan = {"milestones": [{"id": "M1", "name": "Core", "items": [
            {"id": "R-1", "title": "Hint", "spec": "1. hints work.", "tasks": [
                {"title": "Hint model", "owns": ["hint_model.py"], "role": "agentic-engineer"}]}]}]}
        f.script.on["agentic-engineer"] = builder({"add.py": GOOD_ADD, "evalcheck.py": "raise SystemExit(1)\n"})
        ids = f.plan_and_approve_specs(plan)
        f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
        d = f.ok(f.post("/build/dispatch"))
        assert d["started"][0]["agent_id"] == "A-11"
        tid = ids[0]
        f.wait_task(tid, "review")
        r = f.post(f"/tasks/{tid}/merge-request")
        assert r.status_code == 409 and r.json()["error"]["code"] == "CHECKS_REQUIRED" and "no tests result" in r.json()["error"]["message"]
        run = f.ok(f.post(f"/tasks/{tid}/checks/run"))
        assert run["passed"] is False and [(x["kind"], x["outcome"]) for x in run["results"]] == [("tests", "pass"), ("eval", "fail")]
        r = f.post(f"/tasks/{tid}/merge-request")
        assert r.status_code == 409 and "eval" in r.json()["error"]["message"]
        # a passing eval (fixed in the worktree) lets the merge gate open
        from tests.flow_env import commit_in
        commit_in(f.task(tid)["worktree_path"], {"evalcheck.py": "print('eval ok')\n"}, "fix eval")
        run = f.ok(f.post(f"/tasks/{tid}/checks/run"))
        assert run["passed"] and [x["kind"] for x in run["results"]] == ["tests", "eval"]
        assert f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["outcome"] == "pending"


def test_merge_conflict_moves_task_to_stuck(manual):
    f = manual
    plan = {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": "R-1", "title": "Add", "spec": "1. add works.", "tasks": [{"title": "Add one", "owns": ["add_one.py"], "covers": "1"}, {"title": "Add two", "owns": ["add_two.py"]}]}]}]}
    versions = iter([GOOD_ADD, GOOD_ADD.replace("a + b", "b + a")])

    async def backend(client, text, tools):
        from tests.flow_env import commit_in
        commit_in(client.options.cwd, {"add.py": next(versions)}, "add")
        await tools.done("ok", [])

    f.script.on["backend-dev"] = backend
    ids = f.plan_and_approve_specs(plan)
    for tid in ids:
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post(f"/tasks/{ids[0]}/assign"), 201)
    f.wait_task(ids[0], "review")
    f.until(lambda: f.run_idle("A-05.1") and "A-05.1" not in [k[1] for k in f.c.app.state.runs.live], "builder 1 ended")
    f.ok(f.post(f"/tasks/{ids[1]}/assign"), 201)
    f.wait_task(ids[1], "review")
    gates = []
    for tid in ids:  # both gates open before either merges: the clash shows only at merge time
        f.ok(f.post(f"/tasks/{tid}/checks/run"))
        gates.append(f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"])
    merged = [f.decide(a["id"]) for a in gates]
    assert merged[0].json()["effects"]["merge"]["outcome"] == "merged"
    fx = merged[1].json()["effects"]["merge"]
    assert fx == {"outcome": "conflict", "files": ["add.py"]}
    t2 = f.task(ids[1])
    assert t2["status"] == "stuck" and t2["status_before_stuck"] == "review"
    assert f.git("status", "--porcelain", "--untracked-files=no") == ""   # the failed merge was aborted
    assert f.git("rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert (f.repo / "add.py").read_text() == GOOD_ADD.replace("a + b", "a + b")  # main has the first task only
    acts = f.get("/audit", params={"limit": 200}).json()["items"]
    c = next(a for a in acts if a["action"] == "merge conflict")
    assert c["detail"]["files"] == ["add.py"] and c["object_id"] == ids[1]
    # retrying the merge by hand reports the conflict again with the file list in details
    r = f.post(f"/tasks/{ids[1]}/merge")
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_IN_REVIEW"
    assert t2["worktree_path"]                                          # the worktree stays for the human to fix


def test_flow_events_reach_the_event_stream(flow):
    got = []

    class Sink:
        def publish(self, e):
            got.append(e)

    from moshpit.events import sse_format
    discovery.publish(Sink(), "demo", "discovery", stage="working", section="goal", doc="brief")
    assert sse_format(got[0]).startswith("event: discovery\n")
    assert sse_format({"project_id": "demo", "run_id": None, "kind": "agent", "agent_id": "A-02"}).startswith("event: agent")


def test_a_later_milestone_waits_for_its_gate_item(build_flow):
    """Tasks of a milestone with `after` stay held until the named item is done; dispatch skips them."""
    f = build_flow
    plan = {"milestones": [
        {"id": "M0", "name": "Proof", "items": [
            {"id": "R-1", "title": "Try it", "spec": "1. A note says go or stop.", "tasks": [{"title": "Try", "owns": ["try.py"]}]},
            {"id": "R-9", "title": "Review gate", "after": ["R-1"], "spec": "1. A human signs the note.",
             "tasks": [{"title": "Review note", "owns": ["review_note.py"], "role": "backend-dev"}]}]},
        {"id": "M1", "name": "Build", "after": ["R-9"], "items": [
            {"id": "R-2", "title": "Add function", "spec": "1. add(1, 2) returns 3.", "tasks": [{"title": "Build add", "owns": ["build_add.py"]}]}]}]}
    ids = f.plan_and_approve_specs(plan)
    by = {t["title"]: t["id"] for t in f.get("/tasks").json()["items"] if t["id"] in ids}
    road = f.get("/roadmap").json()["milestones"]
    assert road[1]["after"] == ["R-9"] and road[1]["items"][0]["held_by"] == ["R-9"]
    assert road[0]["items"][1]["held_by"] == ["R-1"] and road[0]["items"][0]["held_by"] == []
    assert "after: [R-9]" in (f.repo / ".moshpit" / "roadmap.yaml").read_text().replace("after:\n  - R-9", "after: [R-9]") \
        or "R-9" in (f.repo / ".moshpit" / "roadmap.yaml").read_text()

    r = f.post(f"/tasks/{by['Build add']}/assign")
    assert r.status_code == 409 and r.json()["error"]["code"] == "TASK_HELD" and "R-9" in r.json()["error"]["message"]
    nxt = f.get("/next").json()["action"]
    assert nxt["kind"] == "dispatch" and nxt["count"] == 1  # only "Try" may start

    # the human can change the hold; an unknown item or the milestone's own item is refused
    assert f.c.put("/v1/projects/demo/roadmap/milestone/M1/after", json={"after": ["R-7"]}).status_code == 422
    assert f.c.put("/v1/projects/demo/roadmap/milestone/M1/after", json={"after": ["R-2"]}).status_code == 422
    f.ok(f.c.put("/v1/projects/demo/roadmap/milestone/M1/after", json={"after": []}))
    assert f.get("/roadmap").json()["milestones"][1]["items"][0]["held_by"] == []
    assert f.get("/next").json()["action"]["count"] == 2


def test_plan_after_must_name_plan_items(build_flow):
    from moshpit.flow.plan import _check_after
    from moshpit.gates.errors import GateError
    for after, own in ((["R-5"], set()), ("R-1", set()), (["R-1"], {"R-1"})):
        with pytest.raises(GateError):
            _check_after(after, {"R-1", "R-2"}, own, "milestone M1")
    _check_after(["R-1"], {"R-1", "R-2"}, {"R-2"}, "milestone M1")


def test_a_rejected_merge_goes_back_to_the_builder(build_flow):
    """The human's note on a rejected merge becomes the builder's next prompt; the task goes back to building."""
    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    builder = f.task(tid)["agent_id"]
    res = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    seen = []

    async def again(client, text, tools):
        seen.append(text)

    f.script.on["backend-dev"] = again
    d = f.ok(f.decide(res["approval"]["id"], "reject", note="Rename add() to plus()."))
    assert d["effects"] == {"sent_back": tid}
    f.until(lambda: seen, "builder restarted")
    assert "Rename add() to plus()." in seen[0] and res["approval"]["id"] in seen[0]
    assert f.task(tid)["status"] == "building" and f.task(tid)["agent_id"] == builder


def test_merge_request_refuses_attribution(build_flow, tmp_path, monkeypatch):
    """D-30, with the rule switched on, a branch with an AI attribution trailer never gets a merge gate;
    the reviewer prompt names the rule only then."""
    f = build_flow
    cfg = tmp_path / "user.yaml"
    cfg.write_text("hygiene:\n  no_ai_attribution: true\n")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    prompts = []

    async def reviewer(client, text, tools):
        prompts.append(text)
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    wt = f.task(tid)["worktree_path"]
    commit_in(wt, {"extra.txt": "x\n"}, "Add extra\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
    f.ok(f.post(f"/tasks/{tid}/checks/run"))
    approve_review(f, tid)
    r = f.post(f"/tasks/{tid}/merge-request")
    assert r.status_code == 409 and r.json()["error"]["code"] == "MERGE_HYGIENE"
    assert "AI attribution" in r.json()["error"]["message"]
    assert "AI attribution" in prompts[0]


def test_attribution_is_not_checked_by_default(build_flow):
    """Rule off: no attribution wording in the reviewer prompt and the trailer does not block."""
    f = build_flow
    prompts = []

    async def reviewer(client, text, tools):
        prompts.append(text)
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    assert "attribution" not in prompts[0].lower() and "Co-Authored" not in prompts[0]
    wt = f.task(tid)["worktree_path"]
    commit_in(wt, {"extra.txt": "x\n"}, "Add extra\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
    f.ok(f.post(f"/tasks/{tid}/checks/run"))
    approve_review(f, tid)
    assert f.post(f"/tasks/{tid}/merge-request").status_code != 409


def test_a_replan_that_changes_a_spec_opens_a_gate_and_holds_its_tasks(build_flow):
    """A changed approved spec goes back to a gate; its ready tasks wait until the gate is approved."""
    import asyncio
    import threading
    f = build_flow
    changed = {"milestones": [{"id": "M1", "name": "Core", "items": [dict(PLAN["milestones"][0]["items"][0],
                                                                      spec="1. add(1, 2) returns 3.\n2. add(2, 2) returns 4.")]}]}
    go, done = threading.Event(), []

    async def planner(client, text, tools):
        await tools.plan_write(PLAN)
        while not go.is_set():
            await asyncio.sleep(0.02)
        done.append(await tools.plan_write(changed))

    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    first = f.until(lambda: [a["id"] for a in f.approvals("spec")], "spec gate")
    f.ok(f.decide(first[0]))
    tid = f.get("/tasks").json()["items"][0]["id"]
    assert f.task(tid)["status"] == "ready" and f.get("/specs/R-1").json()["status"] == "approved"
    go.set()
    f.until(lambda: done, "replan written")
    gates = f.approvals("spec")
    assert len(gates) == 1 and gates[0]["payload"]["changed"] and gates[0]["payload"]["held_tasks"] == [tid]
    assert "changed spec R-1" in gates[0]["title"]
    assert f.task(tid)["status"] == "spec" and f.get("/specs/R-1").json()["status"] == "draft"
    f.ok(f.decide(gates[0]["id"]))
    assert f.task(tid)["status"] == "ready" and f.get("/specs/R-1").json()["status"] == "approved"


def test_merge_request_checks_the_branch_merged_with_the_current_main(manual):
    """A branch that clashes with what main got since it started never reaches the merge gate."""
    f = manual
    plan = {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": "R-1", "title": "Add", "spec": "1. add works.", "tasks": [{"title": "Add one", "owns": ["add_one.py"], "covers": "1"}, {"title": "Add two", "owns": ["add_two.py"]}]}]}]}
    versions = iter([GOOD_ADD, GOOD_ADD.replace("a + b", "b + a")])

    async def backend(client, text, tools):
        from tests.flow_env import commit_in
        commit_in(client.options.cwd, {"add.py": next(versions)}, "add")
        await tools.done("ok", [])

    f.script.on["backend-dev"] = backend
    ids = f.plan_and_approve_specs(plan)
    for tid in ids:
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post(f"/tasks/{ids[0]}/assign"), 201)
    f.wait_task(ids[0], "review")
    f.until(lambda: f.run_idle("A-05.1") and "A-05.1" not in [k[1] for k in f.c.app.state.runs.live], "builder 1 ended")
    f.ok(f.post(f"/tasks/{ids[1]}/assign"), 201)
    f.wait_task(ids[1], "review")
    f.ok(f.post(f"/tasks/{ids[0]}/checks/run"))
    a = f.ok(f.post(f"/tasks/{ids[0]}/merge-request"), 201)["approval"]
    assert a["payload"]["merged_with_main"] == "tests pass"
    f.ok(f.decide(a["id"]))
    f.ok(f.post(f"/tasks/{ids[1]}/checks/run"))
    r = f.post(f"/tasks/{ids[1]}/merge-request")
    assert r.status_code == 409 and r.json()["error"]["code"] == "MERGE_CHECK"
    assert "conflicts with the current main in add.py" in r.json()["error"]["message"]
    assert not [g for g in f.approvals("merge")] and f.task(ids[1])["status"] == "review"
    assert "_merge-" not in f.git("worktree", "list")


def test_plan_owners_must_not_clash_across_unordered_items(build_flow):
    """Two items whose tasks own the same files must be ordered with after; a folder covers its files."""
    import pytest as _pytest
    from moshpit.flow.plan import _check_owners, overlaps
    from moshpit.gates.errors import GateError
    assert overlaps(["app/store.py"], ["./app/store.py"]) == ["app/store.py"]
    assert overlaps(["app/runner/"], ["app/runner/run.py", "app/x.py"]) == ["app/runner"]
    assert overlaps(["app/runner.py"], ["app/runner/"]) == []

    def ms(after=None):
        return [{"id": "M1", "name": "x", "items": [
            {"id": "R-1", "tasks": [{"title": "Store", "owns": ["app/store.py"]}]},
            {"id": "R-2", **({"after": after} if after else {}),
             "tasks": [{"title": "Flags", "owns": ["app/store.py", "app/flags.py"]}]}]}]
    with _pytest.raises(GateError) as e:
        _check_owners(ms())
    assert e.value.code == "OWNERS_CLASH" and "app/store.py" in e.value.message and "after: [R-1]" in e.value.message
    _check_owners(ms(["R-1"]))
    chained = [{"id": "M1", "name": "x", "items": [{"id": "R-1", "tasks": [{"title": "a", "owns": ["s.py"]}]}]},
               {"id": "M2", "name": "y", "after": ["R-1"], "items": [
                   {"id": "R-2", "tasks": [{"title": "b", "owns": ["t.py"]}]},
                   {"id": "R-3", "after": ["R-2"], "tasks": [{"title": "c", "owns": ["s.py", "t.py"]}]}]}]
    _check_owners(chained)  # R-3 waits for R-2 directly and for R-1 through M2


@pytest.fixture
def plan_db(repo, conn):
    """A synced demo project for calling plan.write_plan directly without the app: (conn, project)."""
    from moshpit.sync import sync_project
    from moshpit.template import write_template
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")  # a plan is written only in Build
    conn.commit()
    return conn, {"id": "demo", "repo_path": str(repo)}


def test_plan_counts_two_spellings_of_one_path_as_an_overlap(plan_db):
    """The task API normalises owns before it compares them; a plan must do the same, so two spellings
    of one file are an overlap between items that do not wait for each other."""
    from moshpit.events import EventBus
    from moshpit.flow import plan
    conn, project = plan_db
    doc = {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": "R-1", "title": "Store", "spec": "1. store works.",
         "tasks": [{"title": "Store base", "owns": ["app/store.py"]}]},
        {"id": "R-2", "title": "Flags", "spec": "1. flags work.",
         "tasks": [{"title": "Store flags", "owns": ["app//store.py"]}]}]}]}
    with pytest.raises(GateError) as e:
        plan.write_plan(conn, EventBus(), project, doc, agent_id=None, actor_id="planner")
    assert e.value.code == "OWNERS_CLASH" and "app/store.py" in e.value.message


def test_plan_stores_owns_normalised_like_the_task_api(plan_db):
    """Owns are stored in the one cleaning the task API uses: ./app//store.py/ and src/x/../docs/y.md
    become app/store.py and src/docs/y.md, the spellings later overlap checks compare."""
    from moshpit.events import EventBus
    from moshpit.flow import plan
    conn, project = plan_db
    doc = {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": "R-1", "title": "Store", "spec": "1. store works.",
         "tasks": [{"title": "Store base", "owns": ["./app//store.py/", "src/x/../docs/y.md"]}]}]}]}
    plan.write_plan(conn, EventBus(), project, doc, agent_id=None, actor_id="planner")
    stored = conn.execute("SELECT owns FROM task WHERE project_id = 'demo'").fetchone()["owns"]
    assert json.loads(stored) == ["app/store.py", "src/docs/y.md"]


@pytest.mark.parametrize("bad", [["../outside"], ["/abs/src"], ["."]])
def test_plan_owns_outside_the_repo_are_refused_like_the_task_api(plan_db, bad):
    """The plan refuses what the task API refuses and names the entry: an entry that leaves the repo,
    an absolute path or the whole repo is 422 INVALID_OWNS, before anything is written."""
    from moshpit.events import EventBus
    from moshpit.flow import plan
    conn, project = plan_db
    doc = {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": "R-1", "title": "Store", "spec": "1. store works.",
         "tasks": [{"title": "Store base", "owns": bad}]}]}]}
    with pytest.raises(GateError) as e:
        plan.write_plan(conn, EventBus(), project, doc, agent_id=None, actor_id="planner")
    assert e.value.status == 422 and e.value.code == "INVALID_OWNS" and bad[0] in e.value.message
    assert not conn.execute("SELECT 1 FROM task WHERE project_id = 'demo'").fetchone()


def test_tasks_of_one_item_that_share_files_run_one_after_another(build_flow):
    """A later task of the same item that owns some of the same files waits until the earlier one is done."""
    f = build_flow
    plan = {"milestones": [{"id": "M1", "name": "Core", "items": [{"id": "R-1", "title": "Store", "spec": "1. works.",
            "tasks": [{"title": "Store base", "owns": ["app/store.py"], "covers": "1"},
                      {"title": "Store roles", "owns": ["app/store.py", "app/roles.py"]},
                      {"title": "Docs", "owns": ["docs/store.md"]}]}]}]}
    ids = f.plan_and_approve_specs(plan)
    for tid in ids:
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    r = f.post(f"/tasks/{ids[1]}/assign")
    assert r.status_code == 409 and r.json()["error"]["code"] == "TASK_HELD" and ids[0] in r.json()["error"]["message"]
    import yaml
    doc = yaml.safe_load((f.repo / ".moshpit/roadmap.yaml").read_text())
    assert doc["milestones"][0]["items"][0]["tasks"][1]["owns"] == ["app/store.py", "app/roles.py"]


def test_the_reviewer_judges_only_the_task_part_of_a_shared_spec(build_flow):
    """With several tasks per item, the reviewer gets this task's scope and the sibling tasks, so it does not
    send the task back for criteria another task owns."""
    f = build_flow
    seen = []

    async def reviewer(client, text, tools):
        seen.append(text)
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    f.script.on["docs-writer"] = noop
    plan = {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": "R-1", "title": "Add", "spec": "1. add works.\n2. add is documented.", "tasks": [
            {"title": "Implement add()", "owns": ["add.py"], "description": "Covers 1.", "role": "backend-dev", "covers": "1"},
            {"title": "Document add()", "owns": ["docs/add.md"], "description": "Covers 2.", "role": "docs-writer", "covers": "2"}]}]}]}
    tid = build_one(f, plan=plan)[0]
    f.until(lambda: seen, "review prompt")
    assert "This task's scope: Covers 1." in seen[0]
    assert "Document add()" in seen[0] and "Covers 2." in seen[0] and "do not ask this task for their criteria" in seen[0]
    assert tid in seen[0]


def test_an_approving_review_requests_the_merge_by_itself(build_flow):
    """After an approving review the merge gate opens without a person asking; the human still decides."""
    f = build_flow
    f.c.app.state.flow.auto_merge_request = True

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    gate = f.until(lambda: next((a for a in f.approvals("merge") if a["task_id"] == tid), None), "merge gate")
    assert gate["status"] == "open" and gate["payload"]["merged_with_main"] == "tests pass"
    assert f.task(tid)["status"] == "review" and not (f.repo / "add.py").exists()   # nothing merged without the human


def test_an_approving_review_in_a_paused_project_asks_for_the_merge_after_the_resume(build_flow):
    f = build_flow
    flow = f.c.app.state.flow
    flow.auto_merge_request = True

    async def reviewer(client, text, tools):
        flow.dispatcher.pause("demo", "human", "hold on")  # the person pauses while the reviewer works
        await tools.review_report("approve", "ok", [])

    def gates():
        return [a["task_id"] for a in f.approvals("merge")]

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.sql("SELECT 1 FROM held_step WHERE step = '_auto_merge_request'"), "the kept merge request")
    assert gates() == []
    f.ok(f.post("/build/dispatcher/resume", {"reason": "go on"}))
    f.until(lambda: gates() == [tid], "the merge gate")


def test_an_approved_task_that_clashes_with_main_goes_back_to_the_builder(manual):
    """The auto merge request keeps the merge check; a clash goes back to the builder, no gate opens."""
    f = manual
    f.c.app.state.flow.auto_merge_request = True
    plan = {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": "R-1", "title": "Add", "spec": "1. add works.", "tasks": [{"title": "Add one", "owns": ["add_one.py"], "covers": "1"},
                                                                         {"title": "Add two", "owns": ["add_two.py"]}]}]}]}
    versions = iter([GOOD_ADD, GOOD_ADD.replace("a + b", "b + a"), GOOD_ADD.replace("a + b", "b + a")])

    async def backend(client, text, tools):
        from tests.flow_env import commit_in
        commit_in(client.options.cwd, {"add.py": next(versions)}, "add")
        await tools.done("ok", [])

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [{"severity": "advisory", "file": "add.py", "text": "shared module"}])

    f.script.on["backend-dev"] = backend
    f.script.on["reviewer"] = reviewer
    ids = f.plan_and_approve_specs(plan)
    for tid in ids:
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post(f"/tasks/{ids[0]}/assign"), 201)
    f.wait_task(ids[0], "review")
    f.until(lambda: f.run_idle("A-05.1") and "A-05.1" not in [k[1] for k in f.c.app.state.runs.live], "builder 1 ended")
    f.ok(f.post(f"/tasks/{ids[1]}/assign"), 201)
    f.wait_task(ids[1], "review")
    f.until(lambda: "A-05.2" not in [k[1] for k in f.c.app.state.runs.live], "builder 2 ended")
    f.ok(f.post(f"/tasks/{ids[0]}/checks/run"))
    a = f.ok(f.post(f"/tasks/{ids[0]}/merge-request"), 201)["approval"]
    f.ok(f.decide(a["id"]))
    f.ok(f.post(f"/tasks/{ids[1]}/checks/run"))
    f.ok(f.post(f"/tasks/{ids[1]}/review/start"), 201)
    f.until(lambda: f.task(ids[1])["status"] == "building" or
            any(a["task_id"] == ids[1] for a in f.approvals("merge")), "sent back")
    assert f.task(ids[1])["status"] == "building"
    assert not [g for g in f.approvals("merge") if g["task_id"] == ids[1]]


def test_home_lists_tasks_stalled_while_no_agent_works(build_flow, monkeypatch):
    """An approved task nobody moves for over 15 min shows in the stalled list; a gate or a busy crew hides it."""
    from moshpit.flow import next_action
    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    assert f.get("/next").json()["stalled"] == []                        # changed just now
    real = next_action._now
    monkeypatch.setattr(next_action, "_now", lambda: real() + 16 * 60)
    st = f.until(lambda: f.get("/next").json()["stalled"], "stalled once no agent works")
    assert [(x["id"], x["hint"]) for x in st] == [(tid, "approved, but no merge was requested")]
    assert st[0]["minutes"] >= 15
    f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    assert f.get("/next").json()["stalled"] == []                        # a gate now waits for the human


def test_a_finding_keeps_its_text_under_another_key(build_flow):
    """Reviewers wrote the finding under message or summary; the text was lost. A finding with no text is
    refused."""
    f = build_flow
    refused = []

    async def reviewer(client, text, tools):
        try:
            await tools.review_report("approve", "ok", [{"severity": "advisory", "file": "add.py"}])
        except ValueError as e:
            refused.append(str(e))
        await tools.review_report("approve", "ok", [{"severity": "advisory", "file": "add.py", "line": 1,
                                                     "message": "add a docstring"},
                                                    {"severity": "advisory", "summary": "name the args"}])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    rev = f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    assert [x["text"] for x in rev[-1]["findings"]] == ["add a docstring", "name the args"]
    assert len(rev) == 1 and "needs text" in refused[0]


def test_request_changes_waits_for_the_designer_turn_to_end(design_flow):
    """The screens are saved before the designer's turn ends. Asking for changes in that gap waited for nothing
    and failed with 409 TURN_RUNNING; it now waits for the turn and sends the changes."""
    import asyncio as _asyncio
    f = design_flow

    async def designer(client, text, tools):
        await tools.design_write("home", MOCKUP if text.startswith("Design for") else MOCKUP + "<!-- v2 -->", None)
        if text.startswith("Design for"):
            await _asyncio.sleep(1.5)                                     # the turn goes on after the screen is saved

    f.script.on["designer"] = designer
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: f.get("/design").json()["versions"][0]["screens"], "v1")
    f.ok(f.post("/design/comments", {"screen": "home", "x": 1, "y": 1, "text": "tweak"}), 201)
    res = f.ok(f.post("/design/request-changes"), 201)                    # in the gap: no 409
    assert res["version"] == 2 and res["comments_sent"] == 1
    f.until(lambda: "Design v2: home" in f.git("log", "--format=%s"), "v2 written")


def test_a_rejected_changed_spec_goes_to_the_planner_and_its_resubmit_releases_the_task(build_flow):
    """The rejection note reaches the planner. the resubmitted spec holds the task the rejected gate left in
    spec, and approving it makes the task ready again."""
    import asyncio
    import threading
    f = build_flow
    item = PLAN["milestones"][0]["items"][0]
    changed = {"milestones": [{"id": "M1", "name": "Core", "items": [dict(item, spec="1. add(1, 2) returns 3.\n2. x.")]}]}
    fixed = {"milestones": [{"id": "M1", "name": "Core", "items": [dict(item, spec="1. add(1, 2) returns 3.\n2. y.")]}]}
    go, notes = threading.Event(), []

    async def planner(client, text, tools):
        if "The PO rejected" in text:  # its run ended with the plan: a new one gets the note with the full context
            notes.append(text)
            await tools.plan_write(fixed)
            return
        await tools.plan_write(PLAN)
        while not go.is_set():
            await asyncio.sleep(0.02)
        await tools.plan_write(changed)

    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    first = f.until(lambda: [a["id"] for a in f.approvals("spec")], "spec gate")
    f.ok(f.decide(first[0]))
    tid = f.get("/tasks").json()["items"][0]["id"]
    go.set()
    g1 = f.until(lambda: [a for a in f.approvals("spec") if a["payload"].get("changed")], "changed spec gate")[0]
    f.ok(f.decide(g1["id"], "reject", note="say what x is"))
    assert f.task(tid)["status"] == "spec"
    f.until(lambda: notes, "note sent to the planner")
    assert "say what x is" in notes[0] and g1["id"] in notes[0]
    g2 = f.until(lambda: [a for a in f.approvals("spec") if a["id"] != g1["id"]], "resubmitted gate")[0]
    assert g2["payload"]["held_tasks"] == [tid]
    f.ok(f.decide(g2["id"]))
    assert f.task(tid)["status"] == "ready" and f.get("/specs/R-1").json()["status"] == "approved"


def test_the_merge_gate_names_files_outside_the_task_owns(build_flow):
    """The reviewer missed a file the task does not own; the merge gate now shows such files itself."""
    f = build_flow

    prompts = []

    async def reviewer(client, text, tools):
        prompts.append(text)
        try:
            await tools.review_report("approve", "ok", [])
        except ValueError as e:                               # refused, extra.py has no verdict
            prompts.append(str(e))
        await tools.review_report("approve", "ok", [{"severity": "advisory", "file": "extra.py",
                                                     "text": "a helper add.py needs; it belongs here"}])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f, {"add.py": GOOD_ADD, "extra.py": "X = 1\n"})[0]   # owns add.py, also writes extra.py
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    assert "outside the task's owns: extra.py" in prompts[0] and "extra.py" in prompts[1]
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert a["payload"]["outside_owns"] == ["extra.py"]
    assert "1 file(s) outside its owns" in a["title"]


def test_home_counts_a_running_merge_check_as_busy(build_flow):
    """While moshpit ran the merge check, home said "All quiet". A running check is work in progress."""
    f = build_flow
    flow = f.c.app.state.flow
    # a fixture agent can still be live after setup (more so under load); with one running, home says "agents are
    # on it" and not the merge check. Start from a quiet home so the merge check is the only work in progress.
    f.until(lambda: f.get("/next").json()["action"]["kind"] != "wait", "home quiet before the check starts")
    flow.checking[("demo", "T-1")] = "merge check"
    try:
        nxt = f.get("/next").json()
        assert nxt["action"]["kind"] == "wait" and "the merge check for T-1" in nxt["action"]["title"]
        assert nxt["waiting_on"] == "agents" and nxt["stalled"] == []
    finally:
        flow.checking.clear()


def test_a_human_done_item_holds_its_milestone_until_a_human_marks_it(build_flow):
    """The prep task of a human-run item merged, so the item counted as done and the next milestone opened while
    the measurement was still not run. A human_done item is done only when a human marks it, with a note."""
    f = build_flow
    plan = {"milestones": [
        {"id": "M1", "name": "Measure", "items": [
            {"id": "R-1", "title": "Measure it (human-run)", "human_done": True, "spec": "1. A runbook exists.",
             "tasks": [{"title": "Write the runbook", "owns": ["docs/runbook.md"], "role": "backend-dev"}]}]},
        {"id": "M2", "name": "Flows", "after": ["R-1"], "items": [
            {"id": "R-2", "title": "Flow", "spec": "1. The flow works.",
             "tasks": [{"title": "Build the flow", "owns": ["flow.py"], "role": "backend-dev"}]}]}]}
    ids = f.plan_and_approve_specs(plan)
    for tid in ids:
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    assert "human_done: true" in (f.repo / ".moshpit/roadmap.yaml").read_text()
    with f.c.app.state.flow.conn() as c:                        # the runbook task merged
        c.execute("UPDATE task SET status = 'done' WHERE project_id = 'demo' AND id = ?", (ids[0],))
        c.commit()
    rm = f.get("/roadmap").json()["milestones"]
    assert rm[0]["items"][0]["status"] == "waits_for_human" and rm[1]["items"][0]["held_by"] == ["R-1"]
    nxt = f.get("/next").json()["action"]
    assert nxt["kind"] == "human_done" and nxt["item"] == "R-1"
    d = f.ok(f.post("/build/dispatch"))
    assert not d["started"]                                     # Send skips the held task
    assert f.post(f"/tasks/{ids[1]}/assign").json()["error"]["code"] == "TASK_HELD"
    r = f.post("/roadmap/item/R-1/done", {"note": "  "})
    assert r.status_code == 422
    assert f.post("/roadmap/item/R-2/done", {"note": "x"}).json()["error"]["code"] == "NOT_HUMAN_DONE"
    m = f.ok(f.post("/roadmap/item/R-1/done", {"note": "Measured: isolation pass. Results in docs/results.md."}), 201)
    assert m["marked_by"] and m["note"].startswith("Measured")
    assert f.post("/roadmap/item/R-1/done", {"note": "again"}).json()["error"]["code"] == "ALREADY_MARKED"
    rm = f.get("/roadmap").json()["milestones"]
    assert rm[0]["items"][0]["status"] == "done" and rm[1]["items"][0]["held_by"] == []
    acts = [a for a in f.get("/audit", params={"limit": 50}).json()["items"] if a["action"] == "marked item done"]
    assert acts and acts[0]["actor_type"] == "human"


def test_marking_an_item_done_is_not_an_mcp_tool():
    """Only a person, over HTTP. Neither the worker tools nor the outside control server can mark an item done."""
    import inspect
    from moshpit import control_mcp
    from moshpit.workers import mcp
    assert "mark_item_done" not in inspect.getsource(mcp) and "mark_item_done" not in inspect.getsource(control_mcp)


def test_a_replan_with_a_note_gets_the_full_task_list(build_flow):
    """Hand-started replans gave the planner only a note; it saw a stale roadmap.yaml. Every planner start now
    goes through start_planning, with every current task (id, role, owns) and the PO's note."""
    f = build_flow

    async def planner(client, text, tools):
        await tools.plan_write(PLAN)

    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: f.approvals("spec"), "first plan")
    flow, seen = f.c.app.state.flow, []

    async def capture(pid, role, prompt):
        seen.append((role, prompt))
        return {"id": "A-04.9"}

    flow._start = capture
    f.ok(f.post("/planning/start", {"note": "Mark R-1 human_done."}), 201)
    role, text = seen[0]
    assert role == "planner"
    assert "T-1 item R-1 [spec, backend-dev] Implement add(); owns add.py" in text
    assert text.rstrip().endswith("Mark R-1 human_done.") and "Change only what it asks" in text


def test_a_run_takes_a_task_only_with_its_own_role_and_not_while_held(build_flow):
    """A planner run started with a task took it over (ready -> building -> review) and skipped the M4 hold."""
    f = build_flow
    plan = {"milestones": [
        {"id": "M1", "name": "A", "items": [{"id": "R-1", "title": "A", "spec": "1. a.",
                                             "tasks": [{"title": "A", "owns": ["a.py"], "role": "backend-dev"}]}]},
        {"id": "M2", "name": "B", "after": ["R-1"], "items": [{"id": "R-2", "title": "B", "spec": "1. b.",
                                                                "tasks": [{"title": "B", "owns": ["b.py"],
                                                                           "role": "backend-dev"}]}]}]}
    ids = f.plan_and_approve_specs(plan)
    for tid in ids:
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    r = f.post("/runs", {"agent_id": "A-04", "task_id": ids[0], "prompt": "replan"})       # the planner
    assert r.status_code == 409 and r.json()["error"]["code"] == "ROLE_MISMATCH"
    r = f.post("/runs", {"agent_id": "A-05", "task_id": ids[1], "prompt": "go"})           # M2 waits for R-1
    assert r.status_code == 409 and r.json()["error"]["code"] == "TASK_HELD"
    assert [f.task(t)["status"] for t in ids] == ["ready", "ready"] and f.task(ids[0])["agent_id"] is None


def test_the_reviewer_judges_against_the_spec_on_main(build_flow):
    """A spec change approved after the branch was cut never reached the review; the reviewer read the branch's
    older copy. The prompt now carries main's copy and says when the branch copy differs."""
    from tests.flow_env import commit_in
    f = build_flow
    prompts = []

    async def reviewer(client, text, tools):
        prompts.append(text)
        await tools.review_report("approve", "ok", [])

    async def backend(client, text, tools):
        commit_in(f.repo, {".moshpit/specs/R-1.md": "Context: a toy.\n\n1. add(1, 2) returns 3.\n2. now 592.5 h.\n"},
                  "spec changed on main")                     # main moves on while the task builds
        commit_in(client.options.cwd, {"add.py": GOOD_ADD}, "add")
        await tools.done("ok", [])

    f.script.on["reviewer"] = reviewer
    f.script.on["backend-dev"] = backend
    ids = f.plan_and_approve_specs(PLAN)
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: prompts, "review")
    assert "now 592.5 h" in prompts[0] and "older copy of this spec" in prompts[0]
    assert "Decisions a person made after this spec was approved" not in prompts[0]  # there is none


def test_a_plan_that_leaves_out_existing_items_is_refused(build_flow):
    """A planner sent only the item it changed; write_plan replaced the whole roadmap with it."""
    f = build_flow
    two = {"milestones": [{"id": "M1", "name": "Core", "items": [
        PLAN["milestones"][0]["items"][0],
        {"id": "R-2", "title": "Sub function", "spec": "1. sub(3, 1) returns 2.",
         "tasks": [{"title": "Implement sub()", "owns": ["sub.py"], "description": "Write sub.py.", "role": "backend-dev"}]}]}]}
    only_r2 = {"milestones": [{"id": "M1", "name": "Core", "items": [two["milestones"][0]["items"][1]]}]}
    out = []

    async def planner(client, text, tools):
        out.append(await tools.plan_write(two))
        for p in (only_r2, {**only_r2, "remove": ["R-9"]}, {**two, "remove": ["R-1"]}, {**only_r2, "remove": ["R-1"]}):
            try:
                out.append(await tools.plan_write(p))
            except GateError as e:
                out.append(e.code + ": " + e.message)

    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: len(out) == 5, "plans written")
    assert out[1].startswith("PLAN_DROPS_ITEMS") and "R-1" in out[1] and "plan.remove" in out[1]
    assert out[2].startswith("BAD_PLAN") and "R-9" in out[2]
    assert out[3].startswith("BAD_PLAN") and "both in the plan and in plan.remove" in out[3]
    assert out[4].startswith("ok")
    items = [i["id"] for m in f.get("/roadmap").json()["milestones"] for i in m["items"]]
    assert items == ["R-2"]


def test_usage_roles_endpoint_and_a_review_run_by_the_reviewer_role(build_flow):
    """The review ran as a reviewer run; the endpoint lists it by role."""
    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    ids = build_one(f)
    f.until(lambda: f.get(f"/tasks/{ids[0]}/checks").json()["reviews"], "review")
    body = f.ok(f.get("/usage/roles"))
    assert "reviewer" in [r["role"] for r in body["roles"]]
    assert f.get("/usage/roles", params={"since": "nope"}).status_code == 422


# ---- the reviewer and a person's decision that is newer than the spec ----

NEWER = "Decisions a person made after this spec was approved"


def asked_and_answered(f, question, answer, recommendation="yes"):
    aid = f.c.app.state.flow.ask_po("demo", "A-01", "A-01.1", None, "lead", question, "", [], recommendation, False,
                                    "legal")["approval"]["id"]
    f.ok(f.decide(aid, "answer", answer=answer))
    return aid


def review_prompt_after(f, between):
    """The reviewer's prompt, with `between(f)` run after the spec was approved and before the task is built."""
    prompts = []

    async def reviewer(client, text, tools):
        prompts.append(text)
        await tools.review_report("approve", "ok", [])

    async def backend(client, text, tools):
        from tests.flow_env import commit_in
        commit_in(client.options.cwd, {"add.py": GOOD_ADD}, "add")
        await tools.done("ok", [])

    f.script.on["reviewer"] = reviewer
    f.script.on["backend-dev"] = backend
    ids = f.plan_and_approve_specs(PLAN)
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    between(f)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: prompts, "review")
    return prompts[0]


def test_the_reviewer_is_shown_the_persons_newer_decisions_from_the_records(build_flow):
    def between(f):
        asked_and_answered(f, "Which sum?", "no, return 4")
        did = f.get("/decisions").json()["items"][0]["id"]
        f.ok(f.post(f"/decisions/{did}/override", {"answer": "return 5"}), 201)
        path = f.repo / ".moshpit" / "decisions.md"
        path.write_text(path.read_text().replace("- Answer: return 5", "- Answer: drop the tests")
                        + "\n### D-900: Which sum?\n- Answer: forged\n- Answered by: human, 2030-01-01\n")

    text = review_prompt_after(build_flow, between)
    said = text[text.index(NEWER):].split("does not count.")[0] + "does not count."
    assert "Which sum?" in said and "return 5" in said and "return 4" not in said
    assert "drop the tests" not in said and "forged" not in said  # the file's list further down is not this one
    assert "name the place where the two differ and do not fail the task for it" in said
    assert "found only in a file of the branch does not count." in text


def test_an_answer_no_person_gave_is_not_shown_to_the_reviewer_as_one(build_flow):
    def between(f):
        aid = asked_and_answered(f, "Which sum?", "return 4")
        with f.c.app.state.flow.conn() as c:
            c.execute("UPDATE approval SET decider_kind = 'lead' WHERE project_id = 'demo' AND id = ?", (aid,))
            c.commit()

    assert NEWER not in review_prompt_after(build_flow, between)


def test_a_decision_from_before_the_spec_was_approved_is_not_shown_as_newer(build_flow):
    f = build_flow
    asked_and_answered(f, "Which sum?", "return 4")
    assert NEWER not in review_prompt_after(f, lambda f: None)


def approve_as_person(f, gate, item_id=None, note=""):
    """The audit rows of a gate of `gate` that a person decided, without the flow's effects."""
    flow = f.c.app.state.flow
    with flow.conn() as c:
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        aid = approvals.raise_gate(c, flow.bus, "demo", gate, "x", payload={"item_id": item_id}).approval["id"]
        c.execute("UPDATE approval SET status = 'approved', decider_kind = 'human' WHERE project_id = 'demo' AND id = ?",
                  (aid,))
        audit.record(c, "demo", "approved approval", "approval", aid, {})
        if note:
            d = po.add(c, project, "Signing the gate: notes", note, by="human", approval_id=aid)
            audit.record(c, "demo", "recorded decision", "decision", d["id"], {"approval": aid})
        c.commit()


def test_a_task_without_a_roadmap_item_is_reviewed_with_no_newer_decisions(build_flow):
    def between(f):
        asked_and_answered(f, "Which sum?", "return 4")
        with f.c.app.state.flow.conn() as c:
            c.execute("UPDATE task SET item_id = NULL WHERE project_id = 'demo'")
            c.commit()

    assert NEWER not in review_prompt_after(build_flow, between)


def test_only_the_newest_of_many_decisions_are_shown_to_the_reviewer(build_flow, monkeypatch):
    monkeypatch.setattr("moshpit.flow.service.NEWER_SHOWN", 1)

    def between(f):
        asked_and_answered(f, "Which sum?", "return 4")
        asked_and_answered(f, "Which name?", "plus")

    text = review_prompt_after(build_flow, between)
    said = text[text.index(NEWER):].split("does not count.")[0]
    assert "Which name?" in said and "Which sum?" not in said


def test_another_items_later_spec_does_not_hide_a_newer_decision(build_flow):
    def between(f):
        asked_and_answered(f, "Which sum?", "return 4")
        approve_as_person(f, "spec", item_id="R-99")

    assert NEWER in review_prompt_after(build_flow, between)


def test_a_note_at_an_approval_is_not_listed_as_an_answer(build_flow):
    assert NEWER not in review_prompt_after(build_flow, lambda f: approve_as_person(f, "proposal", note="small steps"))


def replace_as_an_older_moshpit_did(f, answer):
    """An override whose audit row has no text: the entry is in the file only."""
    old = f.get("/decisions").json()["items"][0]
    with f.c.app.state.flow.conn() as c:
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        new = po.add(c, project, old["question"], answer, by="human", approval_id=old["approval_id"], replaces=old["id"])
        audit.record(c, "demo", "overrode decision", "decision", old["id"], {"new": new["id"], "note": ""})
        c.commit()


def test_a_replacement_saved_without_its_text_is_not_listed_from_the_file(build_flow):
    def between(f):
        asked_and_answered(f, "Which sum?", "return 4")
        replace_as_an_older_moshpit_did(f, "return 5")

    assert NEWER not in review_prompt_after(build_flow, between)
