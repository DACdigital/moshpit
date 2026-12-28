"""Mobile by default: a cheap automatic mobile check for frontend tasks, run in the merge check.

project.yaml:
  mobile_check: {start_command: "npm run dev -- --port {port}", url: "http://127.0.0.1:{port}/", paths: ["/", "/about"],
                 viewports: [phone]}          # viewports is optional, default [phone]
                 # start_command is an offer: it runs only after the operator accepted it (moshpit.commands)
  mobile: {required: false, decision: D-4}    # opt-out, honoured only for a live decision that mentions "mobile"

A task is a frontend task when its role is frontend-dev or designer, or one of its `owns` is under ui/ or web/.
A frontend task with no `mobile_check` gets the warning "not configured"; other tasks are not checked at all.
No browser (or no Playwright) is a warning ("skipped"), not a failure. Findings fail the merge check like a failing test.

The page script runs in a browser at one viewport (python -m moshpit.flow.mobilecheck --viewport phone URL...) and prints
JSON: {viewport, size, findings: [{url, kind, where, detail}]} or {skipped: why}.

In a run the app and the check are in two sandboxes (sandbox.run_beside): `--drive` starts both, `--check` is the second.
The result comes only from the checker: one line that carries the number moshpit made for this run. Checks: horizontal scroll, elements past
the right edge (not inside a clipping or scrolling box or an off-canvas drawer), text clipped by overflow hidden, touch targets under 44px, text under 12px, missing meta viewport.
"""

import argparse
import contextlib
import json
import logging
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import yaml

from moshpit import audit, commands, sandbox
from moshpit.flow import po
from moshpit.flow.render import DESKTOP, PHONE, find_chrome
from moshpit.privacy import agent_text, short_reason
from moshpit.safe_read import read_text_safe

log = logging.getLogger(__name__)

VIEWPORTS = {"phone": PHONE, "tablet": (820, 1180), "desktop": DESKTOP}
FRONTEND_ROLES = ("frontend-dev", "designer")
UI_DIRS = ("ui/", "web/")
MIN_TARGET, MIN_FONT, MAX_PER_KIND = 44, 12, 8
MAX_TEXT, MAX_FINDINGS_PER_PAGE = 300, 100  # a page chooses its texts and throws its errors: both are cut
START_WAIT_S = 60
STOP_GRACE_S = 5
LOG_LINES = 40
LOG_BYTES = 16_384  # of the app's output: all that is ever held of it
MOVE_WAIT_MS, MOVE_STEP_MS = 30_000, 100  # for a navigation the page started itself; as long as for the first one
OPT_OUT_WORDS = ("not required", "desktop only", "desktop-only", "opt out", "opt-out")
LOOPBACK = ("127.0.0.1", "localhost")

