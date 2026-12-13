"""MOSH-85: mobile by default. The findings logic runs in a real browser (skipped when there is none); the flow tests
fake the browser check."""

import functools
import http.server
import json
import threading

import pytest
import yaml

from moshpit import audit
from moshpit.flow import mobilecheck, po
from moshpit.flow.render import find_chrome
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, PLAN, builder
from tests.test_flow import build_flow, flow  # noqa: F401  (fixtures)

META = '<meta name="viewport" content="width=device-width, initial-scale=1">'
GOOD = f"<!doctype html><html><head>{META}<style>body{{margin:0;font-size:16px}}" \
       "a.b{display:inline-block;min-width:48px;min-height:48px}</style></head>" \
       "<body><p>Hello there</p><a class=b href='#'>Go</a><button style='min-width:48px;min-height:48px'>Ok</button></body></html>"
PAGES = {
    "/good": GOOD,
    "/wide": GOOD.replace("<p>", "<div style='width:700px;height:20px'>wide</div><p>"),
    "/small-button": GOOD.replace("<p>", "<button style='width:20px;height:20px'>x</button><p>"),
    "/tiny-text": GOOD.replace("<p>", "<p style='font-size:9px'>tiny</p><p>"),
    "/no-meta": GOOD.replace(META, ""),
    "/clipped": GOOD.replace("<p>", "<div style='width:50px;overflow:hidden;white-space:nowrap'>a very long clipped line</div><p>"),
}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("site")
    for path, html in PAGES.items():
        (root / (path.strip("/") + ".html")).write_text(html)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root))
    handler.log_message = lambda *a, **k: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield lambda name: f"http://127.0.0.1:{srv.server_address[1]}/{name}.html"
    srv.shutdown()


def kinds(res):
    return {f["kind"] for f in res["findings"]}


def check(site, name):
    pytest.importorskip("playwright")
    if not find_chrome():
        pytest.skip("no browser")
    return mobilecheck.check_pages([site(name)], "phone")


def test_a_good_page_has_no_findings(site):
    assert check(site, "good")["findings"] == []


@pytest.mark.parametrize("name,kind", [("wide", "horizontal-scroll"), ("wide", "past-right-edge"),
                                       ("small-button", "small-touch-target"), ("tiny-text", "small-text"),
                                       ("no-meta", "no-meta-viewport"), ("clipped", "clipped-text")])
def test_a_bad_page_is_found(site, name, kind):
    assert kind in kinds(check(site, name))


def test_the_script_prints_json(site, capsys):
    pytest.importorskip("playwright")
    if not find_chrome():
        pytest.skip("no browser")
    assert mobilecheck.main(["--viewport", "tablet", site("good")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["size"] == [820, 1180] and out["findings"] == []


# flow: the merge check ---------------------------------------------------------------------------

def plan(role, owns="add.py"):
    return {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": "R-1", "title": "Add function", "spec": "Context: a toy.\n\n1. add(1, 2) returns 3.",
         "tasks": [{"title": "Implement add()", "owns": [owns], "description": "Write add.py.", "role": role}]}]}]}


def to_review(f, role, owns="add.py"):
    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    f.script.on[role] = builder({owns: GOOD_ADD})
    ids = f.plan_and_approve_specs(plan(role, owns))
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(ids[0], "review")
    f.until(lambda: f.get(f"/tasks/{ids[0]}/checks").json()["reviews"], "review")
    return ids[0]


def settings(f, **cfg):
    p = f.repo / ".moshpit" / "project.yaml"
    data = yaml.safe_load(p.read_text())
    data.update(cfg)
    p.write_text(yaml.safe_dump(data))
    run_git(f.repo, "add", ".moshpit")
    run_git(f.repo, "commit", "-q", "-m", "settings")


CONFIG = {"mobile_check": {"start_command": "true", "url": "http://127.0.0.1:{port}/", "paths": ["/"]}}
FINDING = {"url": "http://x/", "kind": "horizontal-scroll", "where": "html", "detail": "page is 700px wide", "viewport": "phone"}


@pytest.fixture
def fake(monkeypatch):
    calls = []
    out = {"status": "pass", "message": "", "findings": []}

    def run_project(spec, worktree, timeout=0):
        calls.append(spec)
        return out
    monkeypatch.setattr(mobilecheck, "run_project", run_project)
    return calls, out


