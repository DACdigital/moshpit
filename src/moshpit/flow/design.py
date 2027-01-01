"""Design: HTML mockups in versions, PNG renders, pin comments.

Files: .moshpit/design/v<n>/<screen>.html, <screen>.png (desktop), <screen>.phone.png, screens.yaml.
Pins are stored as fractions 0 to 1 (design_comment); the API speaks percent 0 to 100.
"""

import contextlib
import json
import re
import sqlite3
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

import yaml

from moshpit import audit, db
from moshpit.flow import render
from moshpit.flow.discovery import publish
from moshpit.gates import phases
from moshpit.flow.gitio import REPO_LOCK, FileKept, GitReadError, commit_paths, head_blob, restore_file, snapshot
from moshpit.privacy import agent_error, scrub_paths
from moshpit.gates.errors import GateError
from moshpit.safe_read import ReadError, plain_files_under, read_bytes_under, read_text_safe, write_bytes_under

SCREEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
MAX_HTML = 1_000_000
# check_html is a strict backstop, not the render boundary: the render runs from a loopback origin with a CSP, and
# that is what keeps a page from fetching anything. This check refuses what a mockup has no need for, so a mistake or
# a parser difference costs less. Parser differences with Chrome are an accepted residual; the known ones are
# refused below and the render boundary is the loopback origin. It is an allowlist: a reference is allowed only in the two forms below.
_SCHEME_START = re.compile(r"^[^/?#]*:")  # a colon before the first / ? or #: a scheme, whatever its letters
_URL_NAME_PARTS = ("src", "href", "url", "action", "poster", "background")
_URL_NAMES = frozenset({"data", "codebase", "manifest", "cite", "longdesc", "usemap", "icon", "profile", "classid",
                        "archive", "ping"})
_LIST_ATTRS = frozenset({"archive", "ping"})  # several URLs separated by spaces
_CSS_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)]*))""", re.I)
_CSS_IMPORT = re.compile(r"""@import\s*(?:"([^"]*)"|'([^']*)'|(url\())""", re.I)
_CSS_URL_FUNC = re.compile(r"(?<![\w-])(?:-webkit-)?(?:image-set|image|src|cross-fade)\(", re.I)
_CSS_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\n\r\f]?|(\r\n|[^\n\r\f0-9a-fA-F])|(\n|\r|\f))")
_SRCSET_WS = " \t\n\f\r"
_REFUSED_TAGS = frozenset({"base", "script", "noscript"})  # noscript is raw text in Chrome, markup in html.parser
_META_EQUIV = frozenset({"content-type", "x-ua-compatible"})
_FOREIGN_ROOTS = frozenset({"svg", "math"})
_ANIMATED_TAGS = frozenset({"animate", "set"})
# Parsed differently by browsers and html.parser: refused, not guessed. "<!-->" and "<!--->" are abrupt comments.
_MARKUP_QUIRKS = ("\x00", "--!>", "<![", "<!-->", "<!--->")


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
    except (yaml.YAMLError, RecursionError, ValueError):  # agent-written: a fixed sentence, never the parser's text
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


def _first_per_id(screens: list) -> list:
    """One entry per screen id: the first well-formed entry of each id, entries with bad names kept where they are.
    The rule of the reader and of rerender: rerender reports an entry with bad names, the reader leaves it out."""
    kept, seen = [], set()
    for s in screens:
        if _screen_names_ok(s):
            if s["id"] in seen:
                continue
            seen.add(s["id"])
        kept.append(s)
    return kept


def read_screens_strict(repo: Path | str, version: int) -> list[dict]:
    """The well-formed screens, in file order, the first entry of each id. An entry that is not (agent-written
    screens.yaml) or repeats an id already kept is left out, so no caller meets a missing key, a name that points
    out of the folder, or two screens with one id whose pins merge. A screens.yaml that cannot be read (a link, a
    FIFO, not UTF-8, not YAML) raises ReadError: the writers refuse on it."""
    return [_clean(s) for s in _first_per_id(_read_screens_raw(repo, version)) if _screen_names_ok(s)]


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


