""""What's built" of an attached project, before and after its signature: the page, a person's corrections and
answers, "Read this too", "Sign it" and, for a text that an update offers, "Take the new text" or "Keep mine".

The project rows must be there already: a reading makes them, and nothing here does. Every write takes moshpit's own
page or a signed-in phone, and no agent tool or MCP tool offers one. "Read this too" starts runs only while
`app.state.reading_on` is true; nothing in the product sets it yet."""

import sqlite3

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from moshpit import audit, built_store, db, reader, stops
from moshpit.attach_routes import Conn, close, ready_to_write, write_files
from moshpit.flow import built_text, discovery, reading
from moshpit.flow.readers import LIMIT_USD
from moshpit.fs_routes import refuse_unless_operator_ui
from moshpit.gates.errors import GateError
from moshpit.loader import LoadError
from moshpit.sync import sync_project

QUESTIONS = reader.SECTIONS[-1]
MAX_ANSWER = 200
_ANSWER, _ASKED = "Answer: ", " (question: "


def _person(request: Request) -> None:
    if refused := refuse_unless_operator_ui(request):
        raise _Refused(refused)


class _Refused(Exception):
    def __init__(self, response: JSONResponse):
        self.response = response


Person = Depends(_person)
router = APIRouter(prefix="/v1/attach/{aid}/built")


def install(app: FastAPI) -> None:
    app.include_router(router)

    @app.exception_handler(_Refused)
    async def _refused(_: Request, e: _Refused) -> JSONResponse:
        return e.response


def _rows(conn: sqlite3.Connection, aid: str) -> tuple[sqlite3.Row, sqlite3.Row]:
    """The attach row and the reading of its project. NOT_READ when no reading made the project."""
    row = conn.execute("SELECT * FROM attach WHERE id = ?", (aid,)).fetchone()
    if not row:
        raise GateError(404, "ATTACH_NOT_FOUND", f"no attached project '{aid}'")
    read = conn.execute("SELECT r.* FROM reading r JOIN project p ON p.id = r.project_id"
                        " WHERE p.id = ? AND p.repo_path = ?", (aid, row["repo_path"])).fetchone()
    if not read:
        raise GateError(409, "NOT_READ", "this folder has not been read")
    return row, read


def _version(conn: sqlite3.Connection, aid: str) -> int:
    """Grows with every stored line, and lines are never changed: what a signature must name."""
    return conn.execute("SELECT COUNT(*) FROM built_line WHERE project_id = ?", (aid,)).fetchone()[0]


def _answered(text: str, author: str) -> tuple[str, str] | None:
    """(question, answer) of a person's answer, else None."""
    if author != "person" or not (text.startswith(_ANSWER) and _ASKED in text and text.endswith(")")):
        return None
    answer, _, question = text[len(_ANSWER):-1].partition(_ASKED)
    return question, answer


def _line(line: dict, texts: dict[str, str]) -> dict:
    """A line for the page. `was`: the text it replaced, or None."""
    out = {"id": line["id"], "text": line["text"], "by": line["author"], "was": texts.get(line["corrects"])}
    if answered := _answered(line["text"], line["author"]):
        out["question"], out["answer"] = answered
    return out


def _texts(conn: sqlite3.Connection, aid: str) -> dict[str, str]:
    return dict(conn.execute("SELECT id, text FROM built_line WHERE project_id = ?", (aid,)).fetchall())


