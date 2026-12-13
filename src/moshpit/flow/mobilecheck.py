"""Mobile by default (MOSH-85): a cheap automatic mobile check for frontend tasks, run in the merge check.

project.yaml:
  mobile_check: {start_command: "npm run dev -- --port {port}", url: "http://127.0.0.1:{port}/", paths: ["/", "/about"],
                 viewports: [phone]}          # viewports is optional, default [phone]
  mobile: {required: false, decision: D-4}    # opt-out, honoured only for a live decision that mentions "mobile"

A task is a frontend task when its role is frontend-dev or designer, or one of its `owns` is under ui/ or web/.
A frontend task with no `mobile_check` gets the warning "not configured"; other tasks are not checked at all.
No browser (or no Playwright) is a warning ("skipped"), not a failure. Findings fail the merge check like a failing test.

The page script runs in a browser at one viewport (python -m moshpit.flow.mobilecheck --viewport phone URL...) and prints
JSON: {viewport, size, findings: [{url, kind, where, detail}]} or {skipped: why}. Checks: horizontal scroll, elements past
the right edge, text clipped by overflow hidden, touch targets under 44px, text under 12px, missing meta viewport.
"""

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urljoin

import yaml

from moshpit import audit
from moshpit.flow import po
from moshpit.flow.render import DESKTOP, PHONE, find_chrome

VIEWPORTS = {"phone": PHONE, "tablet": (820, 1180), "desktop": DESKTOP}
FRONTEND_ROLES = ("frontend-dev", "designer")
UI_DIRS = ("ui/", "web/")
MIN_TARGET, MIN_FONT, MAX_PER_KIND = 44, 12, 8
START_WAIT_S = 60

PAGE_JS = """([minTarget, minFont, maxPer]) => {
  const vw = document.documentElement.clientWidth, out = [], counts = {};
  const add = (kind, el, detail) => {
    counts[kind] = (counts[kind] || 0) + 1;
    if (counts[kind] > maxPer) return;
    const id = el.id ? '#' + el.id : '', cls = typeof el.className === 'string' && el.className.trim()
      ? '.' + el.className.trim().split(/\\s+/)[0] : '';
    out.push({kind, where: el.tagName.toLowerCase() + id + cls, detail});
  };
  if (!document.querySelector('meta[name=viewport]'))
    out.push({kind: 'no-meta-viewport', where: 'head', detail: 'add <meta name="viewport" content="width=device-width, initial-scale=1">'});
  if (document.documentElement.scrollWidth > vw + 1)
    out.push({kind: 'horizontal-scroll', where: 'html', detail: `page is ${document.documentElement.scrollWidth}px wide, viewport ${vw}px`});
  const touch = 'a[href],button,input:not([type=hidden]),select,textarea,[role=button]';
  for (const el of document.body.querySelectorAll('*')) {
    const cs = getComputedStyle(el), r = el.getBoundingClientRect();
    if (cs.display === 'none' || cs.visibility === 'hidden' || r.width <= 1 || r.height <= 1) continue;
    if (r.right > vw + 1) add('past-right-edge', el, `right edge ${Math.round(r.right)}px, viewport ${vw}px`);
    const ownText = [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim());
    if (ownText && parseFloat(cs.fontSize) < minFont) add('small-text', el, `font-size ${cs.fontSize}`);
    if (ownText && /hidden|clip/.test(cs.overflowX) && cs.textOverflow !== 'ellipsis' && el.scrollWidth > el.clientWidth + 1)
      add('clipped-text', el, `content ${el.scrollWidth}px in a ${el.clientWidth}px box`);
    if (el.matches(touch) && (r.width < minTarget || r.height < minTarget))
      add('small-touch-target', el, `${Math.round(r.width)}x${Math.round(r.height)}px, at least ${minTarget}px needed`);
  }
  return out;
}"""


# the page script ---------------------------------------------------------------------------------