def _refuse(why: str) -> GateError:
    return GateError(422, "EXTERNAL_RESOURCE", f"mockups must be self-contained: {why}. Allowed references are a "
                     "relative path inside the design folder or a data: URL; scripts are not allowed")


def _bare(url: str) -> str:
    """The URL as a browser reads it: control characters (tab, LF, CR included) dropped, edge spaces trimmed."""
    return "".join(c for c in url if ord(c) > 0x1F and c != "\x7f").strip(" ")


def _allowed_ref(url: str) -> bool:
    """True for a whole data: URL, or a relative path with no leading slash, no .. segment and no scheme. Decoded
    first: percent escapes (repeatedly, until stable) and a backslash read as a slash."""
    u = _bare(url)
    if u[:5].lower() == "data:":
        return not re.match(r"data:\s*(text/html|application/xhtml)", u, re.I)
    for _ in range(5):
        d = unquote(u)
        if d == u:
            break
        u = _bare(d)
    u = u.replace("\\", "/")
    if u.startswith("/") or _SCHEME_START.match(u):
        return False
    path = re.split(r"[?#]", u, maxsplit=1)[0]
    return ".." not in path.split("/")


def _srcset_urls(value: str) -> list[str]:
    """The URL of every candidate, split the way the HTML standard does (a data: URL may hold a comma)."""
    out, i, n = [], 0, len(value)
    while i < n:
        while i < n and (value[i] in _SRCSET_WS or value[i] == ","):
            i += 1
        j = i
        while j < n and value[j] not in _SRCSET_WS:
            j += 1
        url, i = value[i:j], j
        if url:
            out.append(url.rstrip(","))
        if url.endswith(","):
            continue
        depth = 0  # a descriptor, up to the next comma outside parentheses
        while i < n:
            c = value[i]
            i += 1
            depth += (c == "(") - (c == ")" and depth > 0)
            if c == "," and depth == 0:
                break
    return out


def _css_plain(css: str) -> str:
    """CSS as its tokens read it: comments dropped (not inside a string, not after a backslash), then escapes decoded."""
    out, i, n, quote = [], 0, len(css), ""
    while i < n:
        c = css[i]
        if c == "\\" and i + 1 < n:
            out.append(css[i:i + 2])
            i += 2
        elif quote:
            quote = "" if c in (quote, "\n") else quote
            out.append(c)
            i += 1
        elif c in "\"'":
            quote = c
            out.append(c)
            i += 1
        elif css.startswith("/*", i):
            end = css.find("*/", i + 2)
            i = n if end < 0 else end + 2
            out.append(" ")
        else:
            out.append(c)
            i += 1

    def esc(m: re.Match[str]) -> str:
        if m.group(3):
            return ""  # a backslash before a newline continues a string
        if m.group(2) is not None:
            return m.group(2)
        cp = int(m.group(1), 16)
        return chr(cp) if 0 < cp <= 0x10FFFF and not 0xD800 <= cp <= 0xDFFF else "\ufffd"

    return _CSS_ESCAPE.sub(esc, "".join(out))


def _css_strings(text: str) -> list[str]:
    return [a or b for a, b in re.findall(r"""(?:"([^"]*)"|'([^']*)')""", text)]


def _check_css(css: str) -> None:
    text = _css_plain(css)
    for m in _CSS_URL.finditer(text):
        if not _allowed_ref(next(g for g in m.groups() if g is not None)):
            raise _refuse("a CSS url() holds a reference that is not allowed")
    for m in _CSS_IMPORT.finditer(text):
        if m.group(3) is None and not _allowed_ref(m.group(1) if m.group(1) is not None else m.group(2)):
            raise _refuse("a CSS @import holds a reference that is not allowed")
    for m in _CSS_URL_FUNC.finditer(text):
        end = text.find(")", m.end())
        for ref in _css_strings(text[m.end():len(text) if end < 0 else end]):
            if not _allowed_ref(ref):
                raise _refuse("a CSS image function holds a reference that is not allowed")
    if "@import" in text.lower() and not _CSS_IMPORT.search(text):
        raise _refuse("a CSS @import has no readable reference")


def _is_url_attr(name: str) -> bool:
    return name in _URL_NAMES or any(part in name for part in _URL_NAME_PARTS)


