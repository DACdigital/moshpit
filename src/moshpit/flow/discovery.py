"""Discovery: the brief, the architecture, the estimate, the challenge, the verdict and the checks.

Files (project repo, committed on every change): .moshpit/discovery/brief.md, architecture.md, estimate.yaml,
challenge.md, verdict.md, material/. Flags and the stage live in the tables brief_section and discovery.
This module has no agent logic; flow/service.py drives the stages and talks to the agents.
"""

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

import yaml

from moshpit import audit, db, seats
from moshpit.flow import roadmap_draft
from moshpit.flow.gitio import REPO_LOCK, clean_error, commit_paths, restore_file, snapshot
from moshpit.privacy import NEUTRAL, scrub_data, scrub_paths
from moshpit.project_types import DEFAULT_TYPES, as_list, dump_stored, parse_stored
from moshpit.gates.errors import GateError
from moshpit.integrations.config import ConfigError
from moshpit.loader import Discovery as DiscoveryDef
from moshpit.safe_read import ReadError, read_text_safe, write_bytes_under, write_new_under

# key: (title, required). Keys are unique across both documents.
BRIEF = {
    "goal": ("Goal", True), "metric": ("Success metric", True), "owner": ("Decision owner", True),
    "users": ("Users", True), "scope": ("Scope", True), "out_of_scope": ("Out of scope", True),
    "acceptance": ("Acceptance criteria", True), "requirements": ("Requirements", True),
    "prework": ("Pre-work", False), "assumptions": ("Assumptions", False),
    "open_decisions": ("Open decisions", False), "extras": ("Optional extras", False),
    "questions": ("Open questions", False),
}
ARCHITECTURE = {
    "current_state": ("Current state", True), "decisions": ("Decisions", True),
    "risks": ("Risks and unknowns", True), "roadmap": ("First roadmap", True),
    "costs": ("Non-personnel costs", False),
}
DOCS = {"brief": BRIEF, "architecture": ARCHITECTURE}
DOC_OF = {key: doc for doc, sections in DOCS.items() for key in sections}
DOC_OF_ROLE = {"analyst": "brief", "architect": "architecture"}
PRIORITIES = ("must", "should", "could")
CHALLENGES = {"ba_on_architecture": ("analyst", "BA on architecture"),
              "architect_on_brief": ("architect", "Architect on brief")}
CHALLENGE_VERDICTS = ("ok", "concerns")
MAX_ATTACHMENT = 10 * 1024 * 1024
MAX_SECTION_CHARS = 20_000
GATE_TITLE = "Sign the brief, architecture and estimate"
DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
# An @owner is a handle: at the start of the line, after a space, "(" or "[" — dots may sit inside the
# name ("@jan.nowak"); not an email (the @ sits inside a word) and not a package name ("@types/node").
# The word forms carry their value so a placeholder ("owner: TBD") does not count as an owner.
OWNER_RE = re.compile(r"(?:^|[\s(\[])@([\w-]+(?:\.[\w-]+)*)(?![\w/-])"
                      r"|\b(?:owners?|owned by|owns)\b\s*[:=-]?\s*([^,\n]+)", re.I)
# A value is an owner only under a positive rule: it starts with "-", "–", "—" or "?" and is no owner;
# leading wrapping characters (space, brackets, quotes, markup) are dropped; what remains must start
# with a letter or "@" (a date is no owner) and must not start with a placeholder word — the word ends
# there or is followed by a non-letter, so "Tbdowski" and "Nonet team" are owners.
NOT_AN_OWNER_START = ("-", "–", "—", "?")
OWNER_LEAD_DROP = " [(<{'\"'*_`;"
PLACEHOLDER_OWNERS = ("tbd", "tbc", "none", "n/a", "to be decided", "no owner yet", "@tbd")
# A line is settled only by a status marker — no list of excluded words:
#   start: after the bullet/number and an optional id, "[CLOSED]"/"[decided]" — then end of line, a
#          space or one of ". : ( – —"; or CLOSED/DECIDED followed by end of line or one of ": . ( – —"
#          with no space, or ". - – — (" after a space (a bare hyphen needs the space: "closed-source"
#          is a compound); "Decided on YYYY-MM-DD" likewise (":" "." or end). "," "!" "?" do not settle.
#   label: "Closed:"/"Decided:" right after ". ", "; " or " - ".
#   end:   the word CLOSED/DECIDED (optional date, optional final ".") after ". ; - – —" and a space,
#          or a trailing bracket holding only that word and an optional date.
SETTLED_START_RE = re.compile(
    r"^(?:[-*+]|\d+[.)])?\s*(?:[A-Z]{1,3}-\d+[:.-]?\s*)?"
    r"(?:\[(?:closed|decided)\](?=$|[\s.(:–—])"
    r"|(?:closed|decided)\b(?=$|[.(:–—]|\s+[.:\-–—(])"
    r"|\bdecided\s+on\s+\d{4}-\d{2}-\d{2}(?=$|[.:]))", re.I)
SETTLED_LABEL_RE = re.compile(r"(?:\.\s|;\s|\s-\s)(?:closed|decided):", re.I)
SETTLED_END_RE = re.compile(r"[.;\-–—]\s+(?:closed|decided)(?:\s+\(?\d{4}-\d{2}-\d{2}\)?)?\s*\.?\s*$", re.I)
SETTLED_END_BRACKET_RE = re.compile(r"[\[(](?:closed|decided)(?:\s+\d{4}-\d{2}-\d{2})?[\])]\s*\.?\s*$", re.I)
D_REF_RE = re.compile(r"\bD-\d+\b")  # points at a recorded decision (D-n); its owner and date live there
EXISTING_RE = re.compile(r"existing[ -]systems?|greenfield|from scratch|nothing (?:exists|to reuse)|no (?:legacy|current) system", re.I)
TASK_ID_RE = re.compile(r"\b[A-Za-z]+\d*-T\d+\b")


def publish(bus, project_id: str, kind: str, **data) -> None:
    """A project event for the UI (SSE event name = kind)."""
    if bus:
        bus.publish({"project_id": project_id, "run_id": None, "kind": kind, **data})


def ddir(repo: Path | str) -> Path:
    return Path(repo) / ".moshpit" / "discovery"


PARTS = (".moshpit", "discovery")


def rel(*parts: str) -> str:
    return "/".join((*PARTS, *parts))


