"""The page "What's built" before the signature: a person reads it, corrects it, answers, asks for more and signs."""

import shutil

import pytest
from fastapi.testclient import TestClient

from moshpit import attach_routes, built_routes, built_store, db
from moshpit.api import create_app
from moshpit.flow import built_text, reading, snapshot
from moshpit.loader import LoadError
from moshpit.sync import sync_project
from moshpit.template import CommitFailed, write_template
from tests.conftest import init_repo, run_git
from tests.test_attach_routes import attach, checksum

LOCAL = "http://127.0.0.1:8787"
BUILT = "/v1/attach/invoice-desk/built"


@pytest.fixture
def database(tmp_path):
    return tmp_path / "db" / "api.db"


@pytest.fixture
def client(database):
    with TestClient(create_app(database), base_url=LOCAL, headers={"sec-fetch-site": "same-origin"}) as c:
        yield c


@pytest.fixture
def code(tmp_path):
    code = init_repo(tmp_path.parent / f"{tmp_path.name}-code")
    (code / "legacy").mkdir()
    (code / "legacy" / "old.py").write_text("print('old')\n")
    (code / "app.py").write_text("print('toy')\n")
    run_git(code, "add", "app.py", "legacy")
    run_git(code, "commit", "-q", "-m", "app")
    return code


def _rows(database, code):
    """The project rows a started reading leaves for an attached folder: made from moshpit's template, and no file
    of it stays in the folder."""
    ignored = (code / ".gitignore").exists()
    write_template(code, "Invoice desk", "invoice-desk", commit=False)
    conn = db.connect(database)
    try:
        sync_project(conn, code)
    finally:
        conn.close()
    shutil.rmtree(code / ".moshpit")
    if not ignored:
        (code / ".gitignore").unlink(missing_ok=True)


@pytest.fixture
def read(client, database, code):
    """An attached folder that was read: one area read, one not read, and a page with a question."""
    assert attach(client, code).status_code == 201
    _rows(database, code)
    commit = run_git(code, "rev-parse", "HEAD")
    conn = db.connect(database)
    try:
        db.begin_write(conn)
        reading.new_reading(conn, "invoice-desk", commit, 10, [("app", ["app.py"], "read"),
                                                               ("legacy", ["legacy/old.py"], "not_read")])
        conn.execute("UPDATE reading SET state = 'done'")
        for area, text in (("app", "It prints a line."), ("What it is", "A toy."),
                           ("Questions for you", "Is the report still used?")):
            built_store.add_line(conn, "invoice-desk", area, text, "reader", commit)
        conn.commit()
    finally:
        conn.close()
    return commit


def ok(r, status=200):
    assert r.status_code == status, r.text
    return r.json()


def refused(r, code, status=409):
    assert (r.status_code, r.json()["error"]["code"]) == (status, code), r.text


def page(client):
    return ok(client.get(BUILT))


def lines(body):
    return {x["text"]: x for group in body["page"] + body["areas"] for x in group["lines"]}


def test_the_page_gives_the_sections_the_areas_and_the_reading(client, read):
    body = page(client)
    assert (body["commit"], body["signed"], body["version"]) == (read, False, 3)
    assert [(g["section"], [x["text"] for x in g["lines"]]) for g in body["page"]] == [
        ("What it is", ["A toy."]), ("What works today", []), ("Parts", []), ("Run and test", []),
        ("Weak spots", []), ("Questions for you", ["Is the report still used?"])]
    assert [(a["name"], a["state"], a["files"], a["opened"], len(a["lines"])) for a in body["areas"]] == [
        ("app", "read", 1, 0, 1), ("legacy", "not_read", 1, 0, 0)]
    assert body["reading"] == {"state": "done", "spent_usd": 0.0, "limit_usd": 10.0, "on": True}
    assert lines(body)["A toy."] == {"id": "L-2", "text": "A toy.", "by": "reader", "was": None}


def test_a_folder_that_was_not_read_has_no_page_and_gets_no_project_rows(client, code):
    assert attach(client, code).status_code == 201
    refused(client.get(BUILT), "NOT_READ")
    refused(client.post(f"{BUILT}/sign", json={"version": 0}), "NOT_READ")
    assert client.get("/v1/projects").json() == {"items": []}


def test_a_correction_is_the_persons_line_and_a_later_reading_cannot_replace_it(client, database, read):
    made = ok(client.post(f"{BUILT}/lines/L-2", json={"text": "  An invoice\n app.  "}))
    assert made == {"id": "L-4", "text": "An invoice app.", "by": "person", "was": "A toy."}
    assert lines(page(client))["An invoice app."] == made
    conn = db.connect(database)
    try:
        with pytest.raises(ValueError, match="person"):
            built_store.add_line(conn, "invoice-desk", "What it is", "A toy.", "reader", read, "L-4")
    finally:
        conn.close()


