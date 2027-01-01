"""PO decisions: answers to business questions and outcomes of advisor proposals.

They live in the project repo as .moshpit/decisions.md, newest first, committed on every change.
Every task prompt and the lead digest carry them, so an answered question is not asked again.

    ### D-3: Should a cancelled booking free the slot at once?
    - Answer: Yes, at once.
    - Kind: question
    - Asked by: A-02 on T-7 (AP-12), blocking
    - Answered by: human, 2026-12-08T10:00:00+00:00
    - Context: the cancel flow

A replaced decision gets `- Replaced by: D-5`.
"""

import json
import logging
import re
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any

from moshpit import db
from moshpit.audit import decider_of, words
from moshpit.flow.gitio import commit_paths, restoring
from moshpit.privacy import scrub_paths
from moshpit.gates.errors import GateError
from moshpit.safe_read import ReadError, read_text_safe, write_bytes_under

log = logging.getLogger(__name__)

FILE = ".moshpit/decisions.md"
HEAD = "# Decisions\n\nDecisions of this project, each with who made it. Newest first. Agents: do not ask these again.\n"
KINDS = ("question", "proposal accepted", "proposal rejected", "gate", "exception", "reorder")
ENTRY_RE = re.compile(r"^### (D-\d+): (.*)$", re.M)
FIELDS = {"Answer": "answer", "Kind": "kind", "Asked by": "asked_by", "Answered by": "by", "Approval": "approval_id",
          "Authority": "authority", "Exception": "exception",
          "Context": "context", "Replaced by": "replaced_by", "Replaces": "replaces", "Note": "note",
          "Covers": "covers"}
MAX_PROMPT = 50
MAX_QUESTION = 500
MAX_CONTEXT = 2000
MAX_OPTIONS = 6


def _one_line(text: str | None, limit: int = 2000) -> str:
    return scrub_paths(" ".join(str(text or "").split()))[:limit]


def norm(question: str) -> str:
    """Case and spacing do not matter; a trailing question mark neither."""
    return _one_line(question).lower().rstrip(" ?.!")


def path(repo: Path | str) -> Path:
    return Path(repo) / FILE


def parse(text: str) -> list[dict]:
    out = []
    marks = list(ENTRY_RE.finditer(text))
    for i, m in enumerate(marks):
        body = text[m.end(): marks[i + 1].start() if i + 1 < len(marks) else len(text)]
        d: dict[str, Any] = {"id": m.group(1), "question": m.group(2).strip(), "answer": "", "kind": "question", "asked_by": "",
             "by": "", "approval_id": None, "authority": "", "exception": "", "context": "", "replaced_by": None,
             "replaces": None, "note": "", "covers": ""}
        for line in body.splitlines():
            key, sep, val = line.removeprefix("- ").partition(": ")
            if line.startswith("- ") and sep and key in FIELDS:
                d[FIELDS[key]] = val.strip()
        d["lead"] = d["by"].startswith("lead")
        out.append(d)
    return out


def list_decisions(repo: Path | str) -> list[dict]:
    f = path(repo)
    return parse(read_text_safe(f)) if f.is_file() else []


def for_agents(items: list[dict]) -> list[dict]:
    """The decisions an agent may see: roadmap moves are the PO's own and stay out."""
    return [d for d in items if d["kind"] != "reorder"]


def _readable_decisions(repo: Path | str) -> list[dict]:
    """The decisions for a read that must never fail the flow: an unreadable file counts as no decisions."""
    try:
        return list_decisions(repo)
    except (OSError, UnicodeError, ReadError) as e:
        log.warning("decisions file unreadable, treated as empty: %s", e)
        return []