def _write(repo: Path, name: str, text: str) -> None:
    """Replace one Discovery file. No link below the repo is followed."""
    write_bytes_under(repo, PARTS, name, text.encode())


@contextmanager
def _saving(repo: Path, name: str) -> Iterator[None]:
    """Write one Discovery file and commit it, as one step under the repo lock. When the step fails, the earlier file
    comes back (a new one is removed), unless git cannot say what HEAD holds: then the new file stays, uncommitted.
    The error holds no path. Take no database write lock inside: the lock order is the database first, then the
    repo."""
    path = rel(name)
    with REPO_LOCK:
        try:
            old = snapshot(repo, path)
        except ReadError:  # never write through a link, and never overwrite what cannot be put back
            raise GateError(422, "DISCOVERY_FILE_UNREADABLE", f"{name} is a link or cannot be read") from None
        try:
            yield
        except Exception as e:
            restore_file(repo, path, old)  # never raises
            if getattr(e, "code", None) == "NOT_SAVED":  # a second file saved inside this one has said it
                raise
            raise GateError(409, "NOT_SAVED", f"saving {name} failed: {clean_error(e, repo)}") from None


# settings and state ---------------------------------------------------------------------------------

def settings(repo: Path | str) -> DiscoveryDef:
    """The `discovery:` block of project.yaml (defaults when missing or invalid)."""
    try:
        data = yaml.safe_load(read_text_safe(Path(repo) / ".moshpit" / "project.yaml")) or {}
        return DiscoveryDef(**(data.get("discovery") or {}))
    except Exception:
        return DiscoveryDef()


def _row(conn: sqlite3.Connection, project: dict) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM discovery WHERE project_id = ?", (project["id"],)).fetchone()


def ensure_row(conn: sqlite3.Connection, project: dict) -> None:
    """For a writer only: an INSERT, even an ignored one, holds the database lock until commit or close."""
    if _row(conn, project):
        return
    conn.execute("INSERT OR IGNORE INTO discovery (project_id, project_type, updated_at) VALUES (?,?,?)",
                 (project["id"], dump_stored(settings(project["repo_path"]).type), db.now()))


def state(conn: sqlite3.Connection, project: dict) -> dict:
    """Reads only. A project without a row (an older database) reads as one where Discovery has not started."""
    r = _row(conn, project)
    d = dict(r) if r else {
        "project_id": project["id"], "stage": "not_started", "verdict": None, "updated_at": None,
        "project_type": dump_stored(settings(project["repo_path"]).type), "ba_ready": 0, "architect_ready": 0,
        "ba_challenged": 0, "architect_challenged": 0, "lead_silent": 0}
    d["project_type"] = parse_stored(d["project_type"])
    d["verdict"] = json.loads(d["verdict"]) if d["verdict"] else None
    for k in ("ba_ready", "architect_ready", "ba_challenged", "architect_challenged", "lead_silent"):
        d[k] = bool(d[k])
    return d


def set_state(conn: sqlite3.Connection, project: dict, bus=None, **fields) -> None:
    ensure_row(conn, project)
    shown = "stage" in fields or "lead_silent" in fields  # the page shows both
    if "stage" in fields or "verdict" in fields:  # a new stage or a verdict ends "the lead did not answer"
        fields.setdefault("lead_silent", False)
    if "verdict" in fields and fields["verdict"] is not None:
        fields["verdict"] = db.dumps(fields["verdict"])
    for k, v in list(fields.items()):
        if isinstance(v, bool):
            fields[k] = int(v)
    fields["updated_at"] = db.now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE discovery SET {cols} WHERE project_id = ?", (*fields.values(), project["id"]))
    conn.commit()
    if shown:
        publish(bus, project["id"], "discovery", stage=state(conn, project)["stage"])


# documents (brief.md, architecture.md) ---------------------------------------------------------------

def _refused(e: ReadError, name: str) -> GateError:
    """The answer to a document the page cannot read: the file, and the reason. A file that is not UTF-8 is named as
    such, because the reason of the decode says only where the bytes stopped; a ReadError of another kind already
    names the file, so its own text is the reason. No path, and no text of the file."""
    why = f"{name} cannot be read: it is not UTF-8 text" if isinstance(e.__context__, UnicodeDecodeError) else str(e)
    return GateError(422, "DISCOVERY_FILE_UNREADABLE", why)


def read_sections(repo: Path | str, doc: str, *, max_bytes: int | None = None) -> dict[str, str]:
    """Section texts of a document. Only headings with a known title split sections, so text may use other headings.
    `max_bytes` refuses a bigger file (default: the safe-read default)."""
    path = ddir(repo) / f"{doc}.md"
    if not path.exists():
        return {}
    by_title = {t: k for k, (t, _) in DOCS[doc].items()}
    out: dict[str, list[str]] = {}
    cur = None
    for line in read_text_safe(path, max_bytes=max_bytes).splitlines():
        m = re.match(r"^## (.+?)\s*$", line)
        if m and m.group(1) in by_title:
            cur = by_title[m.group(1)]
            out[cur] = []
        elif cur is not None:
            out[cur].append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def _read_doc(repo: Path | str, doc: str) -> dict[str, str]:
    """The section texts of one document; an unreadable file is refused by its name, as get_doc refuses it."""
    try:
        return read_sections(repo, doc)
    except ReadError as e:
        raise _refused(e, f"{doc}.md") from None


def _write_doc(repo: Path, doc: str, sections: dict[str, str]) -> None:
    parts = [f"# {doc.capitalize()}\n"]
    for key, (title, _) in DOCS[doc].items():
        if sections.get(key):
            parts.append(f"## {title}\n\n{sections[key].strip()}\n")
    _write(repo, f"{doc}.md", scrub_paths("\n".join(parts)))