PAGE_JS = """([minTarget, minFont, maxPer, narrow]) => {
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
  const paints = (cs) => /paint|strict|content/.test(cs.contain) || cs.contentVisibility === 'auto';  // clips content
  const clipX = (cs) => /hidden|clip|auto|scroll/.test(cs.overflowX) || paints(cs);
  const offCanvas = (el) => {
    const r = el.getBoundingClientRect();
    return r.left >= vw || r.right <= 0;
  };
  const parked = (cs) => cs.transform !== 'none' || cs.translate !== 'none'
    || /fixed|absolute|sticky/.test(cs.position);  // a plain relative box pushed off by left or margin stays flagged
  const inDrawer = (el) => {  // in a closed drawer: a fixed, absolute or sticky box, or one transformed or translated, parked off screen
    for (let a = el; a && a !== document.body; a = a.parentElement)
      if (offCanvas(a) && parked(getComputedStyle(a))) return true;
    return false;
  };
  const hiddenTree = (el) => {
    if (el.closest('[aria-hidden=true],[inert]')) return true;
    for (let a = el; a && a !== document.documentElement; a = a.parentElement)
      if (getComputedStyle(a).opacity === '0') return true;
    return false;
  };
  const clipped = (el) => {  // clipped or scrolled by an ancestor (below body), or inside a closed drawer
    if (inDrawer(el)) return true;
    const abs = getComputedStyle(el).position === 'absolute';
    let op = abs ? el.offsetParent : null;  // the browser names the containing block; null or body: nothing below clips it
    if (op === undefined) {  // SVG and MathML have no offsetParent: ask an HTML probe next to the element
      const p = document.createElement('mobilecheck-probe');  // a tag like i:empty misses; important inline styles beat page rules
      p.style.setProperty('position', 'absolute', 'important');
      p.style.setProperty('display', 'block', 'important');
      el.before(p);
      op = p.offsetParent;
      p.remove();
    }
    for (let a = el; a && a !== document.body; a = a.parentElement) {
      const cs = getComputedStyle(a);
      if (a !== el && clipX(cs) && (!abs || a === op || a.contains(op))) return true;
    }
    return false;
  };
  const all = [...document.body.querySelectorAll('*')].filter((el) => {
    const cs = getComputedStyle(el), r = el.getBoundingClientRect();
    return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 1 && r.height > 1
      && r.right > 0 && r.bottom > 0 && !hiddenTree(el);
  });
  const touch = 'a[href],button,input:not([type=hidden]),select,textarea,[role=button]';
  const rectOf = (el) => {
    const l = el.matches('input[type=checkbox],input[type=radio]') && el.labels && el.labels[0];
    return (l || el).getBoundingClientRect();  // the label is the target of a checkbox or radio
  };
  const targets = all.filter((el) => el.matches(touch));
  const dist = (r, q) => Math.hypot(Math.max(q.left - r.x, 0, r.x - q.right), Math.max(q.top - r.y, 0, r.y - q.bottom));
  const inText = (el) => {  // an inline link inside a block that has more text (WCAG 2.5.8 inline exception)
    if (el.tagName !== 'A' || getComputedStyle(el).display !== 'inline') return false;
    let b = el.parentElement;
    while (b && getComputedStyle(b).display === 'inline') b = b.parentElement;
    if (!b) return false;
    let rest = b.textContent;  // prose has words outside its links and buttons; a row of links has only separators
    for (const t of b.querySelectorAll(touch)) rest = rest.replace(t.textContent, '');
    return /[\\p{L}\\p{N}]/u.test(rest);
  };
  for (const el of all) {
    const cs = getComputedStyle(el), r = el.getBoundingClientRect();
    if (r.right > vw + 1 && !clipped(el)) add('past-right-edge', el, `right edge ${Math.round(r.right)}px, viewport ${vw}px`);
    if (!narrow) continue;
    const ownText = [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim());
    if (ownText && parseFloat(cs.fontSize) < minFont) add('small-text', el, `font-size ${cs.fontSize}`);
    if (ownText && /hidden|clip/.test(cs.overflowX) && cs.textOverflow !== 'ellipsis' && el.scrollWidth > el.clientWidth + 1)
      add('clipped-text', el, `content ${el.scrollWidth}px in a ${el.clientWidth}px box`);
    if (!targets.includes(el) || inDrawer(el) || inText(el)) continue;
    const t = rectOf(el);
    if (t.width >= minTarget && t.height >= minTarget) continue;
    const c = {x: t.left + t.width / 2, y: t.top + t.height / 2};
    const lonely = !targets.some((o) => o !== el && !o.contains(el) && !el.contains(o) && dist(c, rectOf(o)) < 24);
    if (t.width >= 24 && t.height >= 24 && lonely) continue;  // WCAG 2.5.8 spacing exception
    add('small-touch-target', el, `${Math.round(t.width)}x${Math.round(t.height)}px, at least ${minTarget}px needed`);
  }
  const shown = all.some((el) => (el.matches('img,svg,canvas,video,input,button,iframe,select,textarea')
    || [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())));
  if (!shown) out.push({kind: 'empty-page', where: 'body', detail: 'nothing is visible: an empty page or an unrendered app shell'});
  return out;
}"""