@router.get("")
def page(aid: str, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    """The page: its sections, the areas of the code with their lines and how far each was read, and the reading."""
    row, read = _rows(conn, aid)
    texts = _texts(conn, aid)
    offers = built_store.offers(conn, aid)  # what an update after a merge would say in place of a person's line
    lines = {g["area"]: [_line(x, texts) | ({"offer": offers[x["id"]]} if x["id"] in offers else {})
                         for x in g["lines"]] for g in built_store.lines(conn, aid)}
    areas = []
    for a in reading.areas(conn, aid):
        name = built_store.clean(a["name"])  # as the store keeps a reader's area
        areas.append({"name": name, "state": a["state"], "files": len(a["files"]), "opened": a["opened"],
                      "lines": lines.get(name, [])})
    return {"commit": read["commit_sha"], "signed": row["state"] == "signed", "version": _version(conn, aid),
            "page": [{"section": s, "lines": lines.get(s, [])} for s in reader.SECTIONS], "areas": areas,
            "reading": {"state": read["state"], "spent_usd": reading.spent_usd(conn, aid),
                        "limit_usd": read["limit_usd_micro"] / 1e6,
                        "on": request.app.state.reading_on}}


def _one_line(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if not text or len(text) > limit or not text.isprintable():
        raise GateError(422, "BAD_TEXT", f"write 1 to {limit} characters of plain text")
    return text


def _stored(conn: sqlite3.Connection, aid: str, line_id: str) -> sqlite3.Row:
    """The line to correct, read under the write lock."""
    _rows(conn, aid)
    db.begin_write(conn)
    line = conn.execute("SELECT area, text, author FROM built_line WHERE project_id = ? AND id = ?",
                        (aid, line_id)).fetchone()
    if not line:
        raise GateError(404, "LINE_NOT_FOUND", f"no line {line_id} on this page")
    return line


def _correct(request: Request, conn: sqlite3.Connection, aid: str, line_id: str, text: str) -> dict:
    try:
        made = built_store.correct(conn, aid, line_id, text)
    except ValueError:  # the line is there, so it was corrected meanwhile
        raise GateError(409, "PAGE_CHANGED", "this line was changed meanwhile; load the page again") from None
    audit.record(conn, aid, "corrected what is built", "project", aid, {"line": made["id"], "corrects": line_id},
                 actor_id=request.app.state.actor)
    out = _line(made, _texts(conn, aid))
    conn.commit()
    return out


class Correction(BaseModel):
    text: str


@router.post("/lines/{line_id}", dependencies=[Person])
def correct(aid: str, line_id: str, body: Correction, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    """A person's words in place of a line. No later reading replaces them."""
    text = _one_line(body.text, built_text.MAX_LINE)
    _stored(conn, aid, line_id)
    return _correct(request, conn, aid, line_id, text)


class Answer(BaseModel):
    answer: str


@router.post("/lines/{line_id}/answer", dependencies=[Person])
def answer(aid: str, line_id: str, body: Answer, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    """A person's answer to one of the "Questions for you", stored with its question. It can be answered again."""
    text = _one_line(body.answer, MAX_ANSWER)
    if _ASKED in text:
        raise GateError(422, "BAD_TEXT", f"an answer cannot hold '{_ASKED.strip()}'")
    line = _stored(conn, aid, line_id)
    if line["area"] != QUESTIONS:
        raise GateError(409, "NOT_A_QUESTION", "this line is not a question")
    answered = _answered(line["text"], line["author"])
    question = answered[0] if answered else line["text"]
    return _correct(request, conn, aid, line_id, f"{_ANSWER}{text}{_ASKED}{question})")


class Decision(BaseModel):
    take: bool  # "Take the new text", else "Keep mine"


@router.post("/offers/{offer_id}", dependencies=[Person])
def decide(aid: str, offer_id: int, body: Decision, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    """A person's choice between their line and what an update after a merge would say in its place."""
    _rows(conn, aid)
    db.begin_write(conn)
    line_id = built_store.decide(conn, aid, offer_id, body.take)
    if line_id is None:
        raise GateError(409, "PAGE_CHANGED", "this line or the offered text was changed meanwhile; load the page again")
    audit.record(conn, aid, "took the new text" if body.take else "kept their line", "project", aid,
                 {"line": line_id}, actor_id=request.app.state.actor)
    conn.commit()
    return {"line": line_id, "taken": body.take}


class ReadMore(BaseModel):
    areas: list[str]
    limit_usd: float | None = Field(default=None, gt=0, le=1000)  # of the whole reading; None: $10 more than spent


@router.post("/read", status_code=202, dependencies=[Person])
async def read_more(aid: str, body: ReadMore, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    """"Read this too": read areas that were not read, at the commit of the first reading. Only before the signature."""
    row, read = _rows(conn, aid)
    if not request.app.state.reading_on:
        raise GateError(409, "READING_OFF", "reading is not switched on")
    if row["state"] in ("signed", "skipped"):
        raise GateError(409, "ATTACH_STATE", f"this folder is '{row['state']}'")
    known = {shown: a["name"] for a in reading.areas(conn, aid) if a["state"] in ("not_read", "failed") and a["files"]
             for shown in (a["name"], built_store.clean(a["name"]))}
    if not body.areas or not set(body.areas) <= set(known):
        raise GateError(409, "NOTHING_TO_READ", "name areas that were not read")
    limit = body.limit_usd if body.limit_usd is not None else reading.spent_usd(conn, aid) + LIMIT_USD
    with stops.by_person():
        await request.app.state.readers.start(aid, read["commit_sha"], [known[n] for n in body.areas], limit,
                                              request.app.state.actor)
    return {"areas": body.areas, "limit_usd": limit}


class Sign(BaseModel):
    version: int  # of the page the person saw


@router.post("/sign", status_code=201, dependencies=[Person])
async def sign(aid: str, body: Sign, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    """The person's signature: as "Skip reading", it writes `.moshpit/` and puts the project in Build with no
    Discovery, with a copy of the page in it. `async` with no await: two requests cannot both write, and no reading
    starts between the checks and the write."""
    row, read = _rows(conn, aid)
    if row["state"] in ("signed", "skipped"):
        raise GateError(409, "ATTACH_STATE", f"this folder is '{row['state']}'; there is nothing to sign")
    if read["state"] == "running":
        raise GateError(409, "READING_RUNNING", "this project is still being read; wait or stop the reading")
    if body.version != _version(conn, aid):
        raise GateError(409, "PAGE_CHANGED", "the page changed since you loaded it; read it again, then sign")
    groups = built_store.lines(conn, aid)
    if not groups:
        raise GateError(409, "NOTHING_TO_SIGN", "nothing was read: read an area, or skip the reading")
    repo = ready_to_write(request, row, advice="remove .moshpit/, commit that if it was committed, and sign again")
    write_files(request, row, repo, built=built_text.page_file(groups, read["commit_sha"]),
                retry="remove .moshpit/ and sign again")
    actor = request.app.state.actor

    def signed(c: sqlite3.Connection, pid: str) -> None:
        close(c, pid, aid, actor, state="signed", action="signed what is built")
        c.execute("UPDATE attach SET commit_sha = ? WHERE id = ?", (read["commit_sha"], aid))  # what the lines are of

    try:
        sync_project(conn, repo, actor_id=actor, then=signed)
    except LoadError as e:
        raise GateError(422, "INVALID_DEFINITION", "the files are committed but cannot be loaded; fix what is named, "
                        "remove .moshpit/, commit that and sign again",
                        e.problems) from None
    discovery.note_decision_owner(conn, aid, repo)
    return {"project_id": aid, "state": "signed"}