def test_a_failing_mobile_check_fails_the_merge_check_of_a_frontend_task(build_flow, fake):
    f, (calls, out) = build_flow, fake
    settings(f, **CONFIG)
    tid = to_review(f, "frontend-dev")
    out.update(status="fail", message="1 mobile finding(s)", findings=[FINDING])
    r = f.post(f"/tasks/{tid}/merge-request")
    err = r.json()["error"]
    assert r.status_code == 409 and err["code"] == "MERGE_CHECK"
    assert "mobile check fails" in err["message"] and "horizontal-scroll" in err["message"] and "[phone]" in err["message"]
    assert not f.approvals("merge") and calls[0]["viewports"] == ["phone"]
    out.update(status="pass", findings=[])
    assert f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["gate"] == "merge"


def test_a_designer_or_a_task_owning_ui_files_is_a_frontend_task():
    assert mobilecheck.is_frontend({"role_id": "designer"})
    assert mobilecheck.is_frontend({"role_id": "backend-dev", "owns": json.dumps(["ui/src/App.tsx"])})
    assert mobilecheck.is_frontend({"role_id": "backend-dev", "owns": ["web"]})
    assert not mobilecheck.is_frontend({"role_id": "backend-dev", "owns": ["src/ui_helpers.py"]})


def test_a_backend_task_is_not_checked(build_flow, fake):
    f, (calls, out) = build_flow, fake
    settings(f, **CONFIG)
    out.update(status="fail", findings=[FINDING])
    tid = to_review(f, "backend-dev")
    assert f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["gate"] == "merge"
    assert calls == []


def test_no_config_is_a_warning_not_a_blocker(build_flow, fake):
    f, (calls, out) = build_flow, fake
    tid = to_review(f, "frontend-dev")
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert calls == [] and any("not configured" in w for w in gate["payload"]["warnings"])


def test_no_browser_is_a_warning_not_a_failure(build_flow, monkeypatch):
    f = build_flow
    settings(f, **CONFIG)
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: None)
    tid = to_review(f, "frontend-dev")
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert gate["payload"]["warnings"] == ["mobile check skipped: no browser"]


DECISION = "### D-9: Desktop only?\n- Answer: Yes, an internal mobile-free tool, desktop only.\n- Kind: question\n"


def test_opt_out_with_a_live_decision_skips_the_check(build_flow, fake):
    f, (calls, out) = build_flow, fake
    (f.repo / ".moshpit" / "decisions.md").write_text(po.HEAD + "\n" + DECISION)
    settings(f, **CONFIG, mobile={"required": False, "decision": "D-9"})
    out.update(status="fail", findings=[FINDING])
    tid = to_review(f, "frontend-dev")
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert calls == [] and "warnings" not in gate["payload"]


def test_opt_out_without_a_valid_decision_is_ignored_and_audited(build_flow, fake):
    f, (calls, out) = build_flow, fake
    settings(f, **CONFIG, mobile={"required": False, "decision": "D-9"})  # D-9 does not exist
    out.update(status="fail", findings=[FINDING])
    tid = to_review(f, "frontend-dev")
    assert f.post(f"/tasks/{tid}/merge-request").status_code == 409
    assert len(calls) == 1
    assert "mobile opt-out ignored" in [a["action"] for a in f.get("/audit", params={"limit": 200}).json()["items"]]


def test_opt_out_needs_a_decision_about_mobile_that_is_not_replaced(tmp_path, conn):
    repo = tmp_path / "pr"
    (repo / ".moshpit").mkdir(parents=True)
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', ?, 't')", (str(repo),))
    conn.commit()
    project = {"id": "p", "repo_path": str(repo)}
    data = {"mobile": {"required": False, "decision": "D-9"}}
    dec = repo / ".moshpit" / "decisions.md"
    dec.write_text(po.HEAD + "\n" + DECISION.replace("mobile-free", "free").replace("Desktop only?", "Branches?")
                   .replace("desktop only", "keep them"))
    assert mobilecheck.opted_out(conn, project, data) is False  # does not mention mobile
    dec.write_text(po.HEAD + "\n" + DECISION + "- Replaced by: D-10\n")
    assert mobilecheck.opted_out(conn, project, data) is False  # replaced
    dec.write_text(po.HEAD + "\n" + DECISION)
    assert mobilecheck.opted_out(conn, project, data) is True
    assert mobilecheck.opted_out(conn, project, {"mobile": {"required": True}}) is False
    assert len([e for e in audit.list_events(conn, "p")[0] if e["action"] == "mobile opt-out ignored"]) == 2