def _collect_into(errors: list[str]) -> Callable[[Any], None]:
    """A pageerror handler that keeps the first 200 characters of each error in `errors`."""
    return lambda e: errors.append(str(e)[:200])


def _load_failure(url: str, why: str) -> dict:
    detail = f"page did not load: {agent_text(why)}"[:300]
    return {"url": url, "kind": "page-load-failed", "where": "page", "detail": detail}


def _offsite(url: str, target: str) -> dict:
    return {"url": url, "kind": "offsite-redirect", "where": "page",
            "detail": f"the page redirects to another host: {target}"[:300]}


def _cut(finding: dict) -> dict:
    """The known keys only, each one line of at most MAX_TEXT characters."""
    return {k: " ".join(str(finding.get(k, "")).split())[:MAX_TEXT] for k in ("url", "kind", "where", "detail")}


def _off_loopback(navs: list) -> str | None:
    """The first of the page's own navigations that left loopback."""
    return next((r.url for r in navs if urlparse(r.url).hostname not in LOOPBACK), None)


def _watch(page) -> tuple[list, set]:
    """The navigations the page itself asks for, and those of them that have not ended. A page can move on after it
    has loaded (a meta refresh, a Refresh header, a script), to a target that answers late or never."""
    navs: list = []
    going: set = set()

    def asked(request) -> None:
        web = urlparse(request.url).scheme in ("http", "https")  # a mailto:, tel: or app link leaves the page where it is
        if web and request.is_navigation_request() and request.frame == page.main_frame:
            navs.append(request)
            going.add(request)

    page.on("request", asked)
    page.on("requestfinished", going.discard)
    page.on("requestfailed", going.discard)
    return navs, going


