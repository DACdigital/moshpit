"""Pin comments on a design screen and the architect's feasibility note: what the API answers and stores.

A blank pin is refused and stores nothing; a good text is stored stripped. A patch of an unknown uid or of a uid
of another project is 404 and changes nothing. Done and then open again move `comments_open` in GET /design both
times. The list filters by version and by status, oldest first, and answers the percents that were sent. The
feasibility guards change nothing; a note is read back stripped, and None before the first one.
"""

import pytest
import yaml
from fastapi.testclient import TestClient

from moshpit import db
from moshpit.api import create_app
from moshpit.events import EventBus
from moshpit.flow import design
from moshpit.gates.errors import GateError
from tests.conftest import init_repo

URL = "/v1/projects/demo"
OTHER_URL = "/v1/projects/other"
SCREENS = [{"id": "home", "title": "Home", "file": "home.html", "png": "home.png", "phone_png": "home.phone.png"}]


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "db" / "api.db"


@pytest.fixture
def client(db_path, repo):
    """As in test_design_serving.py: the API with one project on the temp repo."""
    with TestClient(create_app(db_path)) as c:
        r = c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)})
        assert r.status_code == 201, r.text
        yield c


def add_version(db_path, repo, version):
    """A design version row and its screens.yaml, as a designer's save leaves them."""
    conn = db.connect(db_path)
    conn.execute("INSERT INTO design_version (project_id, version, accepted, created_at) VALUES ('demo', ?, 0, ?)",
                 (version, db.now()))
    conn.commit()
    conn.close()
    folder = repo / ".moshpit" / "design" / f"v{version}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "screens.yaml").write_text(yaml.safe_dump({"screens": SCREENS}))


