"""The decision owner of a new project: moshpit writes it into the brief, so no agent asks who decides."""

from pathlib import Path

import pytest
import yaml

from moshpit import db
from moshpit.cli import main
from moshpit.flow import discovery
from moshpit.loader import load_definition
from moshpit.template import write_template
from tests.flow_env import make_api
from tests.conftest import init_repo, run_git

NOBODY_NAMED = "The person who made this project"


def owner_of(brief: dict) -> dict:
    return next(s for s in brief["sections"] if s["section"] == "owner")


def made(tmp_path, repo, monkeypatch, seats: dict | None = None):
    """A project made over the API in a repository that has no moshpit files yet."""
    if seats is not None:
        data = tmp_path / "data"
        data.mkdir()
        (data / "integrations.yaml").write_text(yaml.safe_dump({"demo": {"seats": seats}}))
    client, f = make_api(tmp_path, repo, monkeypatch, existing_project=True)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield client, f


def brief_of(f) -> dict:
    return f.ok(f.get("/discovery"))["brief"]


@pytest.mark.parametrize(("actor", "seats", "expected"), [
    (None, None, NOBODY_NAMED),
    ("sam", None, "sam"),
    ("sam", {"label": {"kind": "human", "name": "Kim Example"}}, "Kim Example"),
    (None, {"label": {"kind": "external", "name": "Kim Example"}}, "Kim Example"),
    (None, {"label": {"kind": "human", "name": "Kim\n## Scope"}}, "Kim ## Scope"),  # one line, never a heading
    ("sam", {"label": {"kind": "nobody"}}, "sam"),  # a broken seats section does not stop the project
    ("sam", ["not", "a", "mapping"], "sam"),
    (None, {"label": {"kind": "human", "name": "## Scope"}}, "Scope"),  # a name is never a heading
    ("sam", {"label": {"kind": "human", "name": "# #"}}, "sam"),  # nothing left of the name
], ids=["no name", "the maker", "project owner", "outside project owner", "two-line name", "broken seats", "seats not a mapping", "a heading as name", "only heading marks"])
def test_a_new_project_has_its_decision_owner(tmp_path, repo, monkeypatch, actor, seats, expected):
    if actor:
        monkeypatch.setenv("MOSHPIT_ACTOR", actor)
    else:
        monkeypatch.delenv("MOSHPIT_ACTOR", raising=False)

    for _client, f in made(tmp_path, repo, monkeypatch, seats):
        owner = owner_of(brief_of(f))

    assert (owner["text"], owner["complete"]) == (expected, True)
    assert run_git(repo, "status", "--porcelain", ".moshpit/discovery").strip() == ""
    # the brief is part of the definition's own commit: nothing waits for a sync
    assert run_git(repo, "log", "-1", "--format=%s", "--", ".moshpit/discovery/brief.md").strip() == (
        "Add moshpit project definition")


def test_the_person_changes_the_decision_owner_in_the_brief(tmp_path, repo, monkeypatch):
    for client, f in made(tmp_path, repo, monkeypatch):
        f.ok(client.put("/v1/projects/demo/discovery/sections/owner", json={"text": "Kim Example"}))
        owner = owner_of(brief_of(f))

    assert (owner["text"], owner["complete"]) == ("Kim Example", True)


def test_a_repository_with_moshpit_files_keeps_its_brief(tmp_path, repo, monkeypatch):
    write_template(repo, "Demo", "demo")
    client, f = make_api(tmp_path, repo, monkeypatch, existing_project=True)

    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        owner = owner_of(brief_of(f))

    assert (owner["text"], owner["complete"]) == ("", False)


