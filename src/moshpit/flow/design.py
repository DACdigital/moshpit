"""Design: HTML mockups in versions, PNG renders, pin comments.

Files: .moshpit/design/v<n>/<screen>.html, <screen>.png (desktop), <screen>.phone.png, screens.yaml.
Pins are stored as fractions 0 to 1 (design_comment); the API speaks percent 0 to 100.
"""

import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import yaml

from moshpit import audit, db
from moshpit.flow import render
from moshpit.flow.discovery import publish
from moshpit.flow.gitio import FileKept, GitReadError, commit_paths, head_blob, restore_file, snapshot
from moshpit.privacy import scrub_paths
from moshpit.gates.errors import GateError
from moshpit.safe_read import ReadError, read_text_safe

SCREEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
MAX_HTML = 1_000_000
# Self-containment, fail closed: a loading tag fetches its resource attributes when the page loads, CSS url() and
# @import are checked over the whole text (style attributes included), and an inline script that could make a network
# call is refused — its target cannot be proven local. An anchor is not a loading tag: <a href> navigates on a click
# instead of fetching when the page loads, so it stays allowed.
_LOADING_TAG = re.compile(r"<(script|img|image|iframe|link|source|video|audio|embed|object|track)\b([^>]*)>", re.I)
_RESOURCE_ATTR = re.compile(r"""\b(src|href|srcset|data|poster)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
_CSS_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^\s)"']+))""", re.I)
_CSS_IMPORT = re.compile(r"""@import\s+(?:url\(\s*)?(?:"([^"]*)"|'([^']*)'|([^;"')\s]+))""", re.I)
_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)(?:</script\s*>|$)", re.I | re.S)  # an unclosed script runs to the end
_SCRIPT_SRC = re.compile(r"\bsrc\s*=", re.I)
_NETWORK_CALL = re.compile(r"\bfetch\s*\(|\bXMLHttpRequest\b|\bsendBeacon\b|\bEventSource\b|\bWebSocket\b"
                           r"|\bimportScripts\b|\bimport\s*\(", re.I)
_SCHEME = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):")


def design_dir(repo: Path | str) -> Path:
    return Path(repo) / ".moshpit" / "design"


def vdir(repo: Path | str, version: int) -> Path:
    return design_dir(repo) / f"v{version}"


def current_version(conn, pid: str) -> int | None:
    return conn.execute("SELECT MAX(version) AS v FROM design_version WHERE project_id = ?", (pid,)).fetchone()["v"]


def accepted_version(conn, pid: str) -> int | None:
    row = conn.execute("SELECT version FROM design_version WHERE project_id = ? AND accepted = 1"
                       " ORDER BY version DESC LIMIT 1", (pid,)).fetchone()
    return row["version"] if row else None


def _ensure_row(conn, pid: str, version: int) -> None:
    if conn.execute("SELECT 1 FROM design_version WHERE project_id = ? AND version = ?", (pid, version)).fetchone():
        return  # an INSERT would take the write lock even when it inserts nothing
    conn.execute("INSERT OR IGNORE INTO design_version (project_id, version, accepted, created_at) VALUES (?,?,0,?)",
                 (pid, version, db.now()))


def read_screens(repo: Path | str, version: int) -> list[dict]:
    f = vdir(repo, version) / "screens.yaml"
    if not f.exists():
        return []
    return (yaml.safe_load(read_text_safe(f)) or {}).get("screens", [])


def _is_local(url: str) -> bool:
    """True only for a URL that cannot fetch from elsewhere: relative (plain, root-relative, fragment, query) or data:.
    Protocol-relative //host and every other scheme (file:, blob:, javascript:, ftp:, …) fail closed."""
    u = url.strip()
    if u.startswith("//"):
        return False
    m = _SCHEME.match(u)
    return True if m is None else m.group(1).lower() == "data"


def _first(m: "re.Match[str]", *idx: int) -> str:
    """The first non-None capture group of m, from idx — the alternative that matched carries the value."""
    for i in idx:
        if m.group(i) is not None:
            return m.group(i)
    return ""


def _urls(attr: str, value: str) -> list[str]:
    """The URLs of one attribute value. srcset holds several comma-separated candidates, each with an optional
    descriptor; every other resource attribute holds exactly one."""
    if attr != "srcset":
        return [value]
    out = []
    for part in value.split(","):
        toks = part.split()
        if toks:
            out.append(toks[0])
    return out