def pin(client, *, screen="home", x=1, y=1, text="tweak", version=None):
    """A pin as a user posts it; answers with the saved comment."""
    body = {"screen": screen, "x": x, "y": y, "text": text}
    if version is not None:
        body["version"] = version
    r = client.post(f"{URL}/design/comments", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def items(client, **params):
    return client.get(f"{URL}/design/comments", params=params).json()["items"]


@pytest.mark.parametrize("blank", [" ", "   ", "\t\n ", " \t "],
                         ids=["one-space", "three-spaces", "tab-and-newline", "spaces-and-tab"])
def test_a_blank_pin_is_refused_and_nothing_is_stored(client, db_path, repo, blank):
    add_version(db_path, repo, 1)
    r = client.post(f"{URL}/design/comments", json={"screen": "home", "x": 1, "y": 2, "text": blank})
    assert r.status_code == 422 and r.json()["error"]["code"] == "EMPTY_COMMENT", r.text
    assert items(client) == []


def test_a_pin_text_is_stored_stripped(client, db_path, repo):
    add_version(db_path, repo, 1)
    c = pin(client, text="  Make the button bigger.  ")
    assert c["text"] == "Make the button bigger."
    assert items(client)[0]["text"] == "Make the button bigger."
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT text FROM design_comment WHERE uid = ?", (c["uid"],)).fetchone()
    finally:
        conn.close()
    assert row["text"] == "Make the button bigger."


def test_a_patch_of_an_unknown_or_foreign_uid_is_404_and_changes_nothing(client, db_path, repo, tmp_path):
    add_version(db_path, repo, 1)
    c = pin(client, text="keep me")
    r = client.post("/v1/projects", json={"name": "Other", "repo_path": str(init_repo(tmp_path / "other-repo"))})
    assert r.status_code == 201, r.text
    r = client.patch(f"{URL}/design/comments/no-such-uid", json={"status": "done"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "COMMENT_NOT_FOUND", r.text
    r = client.patch(f"{OTHER_URL}/design/comments/{c['uid']}", json={"status": "done"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "COMMENT_NOT_FOUND", r.text
    assert [(i["uid"], i["status"], i["text"]) for i in items(client)] == [(c["uid"], "open", "keep me")]
    assert client.get(f"{OTHER_URL}/design/comments").json()["items"] == []


def test_done_then_open_moves_the_comment_count_in_the_design_view(client, db_path, repo):
    add_version(db_path, repo, 1)
    a = pin(client, text="first")
    pin(client, text="second")

    def counts():
        v = client.get(f"{URL}/design").json()["versions"][0]
        return v["comments_open"], v["comments_total"]

    assert counts() == (2, 2)
    done = client.patch(f"{URL}/design/comments/{a['uid']}", json={"status": "done"}).json()
    assert done["status"] == "done"
    assert counts() == (1, 2)
    reopened = client.patch(f"{URL}/design/comments/{a['uid']}", json={"status": "open"}).json()
    assert reopened["status"] == "open"
    assert counts() == (2, 2)


def test_the_comment_list_filters_by_version_and_status_oldest_first_with_percents(client, db_path, repo):
    add_version(db_path, repo, 1)
    add_version(db_path, repo, 2)
    a = pin(client, x=25.5, y=80, text="a", version=1)
    b = pin(client, x=0, y=100, text="b", version=2)
    c = pin(client, x=33.33, y=5, text="c", version=1)
    r = client.patch(f"{URL}/design/comments/{b['uid']}", json={"status": "done"})
    assert r.status_code == 200, r.text

    assert [i["uid"] for i in items(client)] == [a["uid"], b["uid"], c["uid"]]
    assert [(i["x"], i["y"]) for i in items(client)] == [(25.5, 80.0), (0.0, 100.0), (33.33, 5.0)]
    assert [i["uid"] for i in items(client, version=1)] == [a["uid"], c["uid"]]
    assert [i["uid"] for i in items(client, version=2)] == [b["uid"]]
    assert [i["uid"] for i in items(client, status="open")] == [a["uid"], c["uid"]]
    assert [i["uid"] for i in items(client, status="done")] == [b["uid"]]


@pytest.mark.parametrize("version", [pytest.param(2**63, id="past-int64"),
                                     pytest.param(99999999999999999999, id="far-past"),
                                     pytest.param(-1, id="negative"),
                                     pytest.param(-(2**63) - 1, id="below-int64")])
def test_the_comment_list_refuses_a_version_sqlite_cannot_bind(client, db_path, repo, version):
    """`version` is bound into `AND version = ?`: one past either int64 edge raises OverflowError, which no handler
    catches, so the list answers 500. Below zero there is no such version. Both ends are a bad request instead: a 422
    that names the field."""
    add_version(db_path, repo, 1)
    r = client.get(f"{URL}/design/comments", params={"version": version})
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"
    assert any(d.startswith("query.version: ") for d in err["details"]), err["details"]


def test_the_feasibility_guards_change_nothing_and_a_note_comes_back_stripped(client, db_path, repo):
    add_version(db_path, repo, 1)
    conn = db.connect(db_path)
    bus = EventBus()
    project = dict(conn.execute("SELECT * FROM project WHERE id = ?", ("demo",)).fetchone())
    try:
        assert design.get_feasibility(conn, "demo", 1) is None  # None before the first one
        assert design.get_feasibility(conn, "demo", 9) is None  # and for a version that does not exist
        with pytest.raises(GateError) as bad:
            design.write_feasibility(conn, bus, project, 1, "maybe", "x", actor_id="A-1")
        assert (bad.value.status, bad.value.code) == (422, "BAD_VERDICT")
        with pytest.raises(GateError) as missing:
            design.write_feasibility(conn, bus, project, 9, "ok", "x", actor_id="A-1")
        assert (missing.value.status, missing.value.code) == (404, "VERSION_NOT_FOUND")
        assert design.get_feasibility(conn, "demo", 1) is None  # the two refusals changed nothing
        wrote = conn.execute("SELECT COUNT(*) AS n FROM audit_event"
                             " WHERE project_id = 'demo' AND action = 'wrote feasibility'").fetchone()["n"]
        assert wrote == 0
        note = design.write_feasibility(conn, bus, project, 1, "ok", "  Feasible, with care.  ", actor_id="A-1")
        assert (note["verdict"], note["notes"], note["agent_id"]) == ("ok", "Feasible, with care.", "A-1")
        read = design.get_feasibility(conn, "demo", 1)
        assert (read["verdict"], read["notes"]) == ("ok", "Feasible, with care.")
    finally:
        conn.close()