def check_text(doc: str, text: str) -> None:
    """A new section text. A line that reads as another section's heading would rewrite that section, unseen."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_SECTION_CHARS:
        raise GateError(422, "BAD_SECTION_TEXT", f"text must not be empty or longer than {MAX_SECTION_CHARS} characters")
    titles = {t for t, _ in DOCS[doc].values()}
    for line in text.strip().splitlines():  # the same lines and headings as read_sections
        m = re.match(r"^## (.+?)\s*$", line)
        if m and m.group(1) in titles:
            raise GateError(422, "BAD_SECTION_TEXT", f"text must not hold the line '## {m.group(1)}': "
                            "it is the heading of a section")


def _note_section(conn: sqlite3.Connection, pid: str, section: str, complete: bool | None = None) -> bool:
    """The row of a written section; returns its completeness flag. None keeps the stored flag, decided inside the
    statement."""
    ts, given = db.now(), None if complete is None else int(complete)
    conn.execute(
        "INSERT INTO brief_section (project_id, section, doc, uid, complete, updated_at, created_at)"
        " VALUES (?,?,?,?,?,?,?) ON CONFLICT(project_id, section) DO UPDATE SET complete = COALESCE(?, complete),"
        " updated_at = excluded.updated_at", (pid, section, DOC_OF[section], db.new_uid(), given or 0, ts, ts, given))
    return bool(conn.execute("SELECT complete FROM brief_section WHERE project_id = ? AND section = ?",
                             (pid, section)).fetchone()["complete"])


def update_section(conn: sqlite3.Connection, bus, project: dict, section: str, text: str | None = None,
                   complete: bool | None = None, *, actor_type: str, actor_id: str, doc: str | None = None) -> dict:
    """Write a section (text), set its completeness flag, or both. `doc` limits the keys an agent may use."""
    if section not in DOC_OF or (doc and DOC_OF[section] != doc):
        keys = ", ".join(DOCS[doc] if doc else DOC_OF)
        raise GateError(422, "UNKNOWN_SECTION", f"unknown section '{section}'; use one of {keys}")
    doc = DOC_OF[section]
    if text is None and complete is None:
        raise GateError(422, "NOTHING_TO_UPDATE", "give text, complete, or both")
    if text is not None:
        check_text(doc, text)
    pid, repo = project["id"], Path(project["repo_path"])
    title = DOCS[doc][section][0]
    commit = None
    if text is None:
        sections = _read_doc(repo, doc)
    else:
        with REPO_LOCK:  # read, change and write as one step: a second writer must see this one's text
            sections = _read_doc(repo, doc)
            sections[section] = text.strip()
            with _saving(repo, f"{doc}.md"):
                _write_doc(repo, doc, sections)
                commit = commit_paths(repo, [rel(f"{doc}.md")], f"Update {doc}: {title}")
    if not sections.get(section):
        raise GateError(409, "SECTION_EMPTY", f"section '{section}' has no text yet")
    done = _note_section(conn, pid, section, complete)
    audit.record(conn, pid, "updated discovery section", doc, section,
                 {"complete": done, "text_changed": text is not None, "commit": commit},
                 actor_type=actor_type, actor_id=actor_id)
    conn.commit()
    publish(bus, pid, "discovery", stage=state(conn, project)["stage"], section=section, doc=doc, complete=done)
    return get_doc(conn, project, doc)


def decision_owner(data_dir: Path | str | None, project_id: str, maker: str) -> str:
    """Who decides in a new project: the project owner (the `label` seat), else `maker`, the one who made it."""
    try:
        name = seats.project_owner(data_dir, project_id)
    except ConfigError:  # shown on the project page as its config error
        name = None
    # one line, and no leading "#": "## Scope" would be read as the heading of another section
    name = " ".join((name or "").split()).lstrip("# ")
    return name or ("The person who made this project" if maker == NEUTRAL else maker)


def brief_with_owner(owner: str) -> str:
    """The brief.md of a new project: only its decision owner. The person can change it in the brief."""
    return scrub_paths(f"# Brief\n\n## {BRIEF['owner'][0]}\n\n{owner}\n")


def note_decision_owner(conn: sqlite3.Connection, project_id: str, repo: Path | str) -> None:
    """After a registration: mark the decision owner of a first brief as complete. A first brief holds nothing else,
    and the project has no section noted yet, so this also ends a registration that failed half way. A section that
    was noted before keeps its flag."""
    try:
        sections = read_sections(repo, "brief")
    except (ReadError, OSError):  # the page says what is wrong with the file
        return
    if set(sections) != {"owner"} or not sections["owner"]:
        return
    if conn.execute("SELECT 1 FROM brief_section WHERE project_id = ?", (project_id,)).fetchone():
        return
    _note_section(conn, project_id, "owner", True)
    conn.commit()


def _as_read(text: str) -> str:
    """What read_sections gives back for a section written with `text`."""
    return "\n".join(scrub_paths(text.strip()).splitlines())


def apply_brief_changes(conn: sqlite3.Connection, bus, project: dict, changes: dict[str, str], seen: dict[str, str],
                        source: str, *, actor_type: str, actor_id: str) -> str | None:
    """Write the section texts of an accepted proposal into the signed documents, in one commit (its id; None when
    every text was there already). `changes` is {section: new text}, `seen` the fingerprint (print_of) of what the
    signer read. All or nothing: refused when one of these sections has another text now than the one seen or the
    new one, so the same call can end a write that stopped half-way. Commits `conn`."""
    if not changes:
        raise GateError(422, "NOTHING_TO_UPDATE", "give at least one section")
    for section, text in changes.items():
        if section not in DOC_OF:
            raise GateError(422, "UNKNOWN_SECTION", f"unknown section '{section}'; use one of {', '.join(DOC_OF)}")
        check_text(DOC_OF[section], text)
    pid, repo = project["id"], Path(project["repo_path"])
    if not conn.in_transaction:
        db.begin_write(conn)  # the approval and the documents stay as they are until the write is noted
    if not conn.execute("SELECT 1 FROM approval WHERE project_id = ? AND id = ? AND gate = 'proposal'"
                        " AND status = 'approved'", (pid, source)).fetchone():
        raise GateError(409, "PROPOSAL_NOT_APPROVED", f"{source} is not an approved proposal")
    docs = [d for d, sections in DOCS.items() if changes.keys() & sections.keys()]
    with REPO_LOCK:
        try:
            texts = {d: read_sections(repo, d) for d in docs}
            pending = [s for s, t in changes.items() if texts[DOC_OF[s]].get(s) != _as_read(t)]
            stale = changed_since(repo, seen, pending)
        except (OSError, ReadError):
            raise GateError(422, "DISCOVERY_FILE_UNREADABLE", "the brief or the architecture cannot be read") from None
        if stale:
            raise GateError(409, "TEXT_CHANGED", f"the text changed since it was read: {', '.join(stale)}")
        for section, text in changes.items():
            texts[DOC_OF[section]][section] = text.strip()
        with ExitStack() as saving:  # both files are saved, or both come back
            for doc in docs:
                saving.enter_context(_saving(repo, f"{doc}.md"))
                _write_doc(repo, doc, texts[doc])
            titles = ", ".join(DOCS[DOC_OF[s]][s][0] for s in changes)
            commit = commit_paths(repo, [rel(f"{d}.md") for d in docs], f"Apply {source}: {titles}")
    done = {section: _note_section(conn, pid, section) for section in changes}
    audit.record(conn, pid, "applied brief changes", "approval", source,
                 {"sections": list(changes), "commit": commit}, actor_type=actor_type, actor_id=actor_id)
    conn.commit()
    for section, complete in done.items():
        publish(bus, pid, "discovery", stage=state(conn, project)["stage"], section=section, doc=DOC_OF[section],
                complete=complete)
    return commit


def get_doc(conn: sqlite3.Connection, project: dict, doc: str) -> dict:
    try:
        texts = read_sections(project["repo_path"], doc)
    except ReadError as e:  # a document saved in another encoding, a link or a folder: the page names the file
        raise _refused(e, f"{doc}.md") from None
    flags = {r["section"]: r for r in conn.execute("SELECT * FROM brief_section WHERE project_id = ?", (project["id"],))}
    items = [{"section": k, "title": t, "text": texts.get(k, ""),
              "complete": bool(flags[k]["complete"]) if k in flags else False, "required": req,
              "updated_at": flags[k]["updated_at"] if k in flags else None}
             for k, (t, req) in DOCS[doc].items()]
    req = [i for i in items if i["required"]]
    return {"doc": doc, "sections": items, "required_total": len(req),
            "required_complete": sum(1 for i in req if i["complete"] and i["text"])}


def print_of(texts: dict[str, str]) -> dict[str, str]:
    """The fingerprint of what a reader of the documents saw: one hash for each section that has text."""
    return {k: hashlib.sha256(v.encode()).hexdigest() for k, v in texts.items() if v}


def estimate_print(repo: Path | str) -> dict[str, str]:
    """The estimate's part of the fingerprint; empty while there is none, so one that appears is a change."""
    return print_of({"estimate": read_text_safe(estimate_path(repo))}) if read_estimate(repo) else {}