def _external() -> GateError:
    return GateError(422, "EXTERNAL_RESOURCE", "mockups must be self-contained: inline CSS, JS, images (data: URLs) "
                    "and fonts; every URL is relative or data:, and an inline script makes no network call")


def check_html(html: str) -> None:
    if not html.strip():
        raise GateError(422, "EMPTY_MOCKUP", "the mockup is empty")
    if len(html) > MAX_HTML:
        raise GateError(422, "MOCKUP_TOO_LARGE", f"a mockup is limited to {MAX_HTML} characters")
    for tag in _LOADING_TAG.finditer(html):
        for a in _RESOURCE_ATTR.finditer(tag.group(2)):
            for url in _urls(a.group(1).lower(), _first(a, 2, 3, 4)):
                if not _is_local(url):
                    raise _external()
    for css in (_CSS_URL, _CSS_IMPORT):
        for m in css.finditer(html):
            if not _is_local(_first(m, 1, 2, 3)):
                raise _external()
    for s in _SCRIPT.finditer(html):
        if _SCRIPT_SRC.search(s.group(1)):
            continue  # a script with src: the attribute rules above already judged its URL
        if _NETWORK_CALL.search(s.group(2)):
            raise _external()


def write_mockup(conn: sqlite3.Connection, bus, project: dict, screen: str, html: str, title: str | None = None, *,
                 actor_type: str, actor_id: str) -> dict:
    """Save one screen into the working (latest) version, render it, commit. Render failures are reported, not raised."""
    if not SCREEN_RE.match(screen or ""):
        raise GateError(422, "BAD_SCREEN", "screen id: lowercase letters, digits, - and _, at most 40 characters")
    check_html(html)
    pid, repo = project["id"], Path(project["repo_path"])
    version = current_version(conn, pid) or 1
    _ensure_row(conn, pid, version)
    conn.commit()  # never hold the write lock while rendering and committing to git
    d = vdir(repo, version)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{screen}.html").write_text(scrub_paths(html))
    warning = None
    try:
        render.render_png(d / f"{screen}.html", d / f"{screen}.png", render.DESKTOP)
        render.render_png(d / f"{screen}.html", d / f"{screen}.phone.png", render.PHONE)
    except render.RenderError as e:
        warning = str(e)
    screens = [s for s in read_screens(repo, version) if s["id"] != screen]
    prev = next((s for s in read_screens(repo, version) if s["id"] == screen), {})
    screens.append({"id": screen, "title": title or prev.get("title") or screen, "file": f"{screen}.html",
                    "png": f"{screen}.png", "phone_png": f"{screen}.phone.png"})
    screens.sort(key=lambda s: s["id"])
    (d / "screens.yaml").write_text(yaml.safe_dump({"screens": screens}, sort_keys=False))
    commit = commit_paths(repo, [f".moshpit/design/v{version}"], f"Design v{version}: {screen}")
    audit.record(conn, pid, "wrote mockup", "design", f"v{version}/{screen}",
                 {"rendered": warning is None, "commit": commit}, actor_type=actor_type, actor_id=actor_id)
    conn.commit()
    publish(bus, pid, "design", event="screen", version=version, screen=screen, rendered=warning is None)
    return {"version": version, "screen": screen, "rendered": warning is None, "warning": warning}


def rerender(conn, bus, project: dict, version: int, *, actor_id: str) -> dict:
    """Render every screen of a version again (for example after Chrome was installed)."""
    repo = Path(project["repo_path"])
    screens = read_screens(repo, version)
    if not screens:
        raise GateError(404, "VERSION_NOT_FOUND", f"design version v{version} has no screens")
    errors = []
    for s in screens:
        try:
            render.render_png(vdir(repo, version) / s["file"], vdir(repo, version) / s["png"], render.DESKTOP)
            render.render_png(vdir(repo, version) / s["file"], vdir(repo, version) / s["phone_png"], render.PHONE)
        except render.RenderError as e:
            errors.append(f"{s['id']}: {e}")
    commit_paths(repo, [f".moshpit/design/v{version}"], f"Design v{version}: render")
    audit.record(conn, project["id"], "rendered design", "design", f"v{version}",
                 {"errors": errors}, actor_id=actor_id)
    conn.commit()
    return {"version": version, "rendered": len(screens) - len(errors), "errors": errors}


