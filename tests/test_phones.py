"""Phone sign-in in the database: the code from the computer, the signed-in phones and how they end."""

import json
import sqlite3
import threading

import pytest

from moshpit import db, phones

AT = 1_800_000_000  # a fixed time, in seconds since 1970
MINUTE, DAY = 60, 24 * 3600


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "db" / "m.db"
    db.init_db(p)
    return p


@pytest.fixture
def conn(path):
    c = db.connect(path)
    yield c
    c.close()


def _signed_in(conn, name="Pixel", at=AT):
    return phones.sign_in(conn, phones.new_code(conn, at), name, at)


def _refused(conn, code, name="Pixel", at=AT):
    with pytest.raises(phones.PhoneError) as e:
        phones.sign_in(conn, code, name, at)
    assert not conn.in_transaction  # the refusal holds no lock
    return e.value.code


def _audit(conn):
    return [(r["action"], r["actor_type"], json.loads(r["detail"])) for r in
            conn.execute("SELECT * FROM audit_event WHERE object_type = 'phone' ORDER BY id")]


def test_a_code_signs_in_one_phone(conn):
    got = _signed_in(conn)
    phone = phones.check(conn, got.cookie, AT)
    assert phone and phone.name == "Pixel"
    assert [p.name for p in phones.listed(conn, AT)] == ["Pixel"]


def test_a_code_works_once(conn):
    code = phones.new_code(conn, AT)
    phones.sign_in(conn, code, "Pixel", AT)
    assert _refused(conn, code) == "PHONE_CODE_REFUSED"
    assert len(phones.listed(conn, AT)) == 1


@pytest.mark.parametrize("later, works", [(5 * MINUTE - 1, True), (5 * MINUTE, False)])
def test_a_code_works_for_five_minutes(conn, later, works):
    code = phones.new_code(conn, AT)
    if works:
        phones.sign_in(conn, code, "Pixel", AT + later)
    else:
        assert _refused(conn, code, at=AT + later) == "PHONE_CODE_REFUSED"


def test_a_new_code_ends_the_old_one(conn):
    old, new = phones.new_code(conn, AT), phones.new_code(conn, AT)
    assert _refused(conn, old) == "PHONE_CODE_REFUSED"
    phones.sign_in(conn, new, "Pixel", AT)


def test_a_wrong_code_does_not_use_up_the_real_one(conn):
    code = phones.new_code(conn, AT)
    for wrong in ("", code[:-1], code + "A", code.swapcase(), "\ud800", "é"):
        assert _refused(conn, wrong) == "PHONE_CODE_REFUSED", wrong
    phones.sign_in(conn, code, "Pixel", AT)


def test_no_code_was_made(conn):
    assert _refused(conn, "anything") == "PHONE_CODE_REFUSED"


def test_two_phones_with_one_code_at_once(path, conn):
    code, start, out = phones.new_code(conn, AT), threading.Barrier(8), []

    def tap(n):
        own = db.connect(path)
        start.wait(10)
        try:
            phones.sign_in(own, code, f"phone {n}", AT)
            out.append("in")
        except phones.PhoneError as e:
            out.append(e.code)
        finally:
            own.close()

    taps = [threading.Thread(target=tap, args=(n,)) for n in range(8)]
    for t in taps:
        t.start()
    for t in taps:
        t.join(60)
    assert sorted(out) == ["PHONE_CODE_REFUSED"] * 7 + ["in"]
    assert len(phones.listed(conn, AT)) == 1


@pytest.mark.parametrize("name", ["", "   ", "x" * 41, "a\nb", "a\x00b", "a\x1b[2Jb", "a\u202eb", "\ud800",
                                  "\u3164", "\u115f \u1160", "\uffa0", "\u2800", "\u034f", "\ufe0f"])
def test_a_bad_name_is_refused_and_leaves_the_code(conn, name):
    code = phones.new_code(conn, AT)
    assert _refused(conn, code, name) == "PHONE_NAME_REFUSED"
    phones.sign_in(conn, code, "Pixel", AT)