def find_answer(repo: Path | str, question: str, asked_at: str | None = None) -> dict | None:
    """The live (not replaced) answer to the same question, if any. An answer the lead gave alone does not count when the
    person asked for something since, at `asked_at`: the question is open again."""
    q = norm(question)
    for d in _readable_decisions(repo):
        if d["kind"] == "question" and not d["replaced_by"] and norm(d["question"]) == q:
            if d["lead"] and asked_at and d["by"].rsplit(", ", 1)[-1] <= asked_at:
                continue
            return d
    return None


def answers_of_lead(repo: Path | str, question: str) -> str | None:
    """The live answers the lead gave alone to the same question, as `add` takes them in `replaces`."""
    q = norm(question)
    return ", ".join(d["id"] for d in _readable_decisions(repo) if d["kind"] == "question" and d["lead"]
                     and not d["replaced_by"] and norm(d["question"]) == q) or None


_KIND_PREFIX = re.compile(r"^(change|add|cut|pivot):\s*", re.I)


def _kind_and_topic(text: str) -> tuple[str, str]:
    """('cut', 'the list') for "Cut: the list"; ('', ...) without a kind prefix. The prefix is taken off once."""
    t = _one_line(text)
    m = _KIND_PREFIX.match(t)
    return (m.group(1).lower(), norm(t[m.end():])) if m else ("", norm(t))


def covering_decision(repo: Path | str, title: str, kind: str = "") -> dict | None:
    """The live decision that already covers an advisor proposal: the same kind and the same topic once case,
    spacing and a trailing question mark are ignored. A stored proposal decision must match the kind ("Add: X"
    never covers "Cut: X"); a question decision has no kind and covers the topic under any kind. Exact match on
    the text, no fuzzy matching. `kind` is the proposal kind when the title has no prefix; with no kind at all
    the topic alone is compared. Read from the file now, so a decision recorded a moment ago counts."""
    prefixed, topic = _kind_and_topic(title)
    kind = (kind or prefixed).lower()
    for d in _readable_decisions(repo):
        if d["replaced_by"] or d["kind"] not in ("question", "proposal accepted", "proposal rejected"):
            continue
        if d["kind"] == "question":
            if norm(d["question"]) == topic:
                return d
            continue
        k, t = _kind_and_topic(d["question"])
        if t == topic and (not kind or k == kind):
            return d
    return None


def _render(d: dict) -> str:
    lines = [f"### {d['id']}: {_one_line(d['question'], 500)}"]
    for label, key in FIELDS.items():
        if d.get(key):
            lines.append(f"- {label}: {_one_line(d[key])}")
    return "\n".join(lines) + "\n"


def _write(repo: Path | str, items: list[dict], message: str | None) -> None:
    text = HEAD + "".join("\n" + _render(d) for d in items)
    folder, name = FILE.split("/")
    data = text.encode()
    # With a commit, write and commit are one step: a failed commit puts the earlier file back.
    step: AbstractContextManager[dict] = restoring(repo, [FILE]) if message is not None else nullcontext({})
    with step as wrote:
        try:
            write_bytes_under(repo, (folder,), name, data)
        except ReadError:  # a link or a file in place of the folder
            raise GateError(422, "DECISIONS_NOT_SAVED", f"{folder} is a link or cannot be written") from None
        wrote[FILE] = data
        if message is not None:
            commit_paths(repo, [FILE], message)