def next_version(conn, bus, project: dict, *, actor_id: str) -> int:
    """Start version n+1 as a copy of the latest one, so the designer edits instead of starting over."""
    pid, repo = project["id"], Path(project["repo_path"])
    cur = current_version(conn, pid)
    if not cur:
        raise GateError(409, "NO_DESIGN", "there is no design version yet")
    new = cur + 1
    shutil.copytree(vdir(repo, cur), vdir(repo, new))
    _ensure_row(conn, pid, new)
    commit = commit_paths(repo, [f".moshpit/design/v{new}"], f"Design v{new}: start from v{cur}")
    audit.record(conn, pid, "started design version", "design", f"v{new}", {"from": cur, "commit": commit},
                 actor_id=actor_id)
    conn.commit()
    publish(bus, pid, "design", event="version", version=new)
    return new


def write_accepted(conn, project: dict) -> None:
    """Make .moshpit/design/accepted match the table, and commit it."""
    v = accepted_version(conn, project["id"])
    if not v:
        return
    f = design_dir(project["repo_path"]) / "accepted"
    try:
        cur = read_text_safe(f, default="")
    except ReadError as e:
        raise GateError(422, "ACCEPTED_UNREADABLE", str(e)) from None
    rel = ".moshpit/design/accepted"
    repo = project["repo_path"]
    if cur.strip() == str(v):
        try:  # a file left on disk by an earlier failed commit is not committed: do it now
            if head_blob(repo, rel) == f.read_bytes():
                return
        except (GitReadError, OSError):
            pass
    old = snapshot(repo, rel)
    try:
        if cur.strip() != str(v):
            f.write_text(f"{v}\n")
        commit_paths(repo, [rel], f"Accept design v{v}")
    except Exception as e:
        if not restore_file(repo, rel, old):  # the old bytes back, nothing staged
            raise FileKept(e) from e  # unless git cannot say what HEAD holds: the new bytes stay, uncommitted
        raise


# comments ------------------------------------------------------------------------------------