def fingerprint(repo: Path | str) -> dict[str, str]:
    """The fingerprint of the brief, the architecture and the estimate as they are now."""
    return print_of({k: v for doc in DOCS for k, v in _read_doc(repo, doc).items()}) | estimate_print(repo)


def changed_since(repo: Path | str, seen: dict[str, str], keys: list[str] | None = None) -> list[str]:
    """The titles of the sections whose text is another one than the reader of `seen` saw; `keys` limits the look."""
    now = fingerprint(repo)
    titles = {key: title for doc in DOCS.values() for key, (title, _) in doc.items()} | {"estimate": "Estimate"}
    return [title for key, title in titles.items()
            if (keys is None or key in keys) and now.get(key) != seen.get(key)]


def missing_required(conn: sqlite3.Connection, project: dict, doc: str) -> list[str]:
    return [i["section"] for i in get_doc(conn, project, doc)["sections"]
            if i["required"] and not (i["complete"] and i["text"])]


def documents_text(conn: sqlite3.Connection, project: dict, docs: tuple[str, ...] = ("brief", "architecture"),
                   limit: int | None = None, omit: tuple[str, ...] = ()) -> str:
    """Section texts for a prompt. `limit` cuts each section to that many characters, `omit` names sections that
    are left out."""
    parts = []
    for doc in docs:
        parts.append(f"# {doc.capitalize()}")
        parts += [f"## {s['title']} ({'complete' if s['complete'] else 'open'})\n"
                  f"{s['text'] if limit is None or len(s['text']) <= limit else s['text'][:limit] + ' ...'}"
                  for s in get_doc(conn, project, doc)["sections"] if s["text"] and s["section"] not in omit] or ["(empty)"]
    return "\n\n".join(parts)


def signed_text(conn: sqlite3.Connection, project: dict) -> str:
    """All that a signature of the Discovery gate covers, for a signer who does not have the page."""
    repo = project["repo_path"]
    estimate = read_text_safe(estimate_path(repo)) if read_estimate(repo) else "No estimate yet."
    return f"{documents_text(conn, project)}\n\n# Estimate\n\n{estimate}"


# estimate -------------------------------------------------------------------------------------------

def estimate_path(repo: Path | str) -> Path:
    return ddir(repo) / "estimate.yaml"


def read_estimate(repo: Path | str) -> dict | None:
    f = estimate_path(repo)
    if not f.exists():
        return None
    try:
        text = read_text_safe(f)
    except ReadError as e:
        raise GateError(422, "ESTIMATE_UNREADABLE", str(e)) from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise GateError(422, "ESTIMATE_UNREADABLE", "estimate.yaml is not valid YAML") from None
    return data if isinstance(data, dict) and isinstance(data.get("epics"), list) else None


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        return None
    try:
        return float(v)
    except ValueError:
        return None


def normalize_estimate(raw) -> dict:
    """Shape the estimate. Raises GateError for a broken structure; content problems come from estimate_problems."""
    if not isinstance(raw, dict) or not isinstance(raw.get("epics"), list) or not raw["epics"]:
        raise GateError(422, "BAD_ESTIMATE", "the estimate needs a non-empty list 'epics'")
    epics, seen = [], set()
    for e in raw["epics"]:
        if not isinstance(e, dict) or not str(e.get("id", "")).strip() or not str(e.get("title", "")).strip():
            raise GateError(422, "BAD_ESTIMATE", "every epic needs an id and a title")
        if not isinstance(e.get("tasks", []), list):
            raise GateError(422, "BAD_ESTIMATE", f"epic {e['id']}: tasks must be a list")
        tasks = []
        for t in e.get("tasks", []):
            if not isinstance(t, dict) or not str(t.get("id", "")).strip() or not str(t.get("title", "")).strip():
                raise GateError(422, "BAD_ESTIMATE", f"epic {e['id']}: every task needs an id and a title")
            tid = str(t["id"]).strip()
            if tid in seen:
                raise GateError(422, "BAD_ESTIMATE", f"task id {tid} is used twice")
            seen.add(tid)
            hours = _num(t.get("hours"))
            refs = t.get("refs") or []
            tasks.append({
                "id": tid, "title": str(t["title"]).strip(), "role": (str(t["role"]).strip() or None) if t.get("role") else None,
                "hours": hours, "priority": str(t.get("priority") or "").strip().lower() or None,
                "input": str(t.get("input") or "").strip() or None, "output": str(t.get("output") or "").strip() or None,
                "refs": [str(r) for r in refs] if isinstance(refs, list) else [str(refs)],
                "blocker": str(t["blocker"]).strip() if t.get("blocker") else None,
                "assumption": str(t["assumption"]).strip() if t.get("assumption") else None})
        epics.append({"id": str(e["id"]).strip(), "title": str(e["title"]).strip(),
                      "conditional": bool(e.get("conditional", False)), "tasks": tasks})
    return {"epics": epics}


