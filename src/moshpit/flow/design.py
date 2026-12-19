"""Design: HTML mockups in versions, PNG renders, pin comments.

Files: .moshpit/design/v<n>/<screen>.html, <screen>.png (desktop), <screen>.phone.png, screens.yaml.
Pins are stored as fractions 0 to 1 (design_comment); the API speaks percent 0 to 100.
"""

import json
import re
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
from moshpit.safe_read import ReadError, plain_files_under, read_bytes_under, read_text_safe, write_bytes_under

SCREEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
MAX_HTML = 1_000_000
# Anything that would fetch from the network when the page loads.
_EXTERNAL = re.compile(
    r"""(<(?:script|img|iframe|link|source|video|audio|embed)\b[^>]*\b(?:src|href|srcset)\s*=\s*["']?\s*(?:https?:)?//"""
    r"""|url\(\s*["']?\s*(?:https?:)?//|@import\s+(?:url\()?\s*["']?\s*(?:https?:)?//)""", re.I)


def design_dir(repo: Path | str) -> Path:
    return Path(repo) / ".moshpit" / "design"


def vdir(repo: Path | str, version: int) -> Path:
    return design_dir(repo) / f"v{version}"


def vparts(version: int) -> tuple[str, str, str]:
    """The version folder below the repo root, as names (what render_png and the safe writers take)."""
    return (".moshpit", "design", f"v{version}")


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


def _read_screens_raw(repo: Path | str, version: int) -> list:
    """The `screens` list of screens.yaml as an agent left it: any entry, of any type. Only rerender looks at it."""
    f = vdir(repo, version) / "screens.yaml"
    if not f.exists():
        return []
    try:
        data = yaml.safe_load(read_text_safe(f))
    except (yaml.YAMLError, RecursionError):  # agent-written: a fixed sentence, never the parser's text
        raise ReadError("screens.yaml cannot be read: not valid YAML") from None
    screens = data.get("screens") if isinstance(data, dict) else None
    return screens if isinstance(screens, list) else []


def _screen_names_ok(s: Any) -> bool:
    """An entry is a dict whose id is a screen id and whose file, png and phone_png are that screen's own names:
    `<id>.html`, `<id>.png`, `<id>.phone.png`."""
    if not isinstance(s, dict):
        return False
    sid = s.get("id")
    if not isinstance(sid, str) or not SCREEN_RE.fullmatch(sid):
        return False
    return (s.get("file"), s.get("png"), s.get("phone_png")) == (f"{sid}.html", f"{sid}.png", f"{sid}.phone.png")


def read_screens_strict(repo: Path | str, version: int) -> list[dict]:
    """The well-formed screens. An entry that is not (agent-written screens.yaml) is left out, so no caller
    meets a missing key or a name that points out of the folder. A screens.yaml that cannot be read (a link, a
    FIFO, not UTF-8, not YAML) raises ReadError: the writers refuse on it."""
    return [_clean(s) for s in _read_screens_raw(repo, version) if _screen_names_ok(s)]


MAX_TITLE = 200


def _clean(s: dict) -> dict:
    """A screen built from the known keys only. screens.yaml is agent-written and YAML aliases make a few bytes into a
    huge value once it is encoded, so no other key and no non-text title is carried on. A title that is not a text
    of at most MAX_TITLE characters is dropped (the entry stays, titled by its id)."""
    title = s.get("title")
    ok = isinstance(title, str) and len(title) <= MAX_TITLE
    return {"id": s["id"], "title": title if ok else s["id"], "file": s["file"], "png": s["png"],
            "phone_png": s["phone_png"]}


def read_screens(repo: Path | str, version: int) -> list[dict]:
    """Like `read_screens_strict`, for a page that only shows the screens: a screens.yaml that cannot be read
    shows no screens."""
    try:
        return read_screens_strict(repo, version)
    except ReadError:
        return []


def check_html(html: str) -> None:
    if not html.strip():
        raise GateError(422, "EMPTY_MOCKUP", "the mockup is empty")
    if len(html) > MAX_HTML:
        raise GateError(422, "MOCKUP_TOO_LARGE", f"a mockup is limited to {MAX_HTML} characters")
    if _EXTERNAL.search(html):
        raise GateError(422, "EXTERNAL_RESOURCE", "mockups must be self-contained: inline CSS, JS, images (data: URLs) "
                        "and fonts; no http(s) resources")


