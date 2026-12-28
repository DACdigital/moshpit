"""The phone sign-in over HTTP. /v1/phone is what a phone asks about itself, /v1/phones what only the computer may do:
a stolen sign-in must not make a second one or lock the person out. Who is signed in: phone_gate.py."""

import sqlite3
import time
from collections.abc import Iterator
from typing import Any

import segno
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from moshpit import db, phones
from moshpit.fs_routes import refuse_unless_computer
from moshpit.phone_gate import SIGN_IN, cookie_name, on_computer, signed_in

router = APIRouter(prefix="/v1")


def _conn(request: Request) -> Iterator[sqlite3.Connection]:
    conn = db.connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


Conn = Depends(_conn)


class SignIn(BaseModel):
    code: str
    name: str


def _refused(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "details": []}}, status_code=status)


def _not_needed() -> JSONResponse:
    return _refused(409, "PHONE_NOT_NEEDED", "moshpit needs no sign-in on this computer")


def _view(phone: phones.Phone) -> dict[str, Any]:
    return {"id": phone.id, "name": phone.name, "signed_in_at": phone.signed_in_at,
            "last_used_at": phone.last_used_at, "ends_at": phone.ends_at}


def _list(request: Request, conn: sqlite3.Connection) -> dict[str, Any]:
    return {"address": request.app.state.phone_origin, "items": [_view(p) for p in phones.listed(conn, int(time.time()))]}


@router.post(SIGN_IN.removeprefix("/v1"), status_code=201)
def sign_in(body: SignIn, request: Request, conn: sqlite3.Connection = Conn) -> Response:
    """Use up the code of the computer. Sets the cookie and returns the write key, which the page keeps.
    Errors: PHONE_NOT_NEEDED, PHONE_NAME_REFUSED, PHONE_CODE_REFUSED."""
    if on_computer(request.scope):
        return _not_needed()
    try:
        made = phones.sign_in(conn, body.code, body.name, int(time.time()))
    except phones.PhoneError as e:
        return _refused(422 if e.code == "PHONE_NAME_REFUSED" else 403, e.code, e.message)
    answer = JSONResponse({"key": made.key, "name": body.name.strip()}, status_code=201)
    answer.set_cookie(cookie_name(request.scope), made.cookie, max_age=phones.WHOLE_LIFE, httponly=True, samesite="strict")
    return answer


@router.get("/phone")
def this_phone(request: Request) -> dict[str, Any]:
    """The phone that asks, or null on the computer."""
    phone = signed_in(request)
    return {"phone": _view(phone) if phone else None}


@router.post("/phone/sign-out")
def sign_out(request: Request, conn: sqlite3.Connection = Conn) -> Response:
    phone = signed_in(request)
    if phone is None:
        return _not_needed()
    phones.end(conn, phone.id, "phone")
    answer = JSONResponse({"phone": None})
    answer.delete_cookie(cookie_name(request.scope), httponly=True, samesite="strict")
    return answer


@router.get("/phones")
def list_phones(request: Request, conn: sqlite3.Connection = Conn) -> Any:
    """Where phones connect (null: the server was not started for phones) and the signed-in phones.
    Errors of this and the next three: COMPUTER_ONLY, FOREIGN_HOST, FOREIGN_ORIGIN."""
    return refuse_unless_computer(request) or _list(request, conn)


@router.post("/phones/code", status_code=201)
def new_code(request: Request, conn: sqlite3.Connection = Conn) -> Any:
    """A new code: its link, the QR code of the link as an image address, and when it ends. Errors: PHONES_OFF."""
    if refused := refuse_unless_computer(request):
        return refused
    origin = request.app.state.phone_origin
    if origin is None:
        return _refused(409, "PHONES_OFF", "phones cannot connect: start moshpit with `moshpit serve --phone`")
    at = int(time.time())
    link = phones.link(origin, phones.new_code(conn, at))
    qr = segno.make(link, error="m", micro=False).svg_data_uri(omitsize=True)
    return {"link": link, "qr": qr, "ends_at": at + phones.CODE_LIFE}


@router.post("/phones/end-all")
def end_all(request: Request, conn: sqlite3.Connection = Conn) -> Any:
    if refused := refuse_unless_computer(request):
        return refused
    phones.end_all(conn)
    return _list(request, conn)


@router.post("/phones/{phone_id}/end")
def end(phone_id: str, request: Request, conn: sqlite3.Connection = Conn) -> Any:
    """End one phone. One that has ended already is no error."""
    if refused := refuse_unless_computer(request):
        return refused
    phones.end(conn, phone_id, "computer")
    return _list(request, conn)


def install(app: FastAPI) -> None:
    app.state.phone_origin = None  # where this server answers phones; `serve --phone` sets it (phone_serve.py)
    app.include_router(router)