@pytest.mark.parametrize("name, kept", [("x" * 40, "x" * 40), ("  Zoë’s phone ", "Zoë’s phone"), ("<b>", "<b>"),
                                        ("\U0001f4f1", "\U0001f4f1"), ("7", "7"), ("+", "+"), ("手机", "手机")])
def test_a_good_name_is_kept(conn, name, kept):
    _signed_in(conn, name)
    assert [p.name for p in phones.listed(conn, AT)] == [kept]


def test_every_secret_is_new_and_long(conn):
    codes = {phones.new_code(conn, AT) for _ in range(20)}
    made = [_signed_in(conn) for _ in range(20)]
    assert len(codes) == 20 and len({s for m in made for s in (m.cookie, m.key)}) == 40
    assert all(len(c) >= 22 for c in codes)  # 128 bits in base64
    assert all(len(s) >= 43 for m in made for s in (m.cookie, m.key))  # 256 bits


def test_no_secret_is_in_the_database_files_or_an_error(path, conn):
    code = phones.new_code(conn, AT)
    got = phones.sign_in(conn, code, "Pixel", AT)
    with pytest.raises(phones.PhoneError) as e:
        phones.sign_in(conn, code, "Pixel", AT)
    waiting = phones.new_code(conn, AT)
    files = b"".join(f.read_bytes() for f in path.parent.iterdir())
    assert b"Pixel" in files  # the bytes are the ones written above
    for secret in (code, waiting, got.cookie, got.key):
        assert secret.encode() not in files
        assert secret not in str(e.value) and secret not in repr(got)


def test_only_the_phones_own_key_fits(conn):
    one, two = _signed_in(conn), _signed_in(conn, "Tablet")
    phone = phones.check(conn, one.cookie, AT)
    assert phone.has_key(one.key)
    for wrong in ("", two.key, one.cookie, "é", "\ud800"):
        assert not phone.has_key(wrong)


def test_only_a_cookie_that_was_given_out_is_a_phone(conn):
    got = _signed_in(conn)
    for wrong in ("", got.key, got.cookie[:-1], "é", "\ud800"):
        assert phones.check(conn, wrong, AT) is None


def test_a_phone_ends_after_30_days_without_use(conn):
    got = _signed_in(conn)
    assert phones.listed(conn, AT)[0].ends_at == AT + 30 * DAY
    assert phones.check(conn, got.cookie, AT + 30 * DAY - 1)
    assert phones.check(conn, got.cookie, AT + 30 * DAY) is None
    assert phones.check(conn, got.cookie, AT) is None  # it is gone, also when the clock goes back


def test_use_moves_the_end_but_not_past_90_days(conn):
    got, day = _signed_in(conn), 0
    for day in range(20, 90, 20):
        phone = phones.check(conn, got.cookie, AT + day * DAY)
        phones.used(conn, phone, AT + day * DAY)
    assert day == 80
    assert phones.listed(conn, AT + 80 * DAY)[0].ends_at == AT + 90 * DAY
    assert phones.check(conn, got.cookie, AT + 90 * DAY - 1)
    assert phones.check(conn, got.cookie, AT + 90 * DAY) is None
    assert phones.listed(conn, AT + 80 * DAY) == []  # the row is gone, not only refused


def test_use_is_written_once_a_minute(conn):
    got = _signed_in(conn)
    before = conn.total_changes
    for later in (1, 30, 59):
        phones.used(conn, phones.check(conn, got.cookie, AT + later), AT + later)
    assert conn.total_changes == before
    phones.used(conn, phones.check(conn, got.cookie, AT + 60), AT + 60)
    assert phones.listed(conn, AT + 60)[0].last_used_at == AT + 60


def test_ending_one_phone_leaves_the_others(conn):
    one, two = _signed_in(conn), _signed_in(conn, "Tablet")
    phone = phones.check(conn, one.cookie, AT)
    assert phones.end(conn, phone.id, "computer")
    assert phones.check(conn, one.cookie, AT) is None
    assert phones.check(conn, two.cookie, AT)
    assert not phones.end(conn, phone.id, "computer")  # it was ended already
    phones.used(conn, phone, AT + DAY)  # a request that was under way does not bring it back
    assert [p.name for p in phones.listed(conn, AT)] == ["Tablet"]