def _tasks(est: dict):
    for e in est["epics"]:
        for t in e["tasks"]:
            yield e, t


def estimate_problems(est: dict, max_hours: float, roles: set[str] | None = None) -> list[str]:
    out = []
    ids = {t["id"] for _, t in _tasks(est)}
    for _, t in _tasks(est):
        miss = [f for f in ("role", "hours", "input", "output") if not t.get(f)]
        if t["priority"] not in PRIORITIES:
            out.append(f"{t['id']}: priority must be one of {', '.join(PRIORITIES)}")
        if t["priority"] == "must" and miss:
            out.append(f"{t['id']}: a must task needs {', '.join(miss)}")
        elif miss and "hours" in miss:
            out.append(f"{t['id']}: hours are missing")
        if t["hours"] is not None and t["hours"] <= 0:
            out.append(f"{t['id']}: hours must be above 0")
        if t["hours"] and t["hours"] > max_hours:
            out.append(f"{t['id']}: {t['hours']:g} h is over the limit of {max_hours:g} h; split the task")
        if roles is not None and t["role"] and t["role"] not in roles:
            out.append(f"{t['id']}: unknown role '{t['role']}'")
        for ref in TASK_ID_RE.findall(t["blocker"] or ""):
            if ref not in ids:
                out.append(f"{t['id']}: blocker names task {ref}, which does not exist")
    return out


def estimate_totals(est: dict, overhead: dict) -> dict:
    by_role: dict[str, float] = {}
    by_prio = {p: 0.0 for p in PRIORITIES}
    total, n = 0.0, 0
    for _, t in _tasks(est):
        n += 1
        h = t["hours"] or 0.0
        total += h
        by_role[t["role"] or "unassigned"] = by_role.get(t["role"] or "unassigned", 0.0) + h
        if t["priority"] in by_prio:
            by_prio[t["priority"]] += h
    ov = {k: round(total * float(rate), 1) for k, rate in overhead.items()}
    ov_total = round(sum(ov.values()), 1)
    return {"epics": len(est["epics"]), "tasks": n, "hours": round(total, 1),
            "by_role": {k: round(v, 1) for k, v in by_role.items()},
            "by_priority": {k: round(v, 1) for k, v in by_prio.items()},
            "overhead": {**ov, "total": ov_total, "rates": {k: float(v) for k, v in overhead.items()}},
            "total_hours": round(total + ov_total, 1)}


def estimate_view(conn: sqlite3.Connection, project: dict) -> dict | None:
    est = read_estimate(project["repo_path"])
    if est is None:
        return None
    # A file a person edited by hand is shaped here and in run_checks, not in read_estimate: the gate and signed_text
    # only ask whether an estimate is there, so a refusal in the read could break pages that show no estimate.
    est = normalize_estimate(est)
    s = settings(project["repo_path"])
    roles = {r["id"] for r in conn.execute("SELECT id FROM role WHERE project_id = ? AND status = 'active'", (project["id"],))}
    return {"epics": est["epics"], "totals": estimate_totals(est, s.overhead.model_dump()),
            "problems": estimate_problems(est, s.max_task_hours, roles)}


def write_estimate(conn: sqlite3.Connection, bus, project: dict, raw, *, actor_type: str, actor_id: str) -> dict:
    est = normalize_estimate(raw)
    repo = Path(project["repo_path"])
    with _saving(repo, "estimate.yaml"):
        _write(repo, "estimate.yaml", yaml.safe_dump(scrub_data(est), sort_keys=False, allow_unicode=True))
        commit = commit_paths(repo, [rel("estimate.yaml")], "Update estimate")
    view = estimate_view(conn, project)
    assert view is not None  # the estimate was written just above
    audit.record(conn, project["id"], "wrote estimate", "estimate", "estimate",
                 {"tasks": view["totals"]["tasks"], "hours": view["totals"]["hours"], "problems": len(view["problems"]),
                  "commit": commit}, actor_type=actor_type, actor_id=actor_id)
    conn.commit()
    publish(bus, project["id"], "discovery", stage=state(conn, project)["stage"], doc="estimate")
    return view


def write_roadmap_draft(conn: sqlite3.Connection, bus, project: dict, raw, *, actor_type: str, actor_id: str) -> list[dict]:
    """Store the architect's structured roadmap draft. Returns the problems; with any, nothing was written and an
    earlier draft stays. The text is checked first (caps before any walk), then scrubbed of local paths, then stored
    through `roadmap_draft.write`, which checks it again. The Markdown "roadmap" section is not touched."""
    draft, problems = roadmap_draft.validate(raw)
    if draft is None:
        return problems
    repo = Path(project["repo_path"])
    with _saving(repo, roadmap_draft.NAME):
        problems = roadmap_draft.write(project, scrub_data(draft))
        if problems:
            return problems
        commit = commit_paths(repo, [rel(roadmap_draft.NAME)], "Update roadmap draft")
    audit.record(conn, project["id"], "wrote roadmap draft", "roadmap_draft", "roadmap_draft",
                 {"phases": len(draft["phases"]), "items": sum(len(p["items"]) for p in draft["phases"]), "commit": commit},
                 actor_type=actor_type, actor_id=actor_id)
    conn.commit()
    publish(bus, project["id"], "discovery", stage=state(conn, project)["stage"], doc="roadmap_draft")
    return []


# challenge and verdict ------------------------------------------------------------------------------