def _wait_for_moves(page, going: set) -> None:
    """Wait, at most MOVE_WAIT_MS, until no navigation is under way: a page that is about to go can not be looked at."""
    for _ in range(MOVE_WAIT_MS // MOVE_STEP_MS):
        if not going:
            return
        page.wait_for_timeout(MOVE_STEP_MS)


# the page script ---------------------------------------------------------------------------------

def check_pages(urls: list[str], viewport: str = "phone", chrome: str | None = None,
                on_page: Callable[[str, list[dict]], None] | None = None) -> dict:
    """Open each URL at the viewport and return {viewport, size, findings} or {skipped: why}. Only a browser that
    cannot start is a skip; a page that fails to load, answers 4xx/5xx, redirects to another host or throws a
    script error is a finding. `on_page` is called with each page's findings as soon as the page is done."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {"skipped": "playwright is not installed"}
    chrome = chrome or find_chrome()
    if not chrome:
        return {"skipped": "no browser"}
    w, h = VIEWPORTS[viewport]
    findings: list[dict] = []
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(executable_path=chrome, args=["--no-sandbox"])
        except Exception as e:
            return {"skipped": f"the browser did not start: {type(e).__name__}"}
        try:
            ctx = browser.new_context(viewport={"width": w, "height": h}, is_mobile=viewport != "desktop",
                                      has_touch=viewport != "desktop")
            for url in urls:
                page = ctx.new_page()
                before = len(findings)
                errors: list[str] = []
                page.on("pageerror", _collect_into(errors))
                navs, going = _watch(page)
                try:
                    resp = page.goto(url, wait_until="load", timeout=30000)
                    if resp is not None:
                        offsite = None
                        req = resp.request
                        while req is not None:  # every hop must stay on loopback: a chain that left and came back left too
                            if urlparse(req.url).hostname not in LOOPBACK:  # a redirect must not lead to another host
                                offsite = req.url
                                break
                            req = req.redirected_from  # type: ignore[assignment]  # the walk ends at None; the loop stops there
                        if offsite is not None:
                            findings.append(_offsite(url, offsite))
                            continue
                    if resp is not None and resp.status >= 400:
                        findings.append(_load_failure(url, f"HTTP {resp.status}"))
                        continue
                    try:
                        page.wait_for_load_state("networkidle", timeout=5000)
                    except Exception:
                        page.wait_for_timeout(1000)
                    if going:
                        _wait_for_moves(page, going)
                        page.wait_for_load_state("load")
                    landed = urlparse(page.url)
                    if landed.hostname not in LOOPBACK:  # a client-side redirect (meta refresh, Refresh header, script) lands elsewhere after load
                        why = (f"the page redirects to another host: {page.url}" if landed.scheme in ("http", "https")
                               else "the page redirects to another host, which could not be reached")  # page.url is chrome-error:// then, not the target
                        findings.append({"url": url, "kind": "offsite-redirect", "where": "page", "detail": why[:300]})
                        continue
                    if away := _off_loopback(navs):  # asked for, whether or not it has arrived
                        findings.append(_offsite(url, away))
                        continue
                    if going:
                        findings.append(_load_failure(url, "it keeps moving on or does not answer"))
                        continue
                    last = navs[-1].response() if navs else None  # of the page it landed on
                    if last is not None and last.status >= 400:
                        findings.append(_load_failure(url, f"HTTP {last.status}"))
                        continue
                    for msg in errors:
                        findings.append(_load_failure(url, f"script error: {msg}"))
                    for f in page.evaluate(PAGE_JS, [MIN_TARGET, MIN_FONT, MAX_PER_KIND, w < 1024]):
                        findings.append({"url": url, **f})
                except Exception as e:
                    if away := _off_loopback(navs):  # it moved on while it was being looked at
                        findings.append(_offsite(url, away))
                        continue
                    findings.append(_load_failure(url, f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"))
                finally:
                    page.close()
                    findings[before:] = [_cut(f) for f in findings[before:][:MAX_FINDINGS_PER_PAGE]]
                    if on_page:
                        on_page(url, findings[before:])
        finally:
            browser.close()
    return {"viewport": viewport, "size": [w, h], "findings": findings}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="moshpit.flow.mobilecheck")
    ap.add_argument("--viewport", default="phone", choices=sorted(VIEWPORTS))
    ap.add_argument("--chrome")
    ap.add_argument("--drive", help="JSON job: start the app's sandbox, run the check beside it, stop the app")
    ap.add_argument("--check", action="store_true", help="check the pages of the JSON job on stdin")
    ap.add_argument("urls", nargs="*")
    a = ap.parse_args(argv)
    if a.drive or a.check:
        job: dict = {}
        try:
            job = json.loads(sys.stdin.readline())
            if a.drive:
                return drive({**json.loads(a.drive), **job})
            res = check_job(job)
        except Exception as e:
            log.warning("the mobile check broke: %s: %s", type(e).__name__, e)
            res = {"status": "fail", "message": f"the mobile check broke: {type(e).__name__}", "findings": []}
        print(json.dumps({**res, "nonce": job.get("nonce")}))
        return 0
    if not a.urls:
        ap.error("urls are required")
    try:
        res = check_pages(a.urls, a.viewport, a.chrome)
    except Exception as e:  # the check itself broke after the browser started: a failure, not a skip
        res = {"viewport": a.viewport, "findings": [_load_failure(a.urls[0], f"{type(e).__name__}: {e}")]}
    print(json.dumps(res))
    return 0


# the merge check ---------------------------------------------------------------------------------

def _config(project: dict) -> dict:
    try:
        return yaml.safe_load(read_text_safe(Path(project["repo_path"]) / ".moshpit" / "project.yaml")) or {}
    except (OSError, ValueError, yaml.YAMLError):
        return {}


def check_url(repo: str) -> str | None:
    """The `mobile_check` url of the project.yaml in `repo`, or None."""
    cfg = _config({"repo_path": repo}).get("mobile_check")
    return str(cfg["url"]) if isinstance(cfg, dict) and cfg.get("url") else None


def address(project: dict, port: int) -> str | None:
    """The `url` of the project file with this port, for a person to open: only an http address of this computer that
    takes the port."""
    cfg = _config(project).get("mobile_check")
    url = str(cfg.get("url") or "") if isinstance(cfg, dict) else ""
    if "{port}" not in url:
        return None
    try:
        base, _ = loopback_urls({"url": url}, port)
    except ValueError:
        return None
    return base if urlparse(base).scheme in ("http", "https") else None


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
    if po.live_decision(project["repo_path"], did, r"\bmobile\b", OPT_OUT_WORDS):
        return True
    audit.record(conn, project["id"], "mobile opt-out ignored", "project", project["id"],
                 {"decision": did or None, "reason": "mobile.required=false needs a live decision id that mentions mobile"},
                 actor_type="moshpit", actor_id=actor_id)
    return False


NOT_CONFIGURED = {"config": None, "viewports": [], "warnings": ["mobile check not configured: set mobile_check "
                                                                "(start_command, url, paths) in project.yaml"]}


def plan(conn, project: dict, task: dict) -> dict | None:
    """What the merge check does for this task: None (no mobile check), or {config, viewports, warnings, offers_command}.
    `config` is None when the project did not configure the check (then only the warning is given). The text of the
    start command stays out: checks.merge_commands adds the accepted one as `start`."""
    if not is_frontend(task):
        return None
    data = _config(project)
    if opted_out(conn, project, data):
        return None
    cfg = data.get("mobile_check")
    if not isinstance(cfg, dict) or not cfg.get("url"):
        return NOT_CONFIGURED
    offers = bool(str(cfg.get("start_command") or "").strip())
    cfg = {k: v for k, v in cfg.items() if k != "start_command"}
    vps = [v for v in (cfg.get("viewports") or ["phone"]) if v in VIEWPORTS] or ["phone"]
    return {"config": cfg, "viewports": vps, "warnings": [], "offers_command": offers}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for(url: str, proc: subprocess.Popen, seconds: int) -> bool:
    """The seconds count awake computer time only (time.monotonic): a sleep of the computer does not end the wait early."""
    end = time.monotonic() + seconds
    while time.monotonic() < end and proc.poll() is None:
        try:
            urllib.request.urlopen(url, timeout=2).close()
            return True
        except Exception:
            time.sleep(0.5)
    return False


def loopback_urls(cfg: dict, port: int) -> tuple[str, list[str]]:
    base = str(cfg["url"]).replace("{port}", str(port))
    if urlparse(base).hostname not in LOOPBACK:
        raise ValueError("mobile_check url must be on 127.0.0.1 or localhost")
    paths = [str(p) for p in (cfg.get("paths") or ["/"])]
    if any("\\" in p or any(ord(c) < 32 or ord(c) == 127 for c in p) for p in paths):
        raise ValueError("mobile_check paths must not contain a backslash or a control character")  # a browser reads them differently: a backslash is a slash, a tab or a newline is removed
    if any("://" in p or p.strip().startswith("//") for p in paths):  # spaces stripped first: a browser strips them too
        raise ValueError("mobile_check paths must be paths, not absolute URLs")
    urls = [urljoin(base, p) for p in paths]
    if any(urlparse(u).hostname not in LOOPBACK for u in urls):  # a path may resolve elsewhere, e.g. "foo:bar"
        raise ValueError("mobile_check paths must stay on 127.0.0.1 or localhost")
    return base, urls


def _stop(proc: subprocess.Popen) -> None:
    """SIGTERM the process group, wait up to STOP_GRACE_S, then SIGKILL the group and reap the child. The grace counts
    awake computer time only (time.monotonic): a sleep of the computer does not end it early."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass
    end = time.monotonic() + STOP_GRACE_S
    while time.monotonic() < end:
        proc.poll()  # reaps the shell, so the group probe below sees only live members
        try:
            os.killpg(proc.pid, 0)
        except OSError:
            break
        time.sleep(0.1)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    proc.wait()


def keep_tail(stream, tail: bytearray) -> None:
    """Read `stream` to its end, holding only its last LOG_BYTES bytes in `tail`."""
    while chunk := stream.read1(65536):
        tail += chunk
        del tail[:-LOG_BYTES]


def run_project(spec: dict, worktree: Path | str, *, repo: Path | str | None = None, timeout: int = 300) -> dict:
    """Start the app in `worktree`, check every path at every viewport. Returns {status, message, findings} with
    status pass, fail or skipped (and start_failed: True when the app did not start). A 4xx at `url` counts as "did
    not answer". `timeout` is one overall budget for the check phase, all viewports together. Blocking."""
    cfg = spec["config"]
    chrome = find_chrome()
    if not chrome:
        return {"status": "skipped", "message": "mobile check skipped: no browser", "findings": []}
    port = _free_port()
    try:
        base, urls = loopback_urls(cfg, port)
    except ValueError as e:
        return {"status": "fail", "message": str(e), "findings": [], "start_failed": True}
    start = commands.substitute(spec["start"], {"port": str(port)})
    nonce = secrets.token_hex(16)  # the app never sees it: it goes to the two moshpit processes on their stdin
    job = {"nonce": nonce, "urls": urls, "viewports": spec["viewports"], "chrome": chrome, "timeout": timeout}
    total = START_WAIT_S + timeout + STOP_GRACE_S + 10  # one overall timeout for the check phase, all viewports
    # `-I` keeps the cwd, PYTHONPATH and user site off sys.path, and the moshpit package comes from moshpit's own
    # install (given by path, not found by `-m`): an agent writes the worktree, so a moshpit/flow/mobilecheck.py
    # committed there is never imported.
    install = str(Path(__file__).resolve().parents[2])
    driver = [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); from moshpit.flow.mobilecheck "
              "import main; sys.exit(main(sys.argv[2:]))", install]
    r = sandbox.run_beside(
        start, [*driver, "--check"], lambda boxes: [*driver, "--drive", json.dumps({**boxes, "base": base})],
        kind="mobile", cwd=worktree, timeout=total, repo=repo, input_data=(json.dumps(job) + "\n").encode(),
        # moshpit's own trees are for the checker alone: the app is the project's code
        check_ro=[*sandbox.python_runtime(), Path(chrome).resolve().parent])
    if r.limit == "timeout":
        return {"status": "fail", "message": f"the mobile check timed out after {timeout}s", "findings": []}
    if r.limit:
        return {"status": "fail", "message": f"the mobile check did not run: {r.reason}", "findings": [],
                "start_failed": True}
    result = _result(r.stdout, nonce)
    if result is None:
        last = short_reason((r.stderr.strip().splitlines() or [""])[-1])  # the error line, never the whole output
        return {"status": "fail", "message": f"the mobile check script failed: {last}", "findings": []}
    return result