def test_ending_all_phones(conn):
    made = [_signed_in(conn, n) for n in ("Pixel", "Tablet")]
    assert phones.end_all(conn) == 2
    assert not any(phones.check(conn, m.cookie, AT) for m in made)
    assert phones.end_all(conn) == 0


def test_the_audit_names_each_step_and_no_secret(conn):
    first = _signed_in(conn)
    phones.end(conn, phones.check(conn, first.cookie, AT).id, "phone")
    second = _signed_in(conn, "Tablet")
    phones.end_all(conn)
    third = _signed_in(conn, "Old")
    assert phones.listed(conn, AT + 30 * DAY) == []
    assert _audit(conn) == [
        ("signed in phone", "human", {"name": "Pixel"}),
        ("ended phone", "human", {"name": "Pixel", "from": "phone"}),
        ("signed in phone", "human", {"name": "Tablet"}),
        ("ended phone", "human", {"name": "Tablet", "from": "computer"}),
        ("signed in phone", "human", {"name": "Old"}),
        ("phone sign-in expired", "moshpit", {"name": "Old"}),
    ]
    rows = str([tuple(r) for r in conn.execute("SELECT * FROM audit_event")])
    for m in (first, second, third):
        assert m.cookie not in rows and m.key not in rows


def test_the_address_for_phones_is_kept_and_taken_away(path, conn):
    assert phones.address(conn) is None
    for origin in ("http://192.168.1.20:8765", "http://192.168.1.21:8765"):
        phones.save_address(conn, origin)
        with_other = db.connect(path)  # what `moshpit phone` in a terminal reads
        assert phones.address(with_other) == origin
        with_other.close()
    phones.save_address(conn, None)
    assert phones.address(conn) is None


def test_a_request_does_not_wait_for_another_writer(path, conn):
    """The time of the last use and the clean-up can wait for a later request; who is signed in is still answered."""
    old, new = _signed_in(conn, "Old"), _signed_in(conn, "New", at=AT + 20 * DAY)
    later = AT + 40 * DAY
    conn.execute("PRAGMA busy_timeout = 50")
    writer = db.connect(path)
    db.begin_write(writer)
    said: list[str] = []
    conn.set_trace_callback(said.append)
    try:
        phones.used(conn, phones.check(conn, new.cookie, later), later)
        assert phones.check(conn, old.cookie, later) is None
        assert not conn.in_transaction
    finally:
        conn.set_trace_callback(None)
        writer.rollback()
        writer.close()
    said = [x for x in said if x.startswith(("PRAGMA busy_timeout =", "UPDATE", "DELETE"))]
    assert [x.split(" phone")[0] for x in said] == ["PRAGMA busy_timeout = 0", "UPDATE", "PRAGMA busy_timeout = 50",
                                                    "PRAGMA busy_timeout = 0", "DELETE FROM", "PRAGMA busy_timeout = 50"]
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 50  # other writes of the connection wait as before
    phones.used(conn, phones.check(conn, new.cookie, later), later)
    assert [(p.name, p.last_used_at) for p in phones.listed(conn, later)] == [("New", later)]


def test_another_error_of_the_database_is_told(conn):
    phone = phones.check(conn, _signed_in(conn).cookie, AT)
    conn.execute("PRAGMA query_only = ON")
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        phones.used(conn, phone, AT + DAY)


def test_the_code_is_behind_the_hash_of_the_link():
    assert phones.link("http://192.168.1.20:8765", "abc_-1") == "http://192.168.1.20:8765/#/phone/abc_-1"


def test_an_older_database_can_sign_in_a_phone(path, conn):
    for table in ("phone", "phone_code", "phone_address"):
        conn.execute(f"DROP TABLE {table}")
    conn.execute("UPDATE schema_version SET version = 45")
    conn.commit()
    db.init_db(path)
    assert phones.check(conn, _signed_in(conn).cookie, AT)