def add(conn, project: dict, question: str, answer: str, *, kind: str = "question", by: str,
        asked_by: str = "", approval_id: str | None = None, context: str = "", note: str = "",
        replaces: str | None = None, covers: str = "", authority: str = "", exception: str = "",
        commit: bool = True) -> dict:
    """Write a new decision at the top. `by` says who answered: "human", "lead (autonomous)".
    `replaces`: the decision it takes the place of, or several as "D-3, D-1".
    With `commit=False` the file is written but not committed; the caller commits it together with its own files
    and puts the old bytes back if anything fails."""
    if kind not in KINDS:
        raise ValueError(f"unknown decision kind {kind}")
    if covers:  # narrow covers only; raises CoverError (a ValueError) otherwise
        from moshpit.gates import cover
        covers = "; ".join(f"{g} {sel}" for g, sel in cover.parse(covers))
    repo = project["repo_path"]
    n = db.next_id(conn, project["id"], "decision")  # takes the database write lock: no other add until commit
    items = list_decisions(repo)
    top = max((int(d["id"][2:]) for d in items if d["id"][2:].isdigit()), default=0)
    if n <= top:  # decisions written into the file by hand do not move the counter
        n = top + 1
        conn.execute("UPDATE counter SET value = ? WHERE project_id = ? AND name = 'decision'", (n, project["id"]))
    did = f"D-{n}"
    d = {"id": did, "question": question, "answer": answer, "kind": kind, "asked_by": asked_by,
         "by": f"{by}, {db.now()}", "approval_id": approval_id, "context": context, "note": note, "replaces": replaces,
         "covers": covers, "authority": authority, "exception": exception}
    if replaces:
        for old in items:
            if old["id"] in replaces.split(", "):
                old["replaced_by"] = did
    _write(repo, [d, *items], (f"Record decision {did}" + (f" (replaces {replaces})" if replaces else "")) if commit else None)
    return {**d, "lead": by.startswith("lead"), "replaced_by": None}


def answered_by(a: dict) -> str:
    """The "Answered by" line of a decision on an approval. A lead's answer keeps its "lead" start: pages read it."""
    kind, by = decider_of(a)
    if kind == "auto" and a.get("decider_kind") == "lead":  # a gate that a recorded decision covers
        return f"moshpit (covered by {by})"
    if kind == "lead":
        return "lead (autonomous)"
    return words(kind, by, "human")


def get(repo: Path | str, did: str) -> dict:
    for d in list_decisions(repo):
        if d["id"] == did:
            return d
    raise GateError(404, "DECISION_NOT_FOUND", f"no decision {did}")


def _made(conn, project: dict, did: str | None) -> dict | None:
    """The replacement that made the decision `did`, as its audit row has it: {"id", "answer", "note", "person",
    "file"}; None for a first answer. A row without the text (an older moshpit wrote it) is answered from the decisions
    file, and `file` says so."""
    row = conn.execute("SELECT id, actor_type, detail FROM audit_event WHERE project_id = ? AND action = 'overrode decision'"
                       " AND json_extract(detail, '$.new') = ?", (project["id"], did)).fetchone()
    if not row:
        return None
    detail = json.loads(row["detail"])
    out = {"id": did, "at": row["id"], "note": detail.get("note"), "person": row["actor_type"] == "human", "file": "answer" not in detail}
    if out["file"]:
        entry = next((d for d in _readable_decisions(project["repo_path"]) if d["id"] == did), None)
        return {**out, "answer": f"{entry['answer'] if entry else 'moshpit cannot read it'} (as {FILE} has it)"}
    return {**out, "answer": detail["answer"]}


def chain(conn, project: dict, did: str | None) -> list[dict]:
    """What replaced the decision `did`, oldest first. Read from the audit rows: the decisions file is the project's,
    so it says neither which decision replaced which nor what a person said."""
    out = []
    while row := conn.execute("SELECT json_extract(detail, '$.new') new FROM audit_event WHERE project_id = ? AND"
                              " action = 'overrode decision' AND object_id = ? ORDER BY id DESC LIMIT 1",
                              (project["id"], did)).fetchone():
        did = row["new"]  # a new number each time, so the chain ends
        if made := _made(conn, project, did):
            out.append(made)
    return out


def replacement(conn, project: dict, did: str | None) -> dict | None:
    """The newest replacement of `did`, or how `did` itself came to be when it is one; None for a first answer that
    stands."""
    return (later[-1] if (later := chain(conn, project, did)) else _made(conn, project, did))


def plain(text: str) -> str:
    """Two answers are the same when they differ only in spacing and case."""
    return " ".join(text.split()).casefold()


