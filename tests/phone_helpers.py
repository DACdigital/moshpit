"""A phone for the tests: requests that arrive on the computer's network address, without listening on a network."""

import sqlite3
import time

from moshpit import db, phones

COMPUTER = "http://127.0.0.1:8765"
LAN = "http://192.168.1.20:8765"
COOKIE = "moshpit_phone_8765"


def sign_in(app, name="Pixel") -> dict:
    """Sign a phone in through the database. Gives the headers of its reads and writes, and its secrets."""
    conn = db.connect(app.state.db_path)
    at = int(time.time())  # noqa: TID251  the server reads the real clock: the sign-in has to be fresh for it
    try:
        made = phones.sign_in(conn, phones.new_code(conn, at), name, at)
    finally:
        conn.close()
    read = {"cookie": f"{COOKIE}={made.cookie}"}
    return {"read": read, "write": {**read, "origin": LAN, "x-moshpit-phone-key": made.key}, "made": made}


def database(app) -> sqlite3.Connection:
    return db.connect(app.state.db_path)
