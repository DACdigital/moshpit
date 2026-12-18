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

import re
from pathlib import Path
from typing import Any

from moshpit import db
from moshpit.flow.gitio import commit_paths
from moshpit.privacy import scrub_paths
from moshpit.gates.errors import GateError

FILE = ".moshpit/decisions.md"
HEAD = "# Decisions\n\nAnswers of the product owner. Newest first. Agents: do not ask these again.\n"
KINDS = ("question", "proposal accepted", "proposal rejected", "gate", "exception")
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
    return parse(f.read_text()) if f.is_file() else []


def find_answer(repo: Path | str, question: str) -> dict | None:
    """The live (not replaced) answer to the same question, if any."""
    q = norm(question)
    for d in list_decisions(repo):
        if d["kind"] == "question" and not d["replaced_by"] and norm(d["question"]) == q:
            return d
    return None


_KIND_PREFIX = re.compile(r"^(change|add|cut|pivot):\s*", re.I)


def covering_decision(repo: Path | str, title: str) -> dict | None:
    """The live decision that already covers an advisor proposal: the same topic once case, spacing, a trailing
    question mark and the proposal kind prefix are ignored. Exact match on the stored text, no fuzzy matching.
    Read from the file now, so a decision recorded a moment ago counts."""
    want = norm(_KIND_PREFIX.sub("", _one_line(title)))
    for d in list_decisions(repo):
        if d["replaced_by"] or d["kind"] not in ("question", "proposal accepted", "proposal rejected"):
            continue
        q = d["question"] if d["kind"] == "question" else _KIND_PREFIX.sub("", d["question"])
        if norm(q) == want:
            return d
    return None


def _render(d: dict) -> str:
    lines = [f"### {d['id']}: {_one_line(d['question'], 500)}"]
    for label, key in FIELDS.items():
        if d.get(key):
            lines.append(f"- {label}: {_one_line(d[key])}")
    return "\n".join(lines) + "\n"


def _write(repo: Path | str, items: list[dict], message: str) -> None:
    f = path(repo)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(HEAD + "".join("\n" + _render(d) for d in items))
    commit_paths(repo, [FILE], message)


def add(conn, project: dict, question: str, answer: str, *, kind: str = "question", by: str,
        asked_by: str = "", approval_id: str | None = None, context: str = "", note: str = "",
        replaces: str | None = None, covers: str = "", authority: str = "", exception: str = "") -> dict:
    """Write a new decision at the top. `by` says who answered: "human", "lead (autonomous)"."""
    if kind not in KINDS:
        raise ValueError(f"unknown decision kind {kind}")
    if covers:  # narrow covers only; raises CoverError (a ValueError) otherwise
        from moshpit.gates import cover
        covers = "; ".join(f"{g} {sel}" for g, sel in cover.parse(covers))
    repo = project["repo_path"]
    items = list_decisions(repo)
    n = db.next_id(conn, project["id"], "decision")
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
            if old["id"] == replaces:
                old["replaced_by"] = did
    _write(repo, [d, *items], f"Record decision {did}" + (f" (replaces {replaces})" if replaces else ""))
    return {**d, "lead": by.startswith("lead"), "replaced_by": None}


def get(repo: Path | str, did: str) -> dict:
    for d in list_decisions(repo):
        if d["id"] == did:
            return d
    raise GateError(404, "DECISION_NOT_FOUND", f"no decision {did}")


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


def prompt_block(repo: Path | str, limit: int = MAX_PROMPT) -> str:
    """Live answers to questions, newest first, for task prompts and the lead digest."""
    items = [d for d in list_decisions(repo) if not d["replaced_by"]][:limit]
    if not items:
        return ""
    lines = [f"- {d['id']} ({d['kind']}): {d['question']} -> {d['answer']}"
             + (f" [covers: {d['covers']}]" if d.get("covers") else "") for d in items]
    return ("Decisions already made by the PO; do not ask these again. Follow them; if one blocks you, ask the PO "
            "with moshpit_ask_po and say which decision it conflicts with.\n" + "\n".join(lines))


def check_question(question: str, context: str, options: list[str]) -> tuple[str, str, list[str]]:
    q = (question or "").strip()
    if not q:
        raise ValueError("the question is empty")
    if len(q) > MAX_QUESTION:
        raise ValueError(f"the question is limited to {MAX_QUESTION} characters; put details in context")
    opts = [_one_line(o, 300) for o in options or [] if str(o).strip()]
    if len(opts) > MAX_OPTIONS:
        raise ValueError(f"at most {MAX_OPTIONS} options")
    return q, (context or "").strip()[:MAX_CONTEXT], opts


def answer_text(answer) -> str:
    """An approval answer is a string, a list (several picks) or a dict (question text to answer)."""
    if isinstance(answer, list):
        return ", ".join(str(a) for a in answer)
    if isinstance(answer, dict):
        return "; ".join(f"{v}" for v in answer.values())
    return str(answer if answer is not None else "")