def _findings(findings: object) -> bool:
    return isinstance(findings, list) and all(
        isinstance(f, dict) and {"url", "kind", "where", "detail"} <= f.keys() for f in findings)


def _result(output: str, nonce: str) -> dict | None:
    """The result of a run, or None: exactly one line, with this run's number and the shape of a result."""
    lines = output.strip().splitlines()
    if len(lines) != 1:
        return None
    try:
        res = json.loads(lines[0])
    except ValueError:
        return None
    if not isinstance(res, dict) or res.pop("nonce", None) != nonce:
        return None
    if res.get("status") not in ("pass", "fail", "skipped") or not isinstance(res.get("message"), str):
        return None
    if not _findings(res.get("findings")):
        return None
    return res


def check_job(job: dict) -> dict:
    """Runs in the checker's sandbox: check every path at every viewport."""
    os.chdir("/")  # nothing of the worktree is read from here on
    findings = []
    for vp in job["viewports"]:

        def done(url: str, found: list[dict], viewport: str = vp) -> None:  # for a check that runs out of time
            line = {"nonce": job["nonce"], "done": url, "findings": [{**f, "viewport": viewport} for f in found]}
            with contextlib.suppress(OSError):  # the browser's driver leaves this pipe non-blocking: a long line needs it
                os.set_blocking(2, True)
            with contextlib.suppress(OSError):  # progress is a help, and never breaks the check
                sys.stderr.write(f"\n{json.dumps(line)}\n")  # on a line of its own, whatever else was written there
                sys.stderr.flush()

        res = check_pages(job["urls"], vp, job["chrome"], on_page=done)
        if res.get("skipped"):
            return {"status": "skipped", "message": f"mobile check skipped: {res['skipped']}", "findings": []}
        findings += [{**f, "viewport": vp} for f in res["findings"]]
    if findings:
        return {"status": "fail", "message": f"{len(findings)} mobile finding(s)", "findings": findings}
    return {"status": "pass", "message": "", "findings": []}