def read_challenge(repo: Path | str) -> dict[str, dict | None]:
    out: dict[str, dict | None] = {k: None for k in CHALLENGES}
    f = ddir(repo) / "challenge.md"
    if not f.exists():
        return out
    cur: str | None = None
    buf: dict[str, list[str]] = {}
    try:
        lines = read_text_safe(f).splitlines()
    except ReadError as e:
        raise _refused(e, "challenge.md") from None
    for line in lines:
        m = re.match(r"^## (\S+)\s*$", line)
        if m and m.group(1) in CHALLENGES:
            cur = m.group(1)
            buf[cur] = []
        elif cur:
            buf[cur].append(line)
    for k, lines in buf.items():
        body = "\n".join(lines).strip()
        m = re.match(r"^Verdict:\s*(\w+)\s*\n?", body)
        out[k] = {"verdict": m.group(1) if m else None, "text": body[m.end():].strip() if m else body}
    return out


def write_challenge(conn: sqlite3.Connection, bus, project: dict, role: str, text: str, verdict: str, *,
                    actor_id: str) -> dict:
    key = next((k for k, (r, _) in CHALLENGES.items() if r == role), None)
    if not key:
        raise GateError(403, "NOT_A_DISCOVERY_ROLE", "only the analyst and the architect write a challenge")
    if verdict not in CHALLENGE_VERDICTS:
        raise GateError(422, "BAD_VERDICT", "verdict must be ok or concerns")
    if not text.strip() or len(text) > MAX_SECTION_CHARS:
        raise GateError(422, "BAD_TEXT", f"text must not be empty or longer than {MAX_SECTION_CHARS} characters")
    repo = Path(project["repo_path"])
    with REPO_LOCK:  # read, change and write as one step: the other role's entry must not be lost
        cur = read_challenge(repo)
        cur[key] = {"verdict": verdict, "text": text.strip()}
        parts = ["# Challenge\n"]
        for k in CHALLENGES:
            entry = cur[k]
            if entry:
                parts.append(f"## {k}\n\nVerdict: {entry['verdict']}\n\n{entry['text']}\n")
        with _saving(repo, "challenge.md"):
            _write(repo, "challenge.md", scrub_paths("\n".join(parts)))
            commit = commit_paths(repo, [rel("challenge.md")], f"Write challenge: {CHALLENGES[key][1]}")
    flag = "ba_challenged" if role == "analyst" else "architect_challenged"
    set_state(conn, project, bus, **{flag: True})
    audit.record(conn, project["id"], "wrote challenge", "challenge", key, {"verdict": verdict, "commit": commit},
                 actor_type="agent", actor_id=actor_id)
    conn.commit()
    publish(bus, project["id"], "discovery", stage=state(conn, project)["stage"], doc="challenge")
    return cur


LEAD_ROUNDS = 3  # how often the lead judges before the person has to decide
NOTE_MAX = 2000


def ready_verdict(st: dict) -> bool:
    return st["stage"] == "ready" and (st["verdict"] or {}).get("best") is True


def override_reason(st: dict) -> str | None:
    """Why a signature now would be an override, or None after a ready verdict."""
    if ready_verdict(st):
        return None
    return "the last verdict is not yet" if (st["verdict"] or {}).get("best") is False else "no verdict yet"


def fix_rounds(conn: sqlite3.Connection, pid: str) -> int:
    """Fix rounds the lead opened since the person last sent Discovery back. Audit rows cannot be changed or deleted."""
    return conn.execute(
        "SELECT COUNT(*) FROM audit_event WHERE project_id = ?1 AND action = 'opened fix round' AND rowid > COALESCE("
        "(SELECT MAX(rowid) FROM audit_event WHERE project_id = ?1 AND action = 'sent back discovery'), 0)",
        (pid,)).fetchone()[0]


def lost_notes(conn: sqlite3.Connection, pid: str) -> set[str]:
    """Roles that did not get the note of the running fix round: nothing works on it for them. A note that was
    delivered or dropped afterwards is no longer lost: the row that resolved it comes after."""
    return {r["object_id"] for r in conn.execute(
        "SELECT object_id FROM audit_event WHERE project_id = ?1 AND action = 'fix note not delivered' AND rowid > "
        "(SELECT COALESCE(MAX(rowid), 0) FROM audit_event WHERE project_id = ?1 AND action IN"
        " ('opened fix round', 'sent back discovery'))"
        " AND NOT EXISTS (SELECT 1 FROM audit_event later WHERE later.project_id = audit_event.project_id"
        " AND later.object_id = audit_event.object_id AND later.action IN ('fix note delivered', 'fix note dropped')"
        " AND later.rowid > audit_event.rowid)", (pid,))}


def write_verdict(conn: sqlite3.Connection, bus, project: dict, best: bool, summary: str, tradeoffs: list[str], *,
                  actor_id: str, then=None) -> dict:
    """`then(verdict)` runs under the write lock before anything is written: it may refuse, add rows, and returns
    state fields. They, its rows and the verdict are one commit."""
    if not summary.strip():
        raise GateError(422, "BAD_TEXT", "give a summary")
    tradeoffs = [str(t).strip() for t in tradeoffs if str(t).strip()]
    v = {"best": bool(best), "summary": summary.strip(), "tradeoffs": tradeoffs}
    repo = Path(project["repo_path"])
    body = (f"# Verdict\n\n## best_we_can_ship\n\n{'yes' if v['best'] else 'no'}: {v['summary']}\n\n"
            "## tradeoffs\n\n" + ("\n".join(f"- {t}" for t in tradeoffs) or "none") + "\n")
    # The database write lock, then the repo lock. Held until set_state commits, so the file and the row are one writer's.
    db.begin_write(conn)
    fields = then(v) if then else {}
    with _saving(repo, "verdict.md"):
        _write(repo, "verdict.md", scrub_paths(body))
        commit = commit_paths(repo, [rel("verdict.md")], "Write verdict")
    audit.record(conn, project["id"], "wrote verdict", "verdict", "verdict", {"best": v["best"], "commit": commit},
                 actor_type="agent", actor_id=actor_id)
    set_state(conn, project, bus, verdict=v, **fields)  # commits
    return v


# checks ---------------------------------------------------------------------------------------------

def _lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines()
            if re.match(r"^\s*(?:[-*+]|\d+[.)]|OD-\d+|[A-Z]{1,3}-\d+)", ln)]