def _comment(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["x"], d["y"] = round(d["x"] * 100, 2), round(d["y"] * 100, 2)
    return d


def add_comment(conn, bus, project: dict, *, screen: str, x: float, y: float, text: str, author: str,
                version: int | None = None) -> dict:
    pid = project["id"]
    version = version or current_version(conn, pid)
    if not version:
        raise GateError(409, "NO_DESIGN", "there is no design version yet")
    if not any(s["id"] == screen for s in read_screens(project["repo_path"], version)):
        raise GateError(404, "SCREEN_NOT_FOUND", f"screen '{screen}' not found in v{version}")
    if not (0 <= x <= 100 and 0 <= y <= 100):
        raise GateError(422, "BAD_PIN", "x and y are percent values from 0 to 100")
    if not text.strip():
        raise GateError(422, "EMPTY_COMMENT", "the comment is empty")
    uid = db.new_uid()
    conn.execute("INSERT INTO design_comment (project_id, uid, version, screen, x, y, author, text, status, created_at)"
                 " VALUES (?,?,?,?,?,?,?,?,'open',?)", (pid, uid, version, screen, x / 100, y / 100, author, text.strip(), db.now()))
    audit.record(conn, pid, "added design comment", "design_comment", uid, {"version": version, "screen": screen},
                 actor_id=author)
    conn.commit()
    publish(bus, pid, "design", event="comment", version=version, screen=screen, uid=uid)
    return _comment(conn.execute("SELECT * FROM design_comment WHERE uid = ?", (uid,)).fetchone())


def list_comments(conn, pid: str, version: int | None = None, status: str | None = None) -> list[dict]:
    sql = "SELECT * FROM design_comment WHERE project_id = ?"
    args: list[Any] = [pid]
    if version:
        sql, args = sql + " AND version = ?", [*args, version]
    if status:
        sql, args = sql + " AND status = ?", [*args, status]
    return [_comment(r) for r in conn.execute(sql + " ORDER BY created_at, rowid", args)]


def set_comment_status(conn, bus, pid: str, uid: str, status: str, actor_id: str) -> dict:
    if status not in ("open", "done", "wontfix"):
        raise GateError(422, "BAD_STATUS", "status must be open, done or wontfix")
    row = conn.execute("SELECT * FROM design_comment WHERE project_id = ? AND uid = ?", (pid, uid)).fetchone()
    if not row:
        raise GateError(404, "COMMENT_NOT_FOUND", f"comment '{uid}' not found")
    conn.execute("UPDATE design_comment SET status = ? WHERE uid = ?", (status, uid))
    audit.record(conn, pid, "changed design comment", "design_comment", uid, {"status": status}, actor_id=actor_id)
    conn.commit()
    publish(bus, pid, "design", event="comment", version=row["version"], screen=row["screen"], uid=uid)
    return _comment(conn.execute("SELECT * FROM design_comment WHERE uid = ?", (uid,)).fetchone())


def feedback_text(comments: list[dict], note: str | None) -> str:
    lines = [f"- {c['screen']} at ({c['x']:.0f}%, {c['y']:.0f}%): {c['text']}" for c in comments]
    return ("\n".join(lines) + (f"\n\nNote from the human: {note}" if note else "")).strip()


FEASIBILITY_VERDICTS = ("ok", "concerns", "blocker")


def get_feasibility(conn, pid: str, version: int) -> dict | None:
    row = conn.execute("SELECT feasibility FROM design_version WHERE project_id = ? AND version = ?",
                       (pid, version)).fetchone()
    return json.loads(row["feasibility"]) if row and row["feasibility"] else None


def write_feasibility(conn, bus, project: dict, version: int, verdict: str, notes: str, *, actor_id: str) -> dict:
    """The architect's note on a design version (stored as JSON in design_version.feasibility)."""
    pid = project["id"]
    if verdict not in FEASIBILITY_VERDICTS:
        raise GateError(422, "BAD_VERDICT", "verdict must be ok, concerns or blocker")
    if not conn.execute("SELECT 1 FROM design_version WHERE project_id = ? AND version = ?", (pid, version)).fetchone():
        raise GateError(404, "VERSION_NOT_FOUND", f"design version v{version} does not exist")
    note = {"verdict": verdict, "notes": (notes or "").strip(), "agent_id": actor_id, "ts": db.now()}
    conn.execute("UPDATE design_version SET feasibility = ? WHERE project_id = ? AND version = ?",
                 (db.dumps(note), pid, version))
    audit.record(conn, pid, "wrote feasibility", "design", f"v{version}", {"verdict": verdict},
                 actor_type="agent", actor_id=actor_id)
    conn.commit()
    publish(bus, pid, "design", event="feasibility", version=version, verdict=verdict)
    return note


def get_design(conn, project: dict) -> dict:
    pid, repo = project["id"], project["repo_path"]
    versions = []
    for r in conn.execute("SELECT * FROM design_version WHERE project_id = ? ORDER BY version", (pid,)):
        v = r["version"]
        comments = list_comments(conn, pid, v)
        versions.append({
            "version": v, "accepted": bool(r["accepted"]), "created_at": r["created_at"],
            "feasibility": json.loads(r["feasibility"]) if r["feasibility"] else None,
            "screens": [{**s, "png_url": f"/v1/projects/{pid}/design/v{v}/{s['png']}",
                         "phone_png_url": f"/v1/projects/{pid}/design/v{v}/{s['phone_png']}",
                         "html_url": f"/v1/projects/{pid}/design/v{v}/{s['file']}"} for s in read_screens(repo, v)],
            "comments_open": sum(1 for c in comments if c["status"] == "open"), "comments_total": len(comments)})
    return {"current": current_version(conn, pid), "accepted": accepted_version(conn, pid), "versions": versions}


def asset_path(project: dict, version: int, name: str) -> Path:
    """A file of a version, by name only (html or png). No path traversal."""
    if not re.match(r"^[a-z0-9][a-z0-9_.-]*\.(html|png)$", name):
        raise GateError(404, "FILE_NOT_FOUND", "no such file")
    p = vdir(project["repo_path"], version) / name
    if not p.is_file():
        raise GateError(404, "FILE_NOT_FOUND", "no such file")
    return p