def write_mockup(conn: sqlite3.Connection, bus, project: dict, screen: str, html: str, title: str | None = None, *,
                 actor_type: str, actor_id: str) -> dict:
    """Save one screen into the working (latest) version, render it, commit. Render failures are reported, not raised."""
    if not SCREEN_RE.fullmatch(screen or ""):
        raise GateError(422, "BAD_SCREEN", "screen id: lowercase letters, digits, - and _, at most 40 characters")
    check_html(html)
    pid, repo = project["id"], Path(project["repo_path"])
    version = current_version(conn, pid) or 1
    _ensure_row(conn, pid, version)
    conn.commit()  # never hold the write lock while rendering and committing to git
    unsafe = GateError(422, "UNSAFE_DESIGN_PATH", "the design folder or a file in it is a link, not a plain file, "
                       "or not valid")
    try:  # screens.yaml first: a link in its place is refused before anything is written
        known = read_screens_strict(repo, version)
    except ReadError:
        raise unsafe from None
    try:  # no link below the repo is followed, and a link in place of the file is replaced, not written through
        write_bytes_under(repo, vparts(version), f"{screen}.html", scrub_paths(html).encode())
    except (ReadError, OSError):  # OSError: a folder at the name, permission, a full disk
        raise unsafe from None
    warning = None
    try:
        render.render_png(repo, vparts(version), f"{screen}.html", f"{screen}.png", render.DESKTOP)
        render.render_png(repo, vparts(version), f"{screen}.html", f"{screen}.phone.png", render.PHONE)
    except render.RenderError as e:
        warning = str(e)
    screens = [s for s in known if s["id"] != screen]
    prev = next((s for s in known if s["id"] == screen), {})
    screens.append({"id": screen, "title": title or prev.get("title") or screen, "file": f"{screen}.html",
                    "png": f"{screen}.png", "phone_png": f"{screen}.phone.png"})
    screens.sort(key=lambda s: s["id"])
    try:
        write_bytes_under(repo, vparts(version), "screens.yaml", yaml.safe_dump({"screens": screens}, sort_keys=False).encode())
    except (ReadError, OSError):
        raise unsafe from None
    commit = commit_paths(repo, [f".moshpit/design/v{version}"], f"Design v{version}: {screen}")
    audit.record(conn, pid, "wrote mockup", "design", f"v{version}/{screen}",
                 {"rendered": warning is None, "commit": commit}, actor_type=actor_type, actor_id=actor_id)
    conn.commit()
    publish(bus, pid, "design", event="screen", version=version, screen=screen, rendered=warning is None)
    return {"version": version, "screen": screen, "rendered": warning is None, "warning": warning}


def rerender(conn, bus, project: dict, version: int, *, actor_id: str) -> dict:
    """Render every screen of a version again (for example after Chrome was installed)."""
    repo = Path(project["repo_path"])
    try:
        screens = _read_screens_raw(repo, version)
    except ReadError:
        raise GateError(422, "UNSAFE_DESIGN_PATH", "screens.yaml is a link, not a plain file, or not valid") from None
    if not screens:
        raise GateError(404, "VERSION_NOT_FOUND", f"design version v{version} has no screens")
    errors = []
    for n, s in enumerate(screens, 1):
        ok = _screen_names_ok(s)  # screens.yaml is agent-written: any entry, any type
        label = s["id"] if ok else f"screen {n}"  # an id that is not a screen id is never echoed
        try:
            if not ok:
                raise render.RenderError("an entry in screens.yaml is not a screen with its own plain file names")
            render.render_png(repo, vparts(version), s["file"], s["png"], render.DESKTOP)
            render.render_png(repo, vparts(version), s["file"], s["phone_png"], render.PHONE)
        except render.RenderError as e:
            errors.append(f"{label}: {e}")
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
    try:  # plain files only, read and written below a no-follow walk: a link an agent left is never followed
        for name in plain_files_under(repo, vparts(cur)):
            try:
                data = read_bytes_under(repo, vparts(cur), name)
            except ReadError:  # swapped for a link or a FIFO since the listing: left out
                continue
            write_bytes_under(repo, vparts(new), name, data)
    except (ReadError, OSError):
        raise GateError(422, "UNSAFE_DESIGN_PATH", "the design folder or a file in it is a link, not a plain file, "
                        "or not valid") from None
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
            if head_blob(repo, rel) == read_bytes_under(repo, (".moshpit", "design"), "accepted"):
                return
        except ReadError:  # a link raced in since the text read
            raise GateError(422, "ACCEPTED_UNREADABLE", "the accepted file is a link or not a plain file") from None
        except (GitReadError, OSError):
            pass
    old = snapshot(repo, rel)
    try:
        if cur.strip() != str(v):
            try:
                write_bytes_under(repo, (".moshpit", "design"), "accepted", f"{v}\n".encode())
            except OSError as e:  # a folder at the name, permission, a full disk: the error type, no path
                raise GateError(422, "UNSAFE_DESIGN_PATH", f"the accepted file cannot be written ({type(e).__name__}: "
                                f"{e.strerror or 'refused'})") from None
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