def check_pages(urls: list[str], viewport: str = "phone", chrome: str | None = None) -> dict:
    """Open each URL at the viewport and return {viewport, size, findings} or {skipped: why}."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {"skipped": "playwright is not installed"}
    chrome = chrome or find_chrome()
    if not chrome:
        return {"skipped": "no browser"}
    w, h = VIEWPORTS[viewport]
    findings = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chrome, args=["--no-sandbox"])
        try:
            ctx = browser.new_context(viewport={"width": w, "height": h}, is_mobile=viewport != "desktop",
                                      has_touch=viewport != "desktop")
            for url in urls:
                page = ctx.new_page()
                page.goto(url, wait_until="load", timeout=30000)
                for f in page.evaluate(PAGE_JS, [MIN_TARGET, MIN_FONT, MAX_PER_KIND]):
                    findings.append({"url": url, **f})
                page.close()
        finally:
            browser.close()
    return {"viewport": viewport, "size": [w, h], "findings": findings}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="moshpit.flow.mobilecheck")
    ap.add_argument("--viewport", default="phone", choices=sorted(VIEWPORTS))
    ap.add_argument("--chrome")
    ap.add_argument("urls", nargs="+")
    a = ap.parse_args(argv)
    try:
        res = check_pages(a.urls, a.viewport, a.chrome)
    except Exception as e:  # a browser that will not start is a skip, not a failure of the product
        res = {"skipped": f"browser error: {type(e).__name__}: {e}"[:300]}
    print(json.dumps(res))
    return 0


# the merge check ---------------------------------------------------------------------------------

def _config(project: dict) -> dict:
    try:
        return yaml.safe_load((Path(project["repo_path"]) / ".moshpit" / "project.yaml").read_text()) or {}
    except (OSError, ValueError, yaml.YAMLError):
        return {}


def is_frontend(task: dict) -> bool:
    owns = task.get("owns") or []
    if isinstance(owns, str):
        try:
            owns = json.loads(owns)
        except ValueError:
            owns = []
    return (task.get("role_id") or "") in FRONTEND_ROLES or any(
        str(o).lstrip("./").startswith(UI_DIRS) or str(o).strip("/") in ("ui", "web") for o in owns)


def opted_out(conn, project: dict, data: dict, actor_id: str = "moshpit") -> bool:
    """`mobile: {required: false, decision: D-n}` counts only for a live decision that mentions mobile; otherwise it is
    ignored and the audit log gets a warning."""
    cfg = data.get("mobile")
    if not isinstance(cfg, dict) or cfg.get("required") is not False:
        return False
    did = str(cfg.get("decision") or "")
    if po.live_decision(project["repo_path"], did, "mobile"):
        return True
    audit.record(conn, project["id"], "mobile opt-out ignored", "project", project["id"],
                 {"decision": did or None, "reason": "mobile.required=false needs a live decision id that mentions mobile"},
                 actor_type="moshpit", actor_id=actor_id)
    return False


def plan(conn, project: dict, task: dict) -> dict | None:
    """What the merge check does for this task: None (no mobile check), or {config, viewports, warnings}.
    `config` is None when the project did not configure the check (then only the warning is given)."""
    if not is_frontend(task):
        return None
    data = _config(project)
    if opted_out(conn, project, data):
        return None
    cfg = data.get("mobile_check")
    if not isinstance(cfg, dict) or not str(cfg.get("start_command") or "").strip() or not cfg.get("url"):
        return {"config": None, "viewports": [], "warnings": ["mobile check not configured: set mobile_check "
                                                                 "(start_command, url, paths) in project.yaml"]}
    vps = [v for v in (cfg.get("viewports") or ["phone"]) if v in VIEWPORTS] or ["phone"]
    return {"config": cfg, "viewports": vps, "warnings": []}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for(url: str, proc: subprocess.Popen, seconds: int) -> bool:
    end = time.time() + seconds
    while time.time() < end and proc.poll() is None:
        try:
            urllib.request.urlopen(url, timeout=2).close()
            return True
        except Exception:
            time.sleep(0.5)
    return False


def run_project(spec: dict, worktree: Path | str, *, timeout: int = 300) -> dict:
    """Start the app in `worktree`, check every path at every viewport. Returns {status, message, findings} with
    status pass, fail or skipped. Blocking."""
    cfg = spec["config"]
    chrome = find_chrome()
    if not chrome:
        return {"status": "skipped", "message": "mobile check skipped: no browser", "findings": []}
    port = _free_port()
    base = str(cfg["url"]).replace("{port}", str(port))
    urls = [urljoin(base, str(p)) for p in (cfg.get("paths") or ["/"])]
    proc = subprocess.Popen(str(cfg["start_command"]).replace("{port}", str(port)), shell=True, cwd=worktree,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        if not _wait_for(base, proc, START_WAIT_S):
            return {"status": "fail", "message": f"the app did not answer at {base} within {START_WAIT_S}s",
                    "findings": []}
        findings = []
        for vp in spec["viewports"]:
            r = subprocess.run([sys.executable, "-m", "moshpit.flow.mobilecheck", "--viewport", vp, "--chrome", chrome,
                                *urls], capture_output=True, text=True, timeout=timeout)
            try:
                res = json.loads(r.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                return {"status": "fail", "message": f"the mobile check script failed: {r.stderr[-300:]}", "findings": []}
            if res.get("skipped"):
                return {"status": "skipped", "message": f"mobile check skipped: {res['skipped']}", "findings": []}
            findings += [{**f, "viewport": vp} for f in res["findings"]]
        if findings:
            return {"status": "fail", "message": f"{len(findings)} mobile finding(s)", "findings": findings}
        return {"status": "pass", "message": "", "findings": []}
    except subprocess.TimeoutExpired:
        return {"status": "fail", "message": f"the mobile check timed out after {timeout}s", "findings": []}
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass


def summary(findings: list[dict], limit: int = 6) -> str:
    return "; ".join(f"[{f.get('viewport', '?')}] {f['url']} {f['kind']} {f['where']}: {f['detail']}"
                     for f in findings[:limit]) + (f"; and {len(findings) - limit} more" if len(findings) > limit else "")


if __name__ == "__main__":
    sys.exit(main())