class _Checker(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._style = False
        self._css: list[str] = []
        # open <svg> and <math> elements, counted apart so an unmatched </math> cannot close an <svg>: <style> there is
        # markup in Chrome, raw text in html.parser
        self._foreign = dict.fromkeys(_FOREIGN_ROOTS, 0)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _REFUSED_TAGS:
            raise _refuse(f"<{tag}> is not allowed")
        if tag == "style" and any(self._foreign.values()):
            raise _refuse("<style> inside <svg> or <math> is not allowed")
        if tag in _FOREIGN_ROOTS:
            self._foreign[tag] += 1
        self._style = tag == "style"
        values = {name: value or "" for name, value in attrs}
        if tag == "meta" and "http-equiv" in values and values["http-equiv"].strip().lower() not in _META_EQUIV:
            raise _refuse("<meta http-equiv> is allowed only as Content-Type or X-UA-Compatible")
        if tag in _ANIMATED_TAGS and re.search(r"(href|src)\s*$", values.get("attributename", ""), re.I):
            raise _refuse(f"<{tag}> may not set a reference")
        for name, value in attrs:
            self._attr(name, value or "")

    def _attr(self, name: str, value: str) -> None:
        if name.startswith("on") or name == "srcdoc":
            raise _refuse(f"the {name} attribute is not allowed")
        if "javascript:" in _bare(value).lower():
            raise _refuse("a javascript: URL is not allowed")
        if _is_url_attr(name):
            if name.endswith("srcset"):
                refs = _srcset_urls(value)
            else:
                refs = value.split() if name in _LIST_ATTRS else [value]
            if not all(_allowed_ref(r) for r in refs):
                raise _refuse(f"the {name} attribute holds a reference that is not allowed")
        _check_css(value)  # every attribute value, not only style: a value is cheap to check and a name is easy to miss

    def _end_style(self, tail: str = "") -> None:
        css = "".join(self._css) + tail
        self._css = []
        if "<" in css:  # a "<" in style text is markup in some browser paths, so it is not read as CSS
            raise _refuse('"<" inside <style> is not allowed')
        _check_css(css)

    def handle_data(self, data: str) -> None:
        if self._style:
            self._css.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._foreign.get(tag):
            self._foreign[tag] -= 1
        if tag == "style":
            self._style = False
            self._end_style()

    def finish(self) -> None:
        self.close()
        if self._style:  # an unclosed <style> runs to the end; some Python versions leave that tail unread
            self._end_style(self.rawdata)


def _lf(text: str) -> str:
    """Line breaks as the HTML input stream has them: CRLF and a lone CR read as LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def check_html(html: str) -> None:
    html = _lf(html)  # a browser reads CRLF as LF, for example after a backslash in CSS
    if not html.strip():
        raise GateError(422, "EMPTY_MOCKUP", "the mockup is empty")
    if len(html) > MAX_HTML:
        raise GateError(422, "MOCKUP_TOO_LARGE", f"a mockup is limited to {MAX_HTML} characters")
    if any(q in html for q in _MARKUP_QUIRKS):
        raise _refuse("the markup holds a construct that browsers and the checker may read differently")
    checker = _Checker()
    try:
        checker.feed(html)
        checker.finish()
    except GateError:
        raise
    except Exception:
        raise _refuse("the markup cannot be parsed") from None


# links between screens: information only, so a dead one never refuses a save ---------------------

MAX_DEAD_LINKS = 20
MAX_LINK_NAME = 80


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("a", "area"):
            self.hrefs += [value for name, value in attrs if name == "href" and value]


def _dead_targets(html: str, screens: list[dict]) -> list[str]:
    """What this page links to that is no screen of the version, by name, sorted, each once."""
    parser = _Links()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # agent-written: a page the parser cannot read has no links to report
        return []
    files = {s["file"] for s in screens}
    dead = set()
    for href in parser.hrefs:
        url = _bare(href)
        if _SCHEME_START.match(url):
            continue
        path = unquote(re.split(r"[?#]", url, maxsplit=1)[0]).replace("\\", "/").removeprefix("./")
        if path and path not in files and not path.endswith(".png"):  # a picture of the folder is served too
            dead.add(path.removesuffix(".html")[:MAX_LINK_NAME])
    return sorted(dead)


def _dead_links(repo: str, version: int, screens: list[dict]) -> list[dict]:
    out: list[dict] = []
    for s in screens:
        try:
            raw = read_bytes_under(repo, vparts(version), s["file"], max_bytes=render.MAX_HTML_BYTES)
            html = raw.decode("utf-8")
        except (ReadError, UnicodeDecodeError):
            continue
        out += [{"from": s["id"], "to": to} for to in _dead_targets(html, screens)]
    return out[:MAX_DEAD_LINKS]


def gated(conn: sqlite3.Connection, pid: str, version: int) -> bool:
    """The version has an open or approved gate."""
    return bool(conn.execute(
        "SELECT 1 FROM approval WHERE project_id = ? AND gate = 'phase' AND status IN ('open', 'approved')"
        " AND json_extract(payload, '$.phase_id') = 'design' AND json_extract(payload, '$.version') = ?",
        (pid, version)).fetchone())


FINISHED = "design version finished"


def finished(conn: sqlite3.Connection, pid: str, version: int) -> bool:
    return bool(conn.execute("SELECT 1 FROM audit_event WHERE project_id = ? AND action = ? AND object_id = ?",
                             (pid, FINISHED, f"v{version}")).fetchone())


def record_finished(conn: sqlite3.Connection, pid: str, version: int, run_id: str) -> None:
    """Once per version. Commits."""
    db.begin_write(conn)  # the turn end and the autonomy switch cannot both write it
    if not finished(conn, pid, version):
        audit.record(conn, pid, FINISHED, "design", f"v{version}", {"run": run_id}, actor_type="moshpit",
                     actor_id="moshpit")
    conn.commit()


def is_open(conn: sqlite3.Connection, pid: str) -> bool:
    """Design work may be done: the project is in Design, or a milestone round is in its design step."""
    phase = conn.execute("SELECT current_phase FROM project WHERE id = ?", (pid,)).fetchone()[0]
    return phase == "design" or phases.round_in_design(conn, pid) is not None


def _refuse_closed(conn: sqlite3.Connection, pid: str, version: int) -> None:
    """Screens change only while design is open, and only while the version has no open or approved gate: what is
    approved is what was shown."""
    phase = conn.execute("SELECT current_phase FROM project WHERE id = ?", (pid,)).fetchone()[0]
    if not is_open(conn, pid):
        raise GateError(409, "WRONG_PHASE", f"the project is in phase '{phase}', not 'design': screens cannot change")
    if gated(conn, pid, version):
        raise GateError(409, "DESIGN_GATE", f"design v{version} is waiting for approval or approved: screens cannot "
                        "change until a change request starts the next version")


def _held(repo: Path, rel: str) -> bytes | None:
    """What a design file holds now; None when there is none, or it cannot be read as a plain file."""
    try:
        return snapshot(repo, rel)
    except ReadError:
        return None


def _commit_version(repo: Path, version: int, message: str, old: dict[str, bytes | None],
                    wrote: dict[str, bytes | None], listing: str | None = None) -> str | None:
    """Commit the version folder. When that fails, each file in `wrote` comes back as `old` holds it (a new one is
    removed); a file somebody changed since it was written is left as it is. When that file is `listing`, all are
    left: the list may still name them."""
    with REPO_LOCK:
        try:
            return commit_paths(repo, [f".moshpit/design/v{version}"], message)
        except Exception:
            if listing and _held(repo, listing) != wrote[listing]:
                raise
            for rel, data in wrote.items():
                if _held(repo, rel) == data:
                    restore_file(repo, rel, old[rel])  # never raises
            raise


def write_mockup(conn: sqlite3.Connection, bus, project: dict, screen: str, html: str, title: str | None = None, *,
                 actor_type: str, actor_id: str, saved: Callable[[], None] = lambda: None) -> dict:
    """Save one screen into the working (latest) version, render it, commit. Render failures are reported, not raised.
    `saved` is called under the write lock, just before the screen is listed: whoever takes the lock next finds the
    version complete."""
    if not SCREEN_RE.fullmatch(screen or ""):
        raise GateError(422, "BAD_SCREEN", "screen id: lowercase letters, digits, - and _, at most 40 characters")
    html = scrub_paths(_lf(html))  # the text that is checked is the text that is written
    check_html(html)
    pid, repo = project["id"], Path(project["repo_path"])
    db.begin_write(conn)  # the check below and a gate being raised cannot pass each other
    version = current_version(conn, pid) or 1
    _refuse_closed(conn, pid, version)
    _ensure_row(conn, pid, version)
    conn.commit()  # never hold the write lock while rendering and committing to git
    unsafe = GateError(422, "UNSAFE_DESIGN_PATH", "the design folder or a file in it is a link, not a plain file, "
                       "or not valid")
    try:  # screens.yaml first: a link in its place is refused before anything is written
        known = read_screens_strict(repo, version)
    except ReadError:
        raise unsafe from None
    folder = f".moshpit/design/v{version}"
    page, listing = f"{folder}/{screen}.html", f"{folder}/screens.yaml"
    pictures = [f"{folder}/{screen}.png", f"{folder}/{screen}.phone.png"]
    old = {rel: _held(repo, rel) for rel in (page, *pictures)}
    try:  # no link below the repo is followed, and a link in place of the file is replaced, not written through
        write_bytes_under(repo, vparts(version), f"{screen}.html", html.encode())
    except (ReadError, OSError):  # OSError: a folder at the name, permission, a full disk
        raise unsafe from None
    warning = None
    try:
        render.render_png(repo, vparts(version), f"{screen}.html", f"{screen}.png", render.DESKTOP)
        render.render_png(repo, vparts(version), f"{screen}.html", f"{screen}.phone.png", render.PHONE)
    except render.RenderError as e:
        warning = agent_error(e)
    db.begin_write(conn)
    saved()
    try:
        with contextlib.suppress(ReadError):  # a list spoiled during the render is replaced, as before
            known = read_screens_strict(repo, version)  # again: another save may have listed its screen meanwhile
        screens = [s for s in known if s["id"] != screen]
        prev = next((s for s in known if s["id"] == screen), {})
        screens.append({"id": screen, "title": title or prev.get("title") or screen, "file": f"{screen}.html",
                        "png": f"{screen}.png", "phone_png": f"{screen}.phone.png"})
        screens.sort(key=lambda s: s["id"])
        data = yaml.safe_dump({"screens": screens}, sort_keys=False).encode()
        old[listing] = _held(repo, listing)
        write_bytes_under(repo, vparts(version), "screens.yaml", data)
    except (ReadError, OSError):
        conn.rollback()
        raise unsafe from None
    conn.commit()
    wrote = {page: html.encode(), listing: data, **{rel: _held(repo, rel) for rel in pictures}}
    commit = _commit_version(repo, version, f"Design v{version}: {screen}", old, wrote, listing)
    audit.record(conn, pid, "wrote mockup", "design", f"v{version}/{screen}",
                 {"rendered": warning is None, "commit": commit}, actor_type=actor_type, actor_id=actor_id)
    conn.commit()
    publish(bus, pid, "design", event="screen", version=version, screen=screen, rendered=warning is None)
    rendered = warning is None
    if dead := _dead_targets(html, screens)[:MAX_DEAD_LINKS]:
        links = f"links that lead to no screen: {', '.join(dead)} (a link needs <screen-id>.html)"
        warning = f"{warning}; {links}" if warning else links
    return {"version": version, "screen": screen, "rendered": rendered, "warning": warning}


def rerender(conn, bus, project: dict, version: int, *, actor_id: str) -> dict:
    """Render every screen of a version again (for example after Chrome was installed)."""
    repo = Path(project["repo_path"])
    try:
        screens = _read_screens_raw(repo, version)
    except ReadError:
        raise GateError(422, "UNSAFE_DESIGN_PATH", "screens.yaml is a link, not a plain file, or not valid") from None
    if not screens:
        raise GateError(404, "VERSION_NOT_FOUND", f"design version v{version} has no screens")
    screens = _first_per_id(screens)  # one entry per screen id: the first of each id
    for s in screens:  # the same gate as write_mockup, for every screen, before any render
        if not _screen_names_ok(s):  # the render loop below reports an entry like this
            continue
        try:  # no link below the repo is followed; at most 4 bytes a character, the character cap is check_html's
            raw = read_bytes_under(repo, vparts(version), s["file"], max_bytes=4 * MAX_HTML)
            check_html(_lf(raw.decode("utf-8")))
        except (ReadError, UnicodeDecodeError):
            raise GateError(422, "MOCKUP_UNREADABLE", f"{s['id']}: the mockup file cannot be read") from None
        except GateError as e:
            raise GateError(e.status, e.code, f"{s['id']}: {e.message}") from None
    pictures = [f".moshpit/design/v{version}/{s[key]}" for s in screens if _screen_names_ok(s)
                for key in ("png", "phone_png")]
    old = {rel: _held(repo, rel) for rel in pictures}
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
            errors.append(f"{label}: {agent_error(e)}")
    _commit_version(repo, version, f"Design v{version}: render", old, {rel: _held(repo, rel) for rel in pictures})
    audit.record(conn, project["id"], "rendered design", "design", f"v{version}",
                 {"errors": errors}, actor_id=actor_id)
    conn.commit()
    return {"version": version, "rendered": len(screens) - len(errors), "errors": errors}


def next_version(conn, bus, project: dict, *, actor_id: str, actor_type: str = "human",
                 round_no: int | None = None) -> int:
    """Start version n+1 as a copy of the latest one, so the designer edits instead of starting over. The first version
    of a milestone round (`round_no`) is a copy of the accepted one instead, or empty when none was accepted."""
    pid, repo = project["id"], Path(project["repo_path"])
    cur = current_version(conn, pid)
    if not cur and round_no is None:
        raise GateError(409, "NO_DESIGN", "there is no design version yet")
    new = (cur or 0) + 1
    source = cur if round_no is None else accepted_version(conn, pid)
    old: dict[str, bytes | None] = {}
    wrote: dict[str, bytes | None] = {}
    folder = vparts(source or 0)
    try:  # plain files only, read and written below a no-follow walk: a link an agent left is never followed
        for name in plain_files_under(repo, folder) if source else []:
            try:
                data = read_bytes_under(repo, folder, name)
            except ReadError:  # swapped for a link or a FIFO since the listing: left out
                continue
            rel = f".moshpit/design/v{new}/{name}"
            old[rel] = _held(repo, rel)
            write_bytes_under(repo, vparts(new), name, data)
            wrote[rel] = data
    except (ReadError, OSError):
        raise GateError(422, "UNSAFE_DESIGN_PATH", "the design folder or a file in it is a link, not a plain file, "
                        "or not valid") from None
    _ensure_row(conn, pid, new)
    commit = _commit_version(repo, new, f"Design v{new}: start from v{source}", old, wrote) if wrote else None
    audit.record(conn, pid, "started design version", "design", f"v{new}",
                 {"from": source, "commit": commit, **({} if round_no is None else {"round": round_no})},
                 actor_type=actor_type, actor_id=actor_id)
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
    try:
        old = snapshot(repo, rel)
    except ReadError:  # a link raced in since the text read: never read through it
        raise GateError(422, "ACCEPTED_UNREADABLE", "the accepted file is a link or not a plain file") from None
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
    current = current_version(conn, pid)
    for item in versions:  # the current version only: the page reloads often, and only this one can still change
        if item["version"] == current:
            item["dead_links"] = _dead_links(repo, item["version"], read_screens(repo, item["version"]))
    return {"current": current, "accepted": accepted_version(conn, pid), "versions": versions}


def read_asset(project: dict, version: int, name: str) -> bytes:
    """A file of a version, by name only (html or png). An agent writes these files, so no link below the
    repository root is followed and the size is capped at what the renderer accepts."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*\.(html|png)", name):
        raise GateError(404, "FILE_NOT_FOUND", "no such file")
    cap = render.MAX_HTML_BYTES if name.endswith(".html") else render.MAX_PNG_BYTES
    try:
        return read_bytes_under(project["repo_path"], vparts(version), name, max_bytes=cap)
    except ReadError:  # missing, a link, a FIFO, a folder, too large: one answer for all
        raise GateError(404, "FILE_NOT_FOUND", "no such file") from None