def test_an_answer_keeps_the_question_and_can_be_changed(client, read):
    question = "Is the report still used?"
    first = ok(client.post(f"{BUILT}/lines/L-3/answer", json={"answer": "Yes"}))
    assert (first["question"], first["answer"], first["by"]) == (question, "Yes", "person")
    assert first["text"] == f"Answer: Yes (question: {question})"  # what agents read: the answer comes first
    second = ok(client.post(f"{BUILT}/lines/{first['id']}/answer", json={"answer": "No"}))
    assert (second["question"], second["answer"]) == (question, "No")
    assert page(client)["page"][-1]["lines"] == [second]
    refused(client.post(f"{BUILT}/lines/L-2/answer", json={"answer": "No"}), "NOT_A_QUESTION")


@pytest.mark.parametrize("path, body, error, status", [
    ("lines/L-9", {"text": "x"}, "LINE_NOT_FOUND", 404),
    ("lines/L-2", {"text": " \n "}, "BAD_TEXT", 422),
    ("lines/L-2", {"text": "x" * 501}, "BAD_TEXT", 422),
    ("lines/L-3/answer", {"answer": "x" * 201}, "BAD_TEXT", 422),
])
def test_a_refused_correction_stores_nothing(client, read, path, body, error, status):
    refused(client.post(f"{BUILT}/{path}", json=body), error, status)
    assert page(client)["version"] == 3


def test_a_line_that_was_corrected_meanwhile_is_refused(client, read):
    ok(client.post(f"{BUILT}/lines/L-2", json={"text": "An invoice app."}))
    refused(client.post(f"{BUILT}/lines/L-2", json={"text": "Another."}), "PAGE_CHANGED")


@pytest.mark.parametrize("path, body", [
    ("lines/L-2", {"text": "x"}), ("lines/L-3/answer", {"answer": "x"}), ("read", {"areas": ["legacy"]}),
    ("sign", {"version": 3}),
])
@pytest.mark.parametrize("headers", [{"sec-fetch-site": "cross-site"}, {"sec-fetch-site": "same-site"}])
def test_only_moshpits_own_page_may_write(client, code, read, path, body, headers):
    before = checksum(code)
    refused(client.post(f"{BUILT}/{path}", json=body, headers=headers), "FOREIGN_ORIGIN", 403)
    assert (page(client)["version"], checksum(code)) == (3, before)