def answer_pairs(a: dict) -> list[tuple[str, str]]:
    """The (question, answer) pairs of an answered `stuck` or `question` gate, one decision each."""
    pl = a["payload"]
    if pl.get("questions"):
        qs = [q.get("question") or q.get("text") or "" for q in pl["questions"]]
        given = a["answer"] if isinstance(a["answer"], dict) else {}
        return [(q, str(given.get(q, ""))) for q in qs if given.get(q) not in (None, "")] or \
            [("; ".join(qs), answer_text(a["answer"]))]
    # a batch question keeps its number, so a run that starts later can tell which question it is
    number = f"Q-{pl['number']}: " if pl.get("number") else ""
    return [(number + (pl.get("question") or a["title"]), answer_text(a["answer"]))]


def live_decision(repo: Path | str, did: str, pattern: str, also: tuple[str, ...] = ()) -> bool:
    """True when `did` is a decision that is not replaced, whose question or answer matches the regex `pattern`
    (case-insensitive) and, when `also` is given, contains one of those phrases."""
    try:
        d = get(repo, did) if did else None
    except GateError:
        return False
    if not d or d["replaced_by"]:
        return False
    text = f"{d['question']} {d['answer']}".lower()
    return bool(re.search(pattern, text)) and (not also or any(x in text for x in also))


def prompt_line(d: dict) -> str:
    """A decision as the lists for agents show it: who made it is the "Answered by" line without its time, before the
    text, so that an answer cannot pass for it."""
    who = d["by"].rsplit(", ", 1)[0]
    by = f", by {who}" if who else ""
    return f"- {d['id']} ({d['kind']}{by}): {d['question']} -> {d['answer']}"


def prompt_block(repo: Path | str, limit: int = MAX_PROMPT) -> str:
    """Live answers to questions, newest first, for task prompts and the lead digest. PO reorders of the roadmap
    are not for agents: they stay in the file and the decision log, not in a prompt."""
    items = [d for d in list_decisions(repo) if not d["replaced_by"] and d["kind"] != "reorder"][:limit]
    if not items:
        return ""
    lines = [prompt_line(d)
             + (f" [covers: {d['covers']}]" if d.get("covers") else "") for d in items]
    return ("Decisions already made; do not ask these again. Follow them; if one blocks you, ask the PO "
            "with moshpit_ask_po and say which decision it conflicts with.\n" + "\n".join(lines))


def check_question(question: str, context: str, options: list[str],
                   option_effects: list[str] | None = None) -> tuple[str, str, list[str], list[str] | None]:
    """The question, its context, its options and the effects of those options, cleaned.

    A blank option is dropped together with the effect that described it, so an effect never moves to the option
    that follows it. Effects are kept in the order of the options they describe; a shorter list leaves the later
    options without one."""
    q = (question or "").strip()
    if not q:
        raise ValueError("the question is empty")
    if len(q) > MAX_QUESTION:
        raise ValueError(f"the question is limited to {MAX_QUESTION} characters; put details in context")
    effects = option_effects if isinstance(option_effects, list) else []
    opts: list[str] = []
    eff: list[str] = []
    for i, o in enumerate(options or []):
        if not str(o).strip():
            continue  # nothing to read on this option, and its effect goes with it
        opts.append(_one_line(o, 300))
        if i < len(effects):
            eff.append(effects[i])
    if len(opts) > MAX_OPTIONS:
        raise ValueError(f"at most {MAX_OPTIONS} options")
    return q, (context or "").strip()[:MAX_CONTEXT], opts, eff or None


def answer_text(answer) -> str:
    """An approval answer is a string, a list (several picks) or a dict (question text to answer)."""
    if isinstance(answer, list):
        return ", ".join(str(a) for a in answer)
    if isinstance(answer, dict):
        return "; ".join(f"{v}" for v in answer.values())
    return str(answer if answer is not None else "")