def _word_before(text: str, idx: int) -> str:
    """The last word before text[idx]: brackets and punctuation removed, lowercased."""
    head = text[:idx].replace("(", " ").replace(")", " ").rstrip(".,;:!? \t-")
    return head.rsplit(None, 1)[-1].lower() if head.strip() else ""


def _strip_markup(ln: str) -> str:
    """Markdown emphasis and code markup removed before matching: "**", "__" and backticks."""
    return ln.replace("**", "").replace("__", "").replace("`", "")


def _is_owner_value(val: str) -> bool:
    """True when the value names a real owner — the positive rule: a value starting with "-", "–", "—"
    or "?" is no owner; leading wrapping characters are dropped; what remains must start with a letter
    or "@" (a date is no owner) and must not start with a placeholder word unless a letter follows it."""
    v = val.strip()
    if v[:1] in NOT_AN_OWNER_START:
        return False
    v = v.lstrip(OWNER_LEAD_DROP)
    if not v or not (v[0].isalpha() or v[0] == "@"):
        return False
    low = v.lower()
    return not any(low.startswith(p) and (len(low) == len(p) or not low[len(p)].isalpha()) for p in PLACEHOLDER_OWNERS)


def _is_settled(ln: str) -> bool:
    """True only for a status marker (see the SETTLED_* regexes); the word anywhere else keeps the line open."""
    ln = _strip_markup(ln)
    if SETTLED_START_RE.match(ln):
        return True
    if SETTLED_LABEL_RE.search(ln):
        return True
    return SETTLED_END_RE.search(ln) is not None or SETTLED_END_BRACKET_RE.search(ln) is not None


def _has_owner(ln: str) -> bool:
    """True when the line names a real owner: an @handle, or a word form whose value is not a placeholder.
    "no owner yet" is a negation and names nobody."""
    ln = _strip_markup(ln)
    for m in OWNER_RE.finditer(ln):
        if m.lastindex == 2 and _word_before(ln, m.start()) == "no":
            continue
        # A bare handle arrives without its "@": put it back, so a digit-first handle ("@4dam") is an
        # owner just like "owner: @4dam" is, and "@tbd" stays a refused placeholder.
        val = f"@{m.group(1)}" if m.lastindex == 1 else m.group(2)
        if _is_owner_value(val):
            return True
    return False


def run_checks(conn: sqlite3.Connection, project: dict) -> dict:
    """The check list of the spec (4.1). Failing checks do not block signing; extras_listed is a warning only."""
    repo = Path(project["repo_path"])
    docs = {d: get_doc(conn, project, d) for d in DOCS}
    sec = {s["section"]: s for d in docs.values() for s in d["sections"]}
    st = state(conn, project)
    s = settings(repo)
    est = read_estimate(repo)
    if est is not None:
        est = normalize_estimate(est)  # as in estimate_view: the checks name the epic or the task, not an internal error
    out: list[dict] = []

    def add(cid, ok, detail, warning=False):
        out.append({"id": cid, "ok": bool(ok), "detail": detail, "warning": warning})

    bad = [k for k in ("goal", "metric", "owner") if not (sec[k]["complete"] and sec[k]["text"])]
    add("goal_metric_owner", not bad, "goal, metric and owner are complete" if not bad else f"not complete: {', '.join(bad)}")

    if est is None:
        add("must_tasks_complete", False, "no estimate yet")
        add("task_size", False, "no estimate yet")
    else:
        bad = [t["id"] for _, t in _tasks(est)
               if t["priority"] == "must" and not (t["role"] and t["hours"] and t["input"] and t["output"])]
        add("must_tasks_complete", not bad,
            "every must task has role, hours, input and output" if not bad else f"incomplete must tasks: {', '.join(bad)}")
        big = [f"{t['id']} ({t['hours']:g} h)" for _, t in _tasks(est) if t["hours"] and t["hours"] > s.max_task_hours]
        add("task_size", not big,
            f"no task over {s.max_task_hours:g} h" if not big else f"over {s.max_task_hours:g} h: {', '.join(big)}")

    risks = sec["risks"]
    ids = {t["id"] for _, t in _tasks(est)} if est else set()
    missing_blockers = sorted({r for _, t in (_tasks(est) if est else []) for r in TASK_ID_RE.findall(t["blocker"] or "")
                               if r not in ids})
    ok = bool(risks["text"] and risks["complete"]) and not missing_blockers
    detail = ("every risk is a PoC task or an assumption" if ok else
              ("risks are not marked complete" if not (risks["text"] and risks["complete"]) else
               f"blocker tasks do not exist: {', '.join(missing_blockers)}"))
    add("unknowns_handled", ok, detail)

    add("out_of_scope", bool(sec["out_of_scope"]["text"]), "out of scope is listed" if sec["out_of_scope"]["text"] else "out of scope is empty")
    add("extras_listed", bool(sec["extras"]["text"]), "extras are listed" if sec["extras"]["text"] else "no optional extras listed",
        warning=True)

    lines = _lines(sec["open_decisions"]["text"]) + _lines(sec["prework"]["text"])
    # a line that carries a status marker, or that points at a recorded D-n decision, is no longer open: skip it
    open_lines = [ln for ln in lines if not (_is_settled(ln) or D_REF_RE.search(ln))]
    bad = [ln[:40] for ln in open_lines if not (_has_owner(ln) and DATE_RE.search(ln))]
    add("owners_dates", not bad, "every open decision and pre-work line has an owner and a date" if not bad
        else f"{len(bad)} line(s) without owner or date: {'; '.join(bad)}"
             " | a line counts as settled when it starts with CLOSED: or Decided: or ends with . CLOSED "
             "or (CLOSED); write the owner as owner: <name> or @name")

    cs = sec["current_state"]["text"]
    add("existing_system", bool(EXISTING_RE.search(cs)),
        "the existing-system check is written" if EXISTING_RE.search(cs) else "current state does not mention the existing-system check")

    from moshpit.flow import sources  # sources imports this module
    srcs = sources.list_sources(repo)
    if srcs:
        open_ = [x["id"] for x in srcs if x.get("status") != "fetched"]
        add("sources_fetched", not open_, "every source has a snapshot" if not open_
            else f"no snapshot yet: {', '.join(open_)}", warning=True)
        text = "\n".join(x["text"] or "" for x in sec.values())
        refs, known = sources.cited(text), {x["id"] for x in srcs}
        unknown = sorted(refs - known)
        uncited = sorted({x["id"] for x in srcs if x.get("status") == "fetched"} - refs)
        add("sources_cited", not unknown and not uncited,
            f"cites unknown sources: {', '.join(unknown)}" if unknown else
            f"not cited: {', '.join(uncited)}" if uncited else "every fetched source is cited",
            warning=not unknown)

    both = st["ba_challenged"] and st["architect_challenged"]
    add("challenge_done", both, "both challenges are written" if both else "waiting for a challenge")
    add("verdict", st["verdict"] is not None, "the lead wrote a verdict" if st["verdict"] else "no verdict yet")
    return {"checks": out, "ok": all(c["ok"] or c["warning"] for c in out)}