def test_init_from_the_command_line_fills_the_decision_owner(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("MOSHPIT_ACTOR", "sam")

    assert main(["init", str(repo), "--name", "Demo", "--db", str(tmp_path / "db" / "c.db")]) == 0

    assert discovery.read_sections(repo, "brief") == {"owner": "sam"}


@pytest.mark.parametrize("actor, seat, expected", [
    ("Sam Example", None, NOBODY_NAMED),  # a personal name never reaches the repository
    ("sam", "Kim Example", "Kim Example"),
    (None, f"Kim of {Path.home()}/work", "Kim of ~/work"),
], ids=["personal name", "project owner", "a home path in the name"])
def test_init_reads_who_decides_as_the_wizard_does(tmp_path, repo, monkeypatch, actor, seat, expected):
    if actor:
        monkeypatch.setenv("MOSHPIT_ACTOR", actor)
    else:
        monkeypatch.delenv("MOSHPIT_ACTOR", raising=False)
    data = tmp_path / "db"  # the seats are read from the folder of the database
    data.mkdir()
    if seat:
        (data / "integrations.yaml").write_text(yaml.safe_dump({"demo": {"seats": {"label": {
            "kind": "human", "name": seat}}}}))

    assert main(["init", str(repo), "--name", "Demo", "--db", str(data / "c.db")]) == 0

    owner = discovery.read_sections(repo, "brief")["owner"]
    assert owner == expected


def test_init_on_a_repository_with_moshpit_files_keeps_its_brief(tmp_path, repo):
    write_template(repo, "Demo", "demo")

    assert main(["init", str(repo), "--db", str(tmp_path / "db" / "c.db")]) == 0

    conn = db.connect(tmp_path / "db" / "c.db")
    brief = discovery.get_doc(conn, {"id": "demo", "repo_path": str(repo)}, "brief")
    assert (owner_of(brief)["text"], owner_of(brief)["complete"]) == ("", False)


def test_init_on_a_taken_id_writes_nothing(tmp_path, repo, capsys):
    other = init_repo(tmp_path / "other")
    data = tmp_path / "db"
    args = ["--name", "Demo", "--db", str(data / "c.db")]
    assert main(["init", str(other), *args]) == 0
    # the seat of the project that holds the id: it says nothing about this repository
    (data / "integrations.yaml").write_text(yaml.safe_dump(
        {"demo": {"seats": {"label": {"kind": "human", "name": "Kim Example"}}}}))
    before = run_git(repo, "rev-parse", "HEAD")

    assert main(["init", str(repo), *args]) == 1

    assert "already exists" in capsys.readouterr().err
    assert run_git(repo, "rev-parse", "HEAD") == before
    assert not (repo / ".moshpit").exists()


def left_half_way(tmp_path, repo):
    """A first registration that failed after the template commit: the database refused the project."""
    broken = tmp_path / "broken" / "c.db"
    db.init_db(broken)
    conn = db.connect(broken)
    conn.execute("CREATE TRIGGER refuse BEFORE INSERT ON project BEGIN SELECT RAISE(ABORT, 'no'); END")
    conn.commit()
    assert main(["init", str(repo), "--name", "Demo", "--db", str(broken)]) == 1
    assert discovery.read_sections(repo, "brief")["owner"]


def test_init_tried_again_completes_the_decision_owner(tmp_path, repo):
    left_half_way(tmp_path, repo)

    assert main(["init", str(repo), "--db", str(tmp_path / "db" / "c.db")]) == 0

    conn = db.connect(tmp_path / "db" / "c.db")
    owner = owner_of(discovery.get_doc(conn, {"id": "demo", "repo_path": str(repo)}, "brief"))
    assert (owner["text"], owner["complete"]) == (NOBODY_NAMED, True)


def test_the_wizard_tried_again_completes_the_decision_owner(tmp_path, repo, monkeypatch):
    left_half_way(tmp_path, repo)
    client, f = make_api(tmp_path, repo, monkeypatch, existing_project=True)

    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        owner = owner_of(brief_of(f))

    assert (owner["text"], owner["complete"]) == (NOBODY_NAMED, True)


def test_init_again_leaves_a_decision_owner_the_person_marked_open(tmp_path, repo):
    args = ["init", str(repo), "--name", "Demo", "--db", str(tmp_path / "db" / "c.db")]
    assert main(args) == 0
    conn = db.connect(tmp_path / "db" / "c.db")
    project = {"id": "demo", "repo_path": str(repo)}
    discovery.update_section(conn, None, project, "owner", complete=False, actor_type="human", actor_id="po")

    assert main(args) == 0

    assert owner_of(discovery.get_doc(conn, project, "brief"))["complete"] is False


def test_an_unreadable_brief_does_not_stop_a_registration(tmp_path, repo):
    write_template(repo, "Demo", "demo")
    (discovery.ddir(repo) / "brief.md").write_bytes(b"\xff")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "a brief that is not text")

    assert main(["init", str(repo), "--db", str(tmp_path / "db" / "c.db")]) == 0


def test_an_empty_decision_owner_stays_open(tmp_path, repo):
    write_template(repo, "Demo", "demo", brief="## Decision owner\n")

    assert main(["init", str(repo), "--db", str(tmp_path / "db" / "c.db")]) == 0

    conn = db.connect(tmp_path / "db" / "c.db")
    brief = discovery.get_doc(conn, {"id": "demo", "repo_path": str(repo)}, "brief")
    assert owner_of(brief)["complete"] is False


def test_a_brief_with_more_than_the_owner_is_not_marked_complete(tmp_path, repo):
    write_template(repo, "Demo", "demo", brief="## Goal\n\ng\n\n## Decision owner\n\nKim\n")

    assert main(["init", str(repo), "--db", str(tmp_path / "db" / "c.db")]) == 0

    conn = db.connect(tmp_path / "db" / "c.db")
    brief = discovery.get_doc(conn, {"id": "demo", "repo_path": str(repo)}, "brief")
    assert (owner_of(brief)["text"], owner_of(brief)["complete"]) == ("Kim", False)


def test_the_question_bank_does_not_ask_who_decides_or_how_fast():
    for ptype in discovery.read_bank():
        groups = [g for role in ("analyst", "architect") for g in ptype[role]]
        assert "owner" not in [g["group"] for g in groups], ptype["id"]
        text = " ".join(q for g in groups for q in g["questions"])
        assert "Who decides" not in text and "in days" not in text, ptype["id"]


def test_the_analyst_is_not_asked_to_ask_about_the_architects_subjects():
    for ptype in discovery.read_bank():
        text = " ".join(q for g in ptype["analyst"] for q in g["questions"]).lower()
        for words in ("data, access", "delivers the data", "confirms the estimate"):
            assert words not in text, ptype["id"]


@pytest.fixture
def roles(repo):
    write_template(repo, "Demo", commit=False)
    return {k: v.prompt for k, v in load_definition(repo).roles.items()}


@pytest.mark.parametrize("role", ["analyst", "architect"])
@pytest.mark.parametrize("line", [
    "Never ask who decides or how fast they answer",
    "One open decision has one question and one owner",
    "Never ask again what is answered or recorded",
    "who is waited on",
], ids=["no owner question", "one owner", "no second asking", "waited on"])
def test_the_discovery_role_texts(roles, role, line):
    assert line in roles[role]