def _fake_start(client, monkeypatch):
    calls = []

    async def start(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(client.app.state.readers, "start", start)
    return calls


def test_read_this_too_starts_nothing_while_reading_is_switched_off(client, read, monkeypatch):
    calls = _fake_start(client, monkeypatch)
    client.app.state.reading_on = False
    refused(client.post(f"{BUILT}/read", json={"areas": ["legacy"]}), "READING_OFF")
    assert calls == []


def test_read_this_too_reads_the_named_area_of_the_same_commit(client, read, monkeypatch):
    calls = _fake_start(client, monkeypatch)
    client.app.state.reading_on = True
    assert page(client)["reading"]["on"] is True
    ok(client.post(f"{BUILT}/read", json={"areas": ["legacy"]}), 202)
    ok(client.post(f"{BUILT}/read", json={"areas": ["legacy"], "limit_usd": 2}), 202)
    actor = client.app.state.actor
    assert calls == [(("invoice-desk", read, ["legacy"], 10.0, actor), {}),
                     (("invoice-desk", read, ["legacy"], 2.0, actor), {})]
    refused(client.post(f"{BUILT}/read", json={"areas": ["app"]}), "NOTHING_TO_READ")  # it was read
    refused(client.post(f"{BUILT}/read", json={"areas": []}), "NOTHING_TO_READ")
    assert len(calls) == 2


def sign(client, version=3):
    return client.post(f"{BUILT}/sign", json={"version": version})


def test_signing_writes_moshpit_and_gives_the_page_to_the_agents(client, database, code, read):
    ok(client.post(f"{BUILT}/lines/L-2", json={"text": "An invoice app."}))
    body = ok(sign(client, 4), 201)
    assert (body["project_id"], body["state"]) == ("invoice-desk", "signed")
    project = ok(client.get("/v1/projects/invoice-desk"))
    assert project["current_phase"] == "build"
    assert {x["id"]: x["status"] for x in project["phases"]} == {
        "discovery": "done", "design": "done", "build": "active"}
    copy = run_git(code, "show", "HEAD:.moshpit/whats-built.md")
    assert "- An invoice app. (a person)" in copy and "- It prints a line. (read from the code)" in copy
    assert "A toy." not in copy
    committed = run_git(code, "show", "--name-only", "--format=", "HEAD").split()
    assert all(x.startswith(".moshpit/") or x == ".gitignore" for x in committed)
    conn = db.connect(database)
    try:
        row = conn.execute("SELECT * FROM project WHERE id = 'invoice-desk'").fetchone()
        assert "An invoice app." in built_text.overview(conn, dict(row))
        assert conn.execute("SELECT COUNT(*) FROM audit_event WHERE action = 'signed what is built'").fetchone()[0] == 1
    finally:
        conn.close()
    refused(sign(client, 4), "ATTACH_STATE")
    assert page(client)["signed"] is True
    ok(client.post(f"{BUILT}/lines/L-4", json={"text": "An invoice web app."}))  # the page stays correctable
    client.app.state.reading_on = True
    refused(client.post(f"{BUILT}/read", json={"areas": ["legacy"]}), "ATTACH_STATE")


def test_a_signature_covers_only_the_page_the_person_saw(client, code, read):
    ok(client.post(f"{BUILT}/lines/L-2", json={"text": "An invoice app."}))
    before = checksum(code)
    refused(sign(client, 3), "PAGE_CHANGED")
    assert checksum(code) == before


@pytest.mark.parametrize("sql, code_", [
    ("UPDATE reading SET state = 'running'", "READING_RUNNING"),
    ("DELETE FROM built_line", "NOTHING_TO_SIGN"),
])
def test_a_page_that_is_not_ready_cannot_be_signed(client, database, code, read, sql, code_):
    conn = db.connect(database)
    conn.execute(sql)
    conn.commit()
    conn.close()
    before = checksum(code)
    refused(sign(client, 0 if code_ == "NOTHING_TO_SIGN" else 3), code_)
    assert checksum(code) == before


def test_a_switched_branch_stops_the_signature(client, code, read):
    run_git(code, "checkout", "-q", "-b", "other")
    before = checksum(code)
    refused(sign(client), "ATTACH_REFUSED")
    assert checksum(code) == before


def _sql(database, sql, *args):
    conn = db.connect(database)
    try:
        conn.execute(sql, args)
        conn.commit()
    finally:
        conn.close()


def test_an_unknown_folder_has_no_page(client):
    refused(client.get("/v1/attach/nothing/built"), "ATTACH_NOT_FOUND", 404)


def test_a_project_of_another_folder_with_the_same_id_is_not_the_page(client, database, read):
    _sql(database, "UPDATE project SET repo_path = '/elsewhere' WHERE id = 'invoice-desk'")
    refused(client.get(BUILT), "NOT_READ")


def test_text_with_a_control_character_or_the_answers_own_mark_is_refused(client, read):
    refused(client.post(f"{BUILT}/lines/L-2", json={"text": "a\x07b"}), "BAD_TEXT", 422)
    refused(client.post(f"{BUILT}/lines/L-3/answer", json={"answer": "no (question: x"}), "BAD_TEXT", 422)
    assert page(client)["version"] == 3


@pytest.mark.parametrize("author, text", [
    ("reader", "Answer: yes (question: is it?)"), ("person", "So (question: is it?)"),
    ("person", "Answer: yes, as before)"), ("person", "Answer: yes (question: is it?"),
])
def test_only_a_persons_whole_answer_is_shown_as_one(client, database, read, author, text):
    _sql(database, "UPDATE built_line SET author = ?, text = ? WHERE id = 'L-3'", author, text)
    shown = page(client)["page"][-1]["lines"][0]
    assert "answer" not in shown and "question" not in shown


def test_an_area_with_no_file_in_the_copy_is_not_offered_to_the_readers(client, database, read, monkeypatch):
    calls = _fake_start(client, monkeypatch)
    client.app.state.reading_on = True
    _sql(database, "UPDATE reading_area SET files = '[]' WHERE name = 'legacy'")
    refused(client.post(f"{BUILT}/read", json={"areas": ["legacy"]}), "NOTHING_TO_READ")
    assert calls == []


def test_a_skipped_folder_is_neither_read_nor_signed(client, database, code, read, monkeypatch):
    calls = _fake_start(client, monkeypatch)
    client.app.state.reading_on = True
    _sql(database, "UPDATE attach SET state = 'skipped'")
    before = checksum(code)
    refused(client.post(f"{BUILT}/read", json={"areas": ["legacy"]}), "ATTACH_STATE")
    refused(sign(client), "ATTACH_STATE")
    assert (calls, checksum(code)) == ([], before)


def advice(r, code, status=409):
    refused(r, code, status)
    return r.json()["error"]["message"]


def test_after_a_commit_that_git_refused_the_advice_given_works(client, code, read, monkeypatch):
    real = attach_routes.write_template

    def refuses(*args, **kwargs):
        real(*args, **{**kwargs, "commit": False})
        raise CommitFailed(False)

    monkeypatch.setattr(attach_routes, "write_template", refuses)
    said = advice(sign(client), "COMMIT_FAILED")
    assert "remove .moshpit/ and sign again" in said and "add the folder" not in said
    monkeypatch.setattr(attach_routes, "write_template", real)
    said = advice(sign(client), "ALREADY_HAS_MOSHPIT")
    assert "remove .moshpit/" in said and "sign again" in said and "add it as a project" not in said
    shutil.rmtree(code / ".moshpit")
    ok(sign(client), 201)


def test_after_files_that_cannot_be_loaded_the_advice_given_works(client, code, read, monkeypatch):
    real = built_routes.sync_project

    def broken(*args, **kwargs):
        raise LoadError(["project.yaml: broken"])

    monkeypatch.setattr(built_routes, "sync_project", broken)
    said = advice(sign(client), "INVALID_DEFINITION", 422)
    assert "remove .moshpit/, commit that and sign again" in said
    assert page(client)["signed"] is False
    monkeypatch.setattr(built_routes, "sync_project", real)
    run_git(code, "rm", "-r", "-q", ".moshpit")
    run_git(code, "commit", "-q", "-m", "remove moshpit files")
    ok(sign(client), 201)


@pytest.mark.parametrize("state", ["signed", "skipped"])
def test_a_yes_given_while_a_reading_starts_stops_the_start(client, database, read, monkeypatch, state):
    """"Read this too" copies the files first: a signature or a skip can land meanwhile."""
    client.app.state.reading_on = True
    real = snapshot.make

    def make(*args, **kwargs):  # runs in a thread, while the start waits
        if state == "signed":
            ok(sign(client), 201)
        else:
            _sql(database, "UPDATE attach SET state = 'skipped'")
        return real(*args, **kwargs)

    monkeypatch.setattr(snapshot, "make", make)
    refused(client.post(f"{BUILT}/read", json={"areas": ["legacy"]}), "ATTACH_STATE")
    body = page(client)
    assert body["reading"]["state"] == "done"
    assert [a["state"] for a in body["areas"]] == ["read", "not_read"]


def test_signing_carries_the_note_written_while_reading_and_leaves_build_as_it_is(client, database, read):
    """The rows of a started reading: already in Build, with Discovery and Design done."""
    _sql(database, "UPDATE attach SET state = 'to_sign', note = 'Mind the invoices.'")
    _sql(database, "UPDATE project SET current_phase = 'build'")
    _sql(database, "UPDATE phase SET status = 'done' WHERE id IN ('discovery', 'design')")
    _sql(database, "UPDATE phase SET status = 'active', started_at = '2027-01-01T00:00:00Z' WHERE id = 'build'")
    ok(sign(client), 201)
    assert [(n["project_id"], n["text"]) for n in ok(client.get("/v1/notes"))["items"]] == [
        ("invoice-desk", "Mind the invoices.")]
    conn = db.connect(database)
    try:
        assert tuple(conn.execute("SELECT status, started_at FROM phase WHERE id = 'build'").fetchone()) == (
            "active", "2027-01-01T00:00:00Z")
    finally:
        conn.close()


def test_a_folder_read_from_its_page_signs_and_then_takes_no_skip_and_no_reading(client, database, code, monkeypatch):
    """The project rows are the ones a start from the attached page leaves."""
    assert attach(client, code).status_code == 201
    calls = _fake_start(client, monkeypatch)
    client.app.state.reading_on = True
    ok(client.post("/v1/attach/invoice-desk/reading", json={}), 201)
    commit = run_git(code, "rev-parse", "HEAD")
    conn = db.connect(database)
    try:
        db.begin_write(conn)
        reading.new_reading(conn, "invoice-desk", commit, 10, [("app", ["app.py"], "read"),
                                                               ("legacy", ["legacy/old.py"], "not_read")])
        conn.execute("UPDATE reading SET state = 'done'")
        built_store.add_line(conn, "invoice-desk", "app", "It prints a line.", "reader", commit)
        conn.commit()
    finally:
        conn.close()
    ok(sign(client, 1), 201)
    before = checksum(code)
    refused(client.post("/v1/attach/invoice-desk/skip"), "ATTACH_STATE")
    refused(client.post("/v1/attach/invoice-desk/reading", json={}), "ATTACH_STATE")
    refused(client.post("/v1/attach/invoice-desk/reading", json={"quick": True}), "ATTACH_STATE")
    refused(client.post("/v1/attach/invoice-desk/reading/stop"), "READING_NOT_RUNNING")
    refused(client.post(f"{BUILT}/read", json={"areas": ["legacy"]}), "ATTACH_STATE")
    refused(client.post("/v1/attach/invoice-desk/note", json={"note": "late"}), "ATTACH_STATE")
    assert (len(calls), checksum(code)) == (1, before)