# material -------------------------------------------------------------------------------------------

def list_material(repo: Path | str) -> list[dict]:
    d = ddir(repo) / "material"
    if not d.is_dir():
        return []
    return [{"name": f.name, "size": f.stat().st_size} for f in sorted(d.iterdir()) if f.is_file()]


def safe_name(raw: str) -> str:
    """Base name only, letters digits dot dash underscore space, no leading dot, at most 100 characters."""
    name = re.split(r"[\\/]", raw or "")[-1].strip()
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).lstrip(". ")
    if not name:
        raise GateError(422, "BAD_FILE_NAME", "the file name is empty or not allowed")
    if len(name) > 100:
        stem, dot, ext = name.rpartition(".")
        name = (stem[:90] + dot + ext[:9]) if dot else name[:100]
    return name


def save_material(project: dict, filename: str, data: bytes) -> dict:
    if len(data) > MAX_ATTACHMENT:
        raise GateError(413, "FILE_TOO_LARGE", f"attachments are limited to {MAX_ATTACHMENT // (1024 * 1024)} MB")
    if not data:
        raise GateError(422, "EMPTY_FILE", "the file is empty")
    name = safe_name(filename)
    stem, dot, ext = name.rpartition(".")
    target, n = name, 1
    while True:  # never overwrite an earlier attachment: the create fails when anything holds the name
        try:
            write_new_under(Path(project["repo_path"]), (*PARTS, "material"), target, data)
            break
        except FileExistsError:
            n += 1
            target = f"{stem}-{n}.{ext}" if dot else f"{name}-{n}"
        except ReadError:  # a link or a file in place of a folder
            raise GateError(422, "DISCOVERY_FILE_UNREADABLE", "material is a link or cannot be written") from None
    return {"name": target, "size": len(data), "path": rel("material", target)}


# question bank --------------------------------------------------------------------------------------

def _bank_refused(why: str) -> GateError:
    """The answer to a bank file the prompt code cannot use: the file, and what is wrong with it. Fixed words only,
    never a value of the file: a YAML parser puts the file's own line in its error."""
    return GateError(422, "BANK_UNREADABLE", f"question-bank.yaml cannot be read: {why}")


def _bank_types(text: str) -> list[dict]:
    """The types a bank file holds, in the shape the prompt code reads them: a mapping whose `types` is a list of
    mappings, each with an id. The file is hand-edited, so a shape it does not have is refused by name."""
    try:
        data = yaml.safe_load(text) or {}  # an empty file is an empty bank, as before
    except yaml.YAMLError:
        raise _bank_refused("it is not valid YAML") from None
    types = data.get("types", []) if isinstance(data, dict) else None
    if not isinstance(types, list) or any(not isinstance(t, dict) or not t.get("id") for t in types):
        raise _bank_refused("it must be a mapping whose types is a list of types, each with an id")
    return types


def read_bank(repo: Path | str | None = None) -> list[dict]:
    """The question bank: the project's own file, else the one in the template."""
    f = ddir(repo) / "question-bank.yaml" if repo else None
    try:
        if f is None or not f.is_file():
            from importlib import resources
            text = read_text_safe(resources.files("moshpit").joinpath("template", "default", "discovery", "question-bank.yaml"),
                                  follow_symlinks=True)  # a package file, may be linked
        else:
            text = read_text_safe(f)
    except ReadError as e:
        raise GateError(422, "BANK_UNREADABLE", str(e)) from None
    return _bank_types(text)


def _role_groups(repo: Path | str | None, ptypes: list[str] | str, role: str) -> tuple[list[dict], dict[str, list[str]]]:
    """The project's types in its bank, and one role's question groups in them. Several types give the union:
    a group of the same name is merged, and a question that two types share is in it once."""
    bank = read_bank(repo)
    ids = as_list(ptypes) if ptypes else list(DEFAULT_TYPES)
    found = [t for i in ids if (t := next((x for x in bank if x["id"] == i), None))]
    if not found:
        found = [t for t in bank if t["id"] == "generic"][:1]
    groups: dict[str, list[str]] = {}
    for t in found:
        gs = t.get(role, [])
        if not isinstance(gs, list) or any(not isinstance(g, dict) or not isinstance(g.get("group"), str)
                                           or not isinstance(g.get("questions"), list) for g in gs):
            raise _bank_refused("the groups of a type must be a list, each with a text name and its questions a list")
        for g in gs:
            seen = groups.setdefault(g["group"], [])
            seen.extend(q for q in g["questions"] if q not in seen)
    return found, groups


def group_names(repo: Path | str | None, ptypes: list[str] | str, role: str) -> str:
    """What one role covers, in the words of the project's bank; "" when the bank gives it no group."""
    return ", ".join(" ".join(str(n).split())[:40] for n in _role_groups(repo, ptypes, role)[1])


def bank_text(repo: Path | str | None, ptypes: list[str] | str, role: str) -> str:
    """The question groups of one role for the project's types, as prompt text."""
    found, groups = _role_groups(repo, ptypes, role)
    if not found:
        return ""
    if len(found) == 1:
        head = f"Question bank for project type '{found[0]['id']}' ({found[0]['name']}), your groups:"
    else:
        names = ", ".join(f"'{t['id']}'" for t in found)
        head = f"Question bank for project types {names} (the questions of every type, none twice), your groups:"
    note = "Put the questions you need in one moshpit_ask_batch call, each with its kind. Do not write them in the chat."
    return "\n".join([head, *(f"- {name}: " + " ".join(qs) for name, qs in groups.items()), note])