def _progress(line: str, nonce: str) -> list[dict] | None:
    """The findings of one finished page, or None for any other line."""
    try:
        said = json.loads(line)
    except ValueError:
        return None
    if not isinstance(said, dict) or said.get("nonce") != nonce or "done" not in said:
        return None
    return said["findings"] if _findings(said.get("findings")) else None


def drive(job: dict) -> int:
    """Runs outside both sandboxes: start the app's, wait for the app, run the checker's, stop the app. It prints the
    output of a check that ended by itself, or a failure of its own."""
    def fail(message: str, **more) -> None:
        print(json.dumps({"status": "fail", "findings": [], "message": message, "nonce": job["nonce"], **more}))

    proc = sandbox.spawn_group(job["app"], cwd=os.getcwd(), stdout=subprocess.PIPE, pass_fds=job["app_fds"])
    tail = bytearray()
    reader = threading.Thread(target=keep_tail, args=(proc.stdout, tail), daemon=True)
    reader.start()
    try:
        if not _wait_for(job["base"], proc, START_WAIT_S):
            why = "exited" if proc.poll() is not None else f"did not answer within {START_WAIT_S}s"
            reader.join(2)  # all the output of an app that has exited
            # no shell runs it: a program that is not there leaves only the sandbox's own line, said in our words
            missing = re.fullmatch(r"bwrap: execvp (.+): (.+)\n", bytes(tail).decode(errors="replace"))
            if why == "exited" and missing:
                fail(f"the program {missing[1]} could not start: {missing[2]}"[:3000], start_failed=True)
                return 0
            last = "\n".join(bytes(tail).decode(errors="replace").splitlines()[-LOG_LINES:])[-3000:]
            fail(f"the app {why} at {job['base']}. Last output of the start command:\n{last}", start_failed=True)
            return 0
        asked = {k: job[k] for k in ("nonce", "urls", "viewports", "chrome")}
        r = sandbox.run_host_group(job["check"], cwd=os.getcwd(), env=dict(os.environ), timeout=job["timeout"],
                                   max_output=sandbox.DEFAULT_MAX_OUTPUT, pass_fds=job["check_fds"],
                                   input_data=(json.dumps(asked) + "\n").encode())
        lines = [(line, _progress(line, job["nonce"])) for line in r.stderr.splitlines() if line]
        done = [found for _, found in lines if found is not None]
        rest = "\n".join(line for line, found in lines if found is None).strip()
        if r.limit == "timeout":
            total = len(job["urls"]) * len(job["viewports"])
            fail(f"the mobile check timed out after {job['timeout']}s; {len(done)} of {total} page checks finished",
                 findings=[f for found in done for f in found])
        elif r.limit or r.returncode:  # a line it may have printed does not count
            sys.stderr.write(r.reason if r.limit else rest or f"exit code {r.returncode}")
        else:
            sys.stdout.write(r.stdout)
            sys.stderr.write(rest)
        return 0
    finally:
        _stop(proc)


def summary(findings: list[dict], limit: int = 6) -> str:
    return "; ".join(f"[{f.get('viewport', '?')}] {f['url']} {f['kind']} {f['where']}: {f['detail']}"
                     for f in findings[:limit]) + (f"; and {len(findings) - limit} more" if len(findings) > limit else "")


if __name__ == "__main__":
    sys.exit(main())
