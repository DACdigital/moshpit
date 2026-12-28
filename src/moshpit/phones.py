"""Phone sign-in: the one-time code that the computer shows, and the phones that used one.

A signed-in phone holds two secrets: a cookie, and a write key that its page keeps, because cookies ignore the port
and another app on this computer could receive ours. The database has only the SHA-256 of each secret: they are long
and random, so the hash cannot be turned back. Times are seconds since 1970 and come from the caller.
Ending a phone deletes its row; the audit keeps what happened.
Each function that writes is its own transaction, which it commits or rolls back: call it with nothing open."""

import hashlib
import secrets
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from moshpit import audit, db

CODE_LIFE = 5 * 60
UNUSED_LIFE = 30 * 24 * 3600  # without a request
WHOLE_LIFE = 90 * 24 * 3600  # from the sign-in, however much it is used
USE_STEP = 60  # the last use is written at most this often
MAX_NAME = 40
_BLANK = "\u115f\u1160\u3164\uffa0\u2800"  # letters and a sign that show as nothing


class PhoneError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


@dataclass(frozen=True)
class SignedIn:
    """The secrets for the phone. They exist only here and on the phone."""
    cookie: str = field(repr=False)
    key: str = field(repr=False)


@dataclass(frozen=True)
class Phone:
    id: str
    name: str
    key_hash: str = field(repr=False)
    signed_in_at: int
    last_used_at: int

    @property
    def ends_at(self) -> int:
        """When it ends by itself, if it is not used again."""
        return min(self.last_used_at + UNUSED_LIFE, self.signed_in_at + WHOLE_LIFE)

    def has_key(self, key: str) -> bool:
        return secrets.compare_digest(_hash(key), self.key_hash)


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8", "surrogatepass")).hexdigest()


def _can_be_seen(name: str) -> bool:
    """True when one character at least is a letter, a digit or a sign that shows."""
    return any(unicodedata.category(c)[0] in "LNPS" and c not in _BLANK for c in name)


def new_code(conn: sqlite3.Connection, at: int) -> str:
    """The code for one sign-in. It ends the code before it: there is one row."""
    code = secrets.token_urlsafe(16)
    conn.execute("INSERT OR REPLACE INTO phone_code (id, code_hash, ends_at) VALUES (1, ?, ?)",
                 (_hash(code), at + CODE_LIFE))
    conn.commit()
    return code


def link(origin: str, code: str) -> str:
    """What the QR code holds. A browser does not send the part after `#`, so the code is in no request line."""
    return f"{origin}/#/phone/{code}"


def sign_in(conn: sqlite3.Connection, code: str, name: str, at: int) -> SignedIn:
    """Use up the code and store a new phone, or PhoneError. A refused name leaves the code."""
    name = name.strip()
    if not (len(name) <= MAX_NAME and name.isprintable() and _can_be_seen(name)):
        raise PhoneError("PHONE_NAME_REFUSED", f"give the phone a name of 1 to {MAX_NAME} letters, digits or signs")
    # one statement finds the code and takes it away, so of two phones only one gets it
    if not conn.execute("DELETE FROM phone_code WHERE code_hash = ? AND ends_at > ?", (_hash(code), at)).rowcount:
        conn.rollback()
        raise PhoneError("PHONE_CODE_REFUSED", "This code was already used, or its 5 minutes are over.")
    made, phone_id = SignedIn(secrets.token_urlsafe(32), secrets.token_urlsafe(32)), db.new_uid()
    conn.execute("INSERT INTO phone (id, name, cookie_hash, key_hash, signed_in_at, last_used_at)"
                 " VALUES (?,?,?,?,?,?)", (phone_id, name, _hash(made.cookie), _hash(made.key), at, at))
    audit.record(conn, None, "signed in phone", "phone", phone_id, {"name": name})
    conn.commit()
    return made


def _phones(rows: list[sqlite3.Row]) -> list[Phone]:
    return [Phone(r["id"], r["name"], r["key_hash"], r["signed_in_at"], r["last_used_at"]) for r in rows]


@contextmanager
def _if_free(conn: sqlite3.Connection) -> Iterator[None]:
    """For a write that a later request can do as well: while another writer is busy, leave it out, do not wait."""
    wait = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.execute("PRAGMA busy_timeout = 0")
    try:
        yield
    except sqlite3.OperationalError as e:
        conn.rollback()
        if e.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY:  # the low byte: the rest tells the kind of busy
            raise
    finally:
        conn.execute(f"PRAGMA busy_timeout = {wait}")


def _expire(conn: sqlite3.Connection, at: int) -> None:
    for r in conn.execute("DELETE FROM phone WHERE last_used_at <= ? OR signed_in_at <= ? RETURNING id, name",
                          (at - UNUSED_LIFE, at - WHOLE_LIFE)).fetchall():
        audit.record(conn, None, "phone sign-in expired", "phone", r["id"], {"name": r["name"]},
                     actor_type="moshpit", actor_id="moshpit")
    conn.commit()


def check(conn: sqlite3.Connection, cookie: str, at: int) -> Phone | None:
    """The phone that holds this cookie, or None when there is none or it has ended."""
    found = _phones(conn.execute("SELECT * FROM phone WHERE cookie_hash = ?", (_hash(cookie),)).fetchall())
    if not found:
        return None
    if found[0].ends_at <= at:
        with _if_free(conn):
            _expire(conn, at)
        return None
    return found[0]


def used(conn: sqlite3.Connection, phone: Phone, at: int) -> None:
    """Remember that the phone sent a request."""
    if at - phone.last_used_at >= USE_STEP:
        with _if_free(conn):
            conn.execute("UPDATE phone SET last_used_at = ? WHERE id = ?", (at, phone.id))
            conn.commit()


def listed(conn: sqlite3.Connection, at: int) -> list[Phone]:
    """The signed-in phones, the newest first."""
    _expire(conn, at)
    return _phones(conn.execute("SELECT * FROM phone ORDER BY signed_in_at DESC, id DESC").fetchall())


def _end(conn: sqlite3.Connection, where: str, args: tuple[str, ...], ended_from: str) -> int:
    gone = conn.execute(f"DELETE FROM phone {where} RETURNING id, name", args).fetchall()
    for r in gone:
        audit.record(conn, None, "ended phone", "phone", r["id"], {"name": r["name"], "from": ended_from})
    conn.commit()
    return len(gone)


def end(conn: sqlite3.Connection, phone_id: str, ended_from: str) -> bool:
    """End one phone, from the "computer" or from the "phone" itself. False when it is not signed in."""
    return _end(conn, "WHERE id = ?", (phone_id,), ended_from) == 1


def end_all(conn: sqlite3.Connection) -> int:
    return _end(conn, "", (), "computer")


def save_address(conn: sqlite3.Connection, origin: str | None) -> None:
    """Where the running server answers phones (`http://<address>:<port>`), or None when it does not. In the
    database, so that a command in a terminal can make a link too."""
    conn.execute("DELETE FROM phone_address")
    if origin is not None:
        conn.execute("INSERT INTO phone_address (id, origin) VALUES (1, ?)", (origin,))
    conn.commit()


def address(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT origin FROM phone_address").fetchone()
    return row["origin"] if row else None
