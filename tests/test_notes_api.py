"""The person's feedback notes: written from moshpit's own page, kept by project, read back as one list."""

import pytest

from tests.phone_helpers import LAN, sign_in

UI = {"host": "127.0.0.1", "origin": "http://127.0.0.1", "sec-fetch-site": "same-origin"}


@pytest.fixture
def flow(build_api):
    client, f = build_api()
    with client:
        yield f


def write(f, text="The form forgets my number", page="/p/demo/roadmap", headers=UI, pid="demo", base="", **more):
    return f.c.post(f"{base}/v1/projects/{pid}/notes", json={"text": text, "page": page, **more}, headers=headers)


def phone(f):
    """What a signed-in phone sends. Over plain http its browser sends an Origin and no Sec-Fetch-Site."""
    return {"base": LAN, "headers": sign_in(f.c.app)["write"]}


def listed(f):
    return f.ok(f.c.get("/v1/notes"))["items"]


@pytest.mark.parametrize("on_a_phone", [False, True], ids=["this-computer", "phone"])
def test_a_note_is_saved_and_listed_newest_first(flow, on_a_phone):
    sent = phone(flow) if on_a_phone else {}
    first = flow.ok(write(flow, "first", **sent), 201)
    flow.ok(write(flow, "  second\nline  ", page="/", **sent), 201)
    items = listed(flow)
    assert [(n["text"], n["page"], n["project_id"], n["project"]) for n in items] == [
        ("second\nline", "/", "demo", "Demo"), ("first", "/p/demo/roadmap", "demo", "Demo")]
    assert items[1] == first and first["created_at"]


def test_the_server_names_the_author_and_the_audit_keeps_no_words(flow):
    note = flow.ok(write(flow, "secret words", author="lead"), 201)
    assert note["author"] == flow.c.app.state.actor
    rows = flow.sql("SELECT * FROM audit_event WHERE action = 'wrote note'")
    assert [(a["actor_type"], a["actor_id"], a["object_id"]) for a in rows] == [
        ("human", note["author"], note["id"])]
    assert "secret" not in str(rows[0])


@pytest.mark.parametrize("headers", [
    {}, {"host": "127.0.0.1"}, {**UI, "origin": "http://evil.example"}, {**UI, "sec-fetch-site": "cross-site"},
], ids=["no-headers", "not-a-browser", "foreign-origin", "cross-site"])
def test_only_moshpits_own_page_may_write(flow, headers):
    r = write(flow, headers=headers)
    assert r.status_code == 403 and listed(flow) == []


@pytest.mark.parametrize("body", [
    {"text": "   "}, {"text": "x" * 2001}, {"page": "roadmap"}, {"page": "/p/demo?token=1"}, {"page": "/" + "a" * 200},
], ids=["blank", "too-long", "not-a-path", "query", "long-path"])
def test_a_bad_note_is_refused(flow, body):
    assert write(flow, **body).status_code == 422
    assert listed(flow) == []


def test_the_longest_note_is_kept_whole(flow):
    assert len(flow.ok(write(flow, "x" * 2000), 201)["text"]) == 2000


def test_a_note_needs_a_project(flow):
    assert write(flow, pid="nothing").status_code == 404
    assert listed(flow) == []


def test_a_deleted_note_is_not_listed(flow):
    flow.ok(write(flow), 201)
    with flow.c.app.state.flow.conn() as c:
        c.execute("UPDATE feedback_note SET deleted_at = created_at")
        c.commit()
    assert listed(flow) == []
