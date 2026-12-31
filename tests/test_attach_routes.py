"""Attaching an existing project: the folder is looked at and nothing of it changes before the person says yes."""

import contextlib
import hashlib
import os
import shutil
import subprocess
import threading
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from moshpit import db, gitsafe
from moshpit.api import create_app
from tests.conftest import init_repo, run_git


@pytest.fixture
def database(tmp_path):
    return tmp_path / "db" / "api.db"


@pytest.fixture
def client(database):
    with TestClient(create_app(database)) as c:
        yield c


@pytest.fixture
def repo(tmp_path):
    """A project on `master` with a tracked change and an untracked file."""
    repo = init_repo(tmp_path.parent / f"{tmp_path.name}-code")
    run_git(repo, "branch", "-m", "main", "master")
    (repo / "README.md").write_text("changed, not committed\n")
    (repo / "notes.txt").write_text("untracked\n")
    return repo


def attach(client, repo, name="Invoice desk", **more):
    return client.post("/v1/attach", json={"name": name, "repo_path": str(repo), **more})


def checksum(folder):
    """Every path of the folder with `.git` in it: what it is, its mode and its bytes."""
    seen = {}
    for root, dirs, files in os.walk(folder):
        for name in dirs + files:
            path = os.path.join(root, name)
            mode = os.lstat(path).st_mode
            data = os.readlink(path).encode() if os.path.islink(path) else b""
            if os.path.isfile(path) and not os.path.islink(path):
                with open(path, "rb") as f:
                    data = f.read()
            seen[os.path.relpath(path, folder)] = (mode, hashlib.sha256(data).hexdigest())
    return seen


def test_attaching_says_what_is_there_and_changes_nothing(client, repo):
    before = checksum(repo)
    made = attach(client, repo)
    assert made.status_code == 201, made.text
    body = made.json()
    commit = run_git(repo, "rev-parse", "HEAD")
    assert (body["id"], body["name"], body["state"], body["branch"], body["commit"]) == (
        "invoice-desk", "Invoice desk", "looking", "master", commit)
    checkout = body["folder"]
    assert (checkout["changed"], checkout["untracked"]) == (["README.md"], ["notes.txt"])
    assert body["first_look"]["fetch_problem"] == "there is no remote to fetch from"
    got = client.get("/v1/attach/invoice-desk").json()
    assert {k: got[k] for k in body} == body, "the look changes between the create and the GET"
    assert {"note", "areas", "left_out"} <= set(got), "the page reads the areas, the left-out and the note from the GET"
    assert checksum(repo) == before


def test_an_attached_folder_is_not_a_project(client, repo):
    assert attach(client, repo).status_code == 201
    assert client.get("/v1/projects").json() == {"items": []}
    assert client.get("/v1/projects/invoice-desk").status_code == 404


def test_attaching_fetches_and_moves_only_the_remote_branches(client, tmp_path, monkeypatch):
    monkeypatch.setattr(gitsafe, "EXTRA_PROTOCOLS", ("file",))
    origin = init_repo(tmp_path.parent / f"{tmp_path.name}-origin")
    clone = tmp_path.parent / f"{tmp_path.name}-clone"
    subprocess.run(["git", "clone", "-q", f"file://{origin}", str(clone)], check=True)
    head = run_git(clone, "rev-parse", "HEAD")
    run_git(origin, "commit", "-q", "--allow-empty", "-m", "second")
    body = attach(client, clone).json()
    checkout = body["folder"]
    assert (body["first_look"]["fetch_problem"], checkout["upstream"], checkout["behind"]) == (None, "origin/main", 1)
    assert checkout["last_fetch"]
    assert run_git(clone, "rev-parse", "HEAD") == head
    # looking again does not fetch: what the first look found stands
    run_git(origin, "commit", "-q", "--allow-empty", "-m", "third")
    again = client.get(f"/v1/attach/{body['id']}").json()["folder"]
    assert (again["behind"], again["last_fetch"]) == (1, checkout["last_fetch"])


def test_the_attachment_is_still_there_after_a_restart(database, repo):
    with TestClient(create_app(database)) as first:
        made = attach(first, repo).json()
    with TestClient(create_app(database)) as second:
        got = second.get(f"/v1/attach/{made['id']}").json()
        assert {k: got[k] for k in made} == made, "the attachment changes across a restart"


def test_an_unknown_attachment_is_not_found(client):
    assert client.get("/v1/attach/nothing").json()["error"]["code"] == "ATTACH_NOT_FOUND"


def _plain_folder(repo):
    path = repo.parent / f"{repo.name}-plain"
    path.mkdir()
    return path


def _subfolder(repo):
    (repo / "src").mkdir()
    return repo / "src"


def _linked_worktree(repo):
    path = repo.parent / f"{repo.name}-worktree"
    run_git(repo, "worktree", "add", "-q", "-b", "other", str(path))
    return path


def _detached(repo):
    run_git(repo, "checkout", "-q", "--detach")
    return repo


def _has_moshpit(repo):
    (repo / ".moshpit").mkdir()
    return repo


def _dead_moshpit_link(repo):
    (repo / ".moshpit").symlink_to("nowhere")
    return repo


def _removed_moshpit(repo):
    (repo / ".moshpit").mkdir()
    (repo / ".moshpit" / "project.yaml").write_text("id: x\n")
    run_git(repo, "add", ".moshpit")
    run_git(repo, "commit", "-qm", "with moshpit")
    (repo / ".moshpit" / "project.yaml").unlink()
    (repo / ".moshpit").rmdir()
    return repo


@pytest.mark.parametrize(("make", "status", "code"), [
    (_plain_folder, 409, "NOT_READABLE_REPO"),
    (_subfolder, 409, "NOT_READABLE_REPO"),
    (_linked_worktree, 409, "NOT_READABLE_REPO"),
    (_detached, 409, "ATTACH_REFUSED"),
    (_has_moshpit, 409, "ALREADY_HAS_MOSHPIT"),
    (_dead_moshpit_link, 409, "ALREADY_HAS_MOSHPIT"),
    (_removed_moshpit, 409, "ATTACH_REFUSED"),
    (lambda repo: repo / "missing", 404, "PATH_NOT_FOUND"),
    (lambda repo: f"{repo}/../{repo.name}", 400, "PATH_INVALID"),
])
def test_a_folder_that_cannot_be_attached_is_refused(client, repo, make, status, code):
    path = make(repo)
    before = checksum(repo)
    refused = attach(client, path)
    assert (refused.status_code, refused.json()["error"]["code"]) == (status, code), refused.text
    assert checksum(repo) == before
    assert client.get("/v1/attach/invoice-desk").status_code == 404


@pytest.mark.parametrize(("kind", "status", "holds"), [
    ("repo", 200, True),
    ("plain", 200, False),
    ("moshpit", 200, False),
    ("outside", 403, None),
    ("missing", 404, None),
])
def test_check_folder_answers_what_holds_code(client, repo, kind, status, holds):
    """The wizard's Next asks before it advances: does the typed folder already hold code? A repository answers true.
    A plain folder and a folder that is already a project answer false. A path that is not there or is outside the
    roots answers as every route answers it."""
    if kind == "repo":
        path = repo
    elif kind == "plain":
        path = _plain_folder(repo)
    elif kind == "moshpit":
        path = _has_moshpit(repo)
    elif kind == "outside":
        path = "/etc"
    else:
        path = repo / "missing"
    got = client.get("/v1/check-folder", params={"path": str(path)})
    assert got.status_code == status, got.text
    if holds is None:
        code = {"outside": "PATH_OUTSIDE_ROOTS", "missing": "PATH_NOT_FOUND"}[kind]
        assert got.json()["error"]["code"] == code
    else:
        assert got.json() == {"holds_code": holds}


def test_check_folder_names_only_a_waiting_attach_row(client, database, repo):
    """The check names the attach row that still waits for its folder, so the wizard opens that page instead of
    trying to make a second row for the folder. A row that is not waiting is not named: the skip path writes
    .moshpit/ before it closes the row, and the check refuses such a folder before it looks at rows, so the waiting
    state is all that stands between a closed row and an offer that opens it."""
    made = attach(client, repo)
    assert made.status_code == 201
    got = client.get("/v1/check-folder", params={"path": str(repo)})
    assert got.status_code == 200
    assert got.json() == {"holds_code": True, "attach_id": made.json()["id"]}
    conn = db.connect(database)  # the row the skip path leaves: closed, and no .moshpit/ for the check to refuse on
    try:
        conn.execute("UPDATE attach SET state = 'skipped' WHERE id = ?", (made.json()["id"],))
        conn.commit()
    finally:
        conn.close()
    got = client.get("/v1/check-folder", params={"path": str(repo)})
    assert got.status_code == 200
    assert got.json() == {"holds_code": True}


def test_a_folder_in_moshpits_own_data_is_refused(client, database):
    own = init_repo(database.parent / "inside")
    assert attach(client, own).json()["error"]["code"] == "PATH_DENIED"


def test_a_folder_that_later_leads_into_moshpits_data_is_not_read(client, database, repo):
    attach(client, repo)
    own = init_repo(database.parent / "inside")
    repo.rename(repo.parent / f"{repo.name}-moved")
    repo.symlink_to(own)
    assert client.get("/v1/attach/invoice-desk").json()["error"]["code"] == "PATH_DENIED"


def test_the_same_folder_or_name_is_not_attached_twice(client, repo, tmp_path):
    assert attach(client, repo).status_code == 201
    assert attach(client, repo, name="Another").json()["error"]["code"] == "PROJECT_EXISTS"
    other = init_repo(tmp_path.parent / f"{tmp_path.name}-second")
    assert attach(client, other).json()["error"]["code"] == "PROJECT_EXISTS"


def test_a_project_that_is_there_is_not_attached(client, tmp_path):
    taken = init_repo(tmp_path.parent / f"{tmp_path.name}-taken")
    assert client.post("/v1/projects", json={"name": "Todo", "repo_path": str(taken)}).status_code == 201
    other = init_repo(tmp_path.parent / f"{tmp_path.name}-other")
    assert attach(client, other, name="Todo").json()["error"]["code"] == "PROJECT_EXISTS"
    run_git(taken, "rm", "-rq", ".moshpit")
    run_git(taken, "commit", "-qm", "without moshpit")
    assert attach(client, taken, name="New name").json()["error"]["code"] == "PROJECT_EXISTS"


def test_two_requests_at_once_make_one_attachment(database, repo, monkeypatch):
    # Both requests meet between the check and the insert. With the write lock the second never gets there while the
    # first is in, so the first goes on alone after a short wait.
    from moshpit import attach_routes  # here, so that the other tests of this file run without the module

    between = threading.Barrier(2)
    real = attach_routes.now

    def at_the_insert():
        with contextlib.suppress(threading.BrokenBarrierError):
            between.wait(timeout=2)
        return real()

    monkeypatch.setattr(attach_routes, "now", at_the_insert)
    got = []
    with TestClient(create_app(database), raise_server_exceptions=False) as client:
        both = [threading.Thread(target=lambda: got.append(attach(client, repo).status_code)) for _ in range(2)]
        for one in both:
            one.start()
        for one in both:
            one.join()
    assert sorted(got) == [201, 409]


@pytest.mark.parametrize("config", [".git/config", ".git/config.worktree"])
def test_only_the_files_of_the_folder_itself_are_named(client, repo, tmp_path, config):
    elsewhere = tmp_path.parent / f"{tmp_path.name}-elsewhere"
    elsewhere.mkdir()
    (elsewhere / "name-from-elsewhere.txt").write_text("x\n")
    run_git(repo, "config", "extensions.worktreeConfig", "true")
    run_git(repo, "config", "-f", str(repo / config), "core.worktree", str(elsewhere))
    for body in (attach(client, repo).json(), client.get("/v1/attach/invoice-desk").json()):
        assert body["folder"]["untracked"] == ["notes.txt"]


def test_a_linked_objects_folder_is_not_fetched_into(client, tmp_path, monkeypatch):
    monkeypatch.setattr(gitsafe, "EXTRA_PROTOCOLS", ("file",))
    origin = init_repo(tmp_path.parent / f"{tmp_path.name}-origin")
    clone = tmp_path.parent / f"{tmp_path.name}-clone"
    subprocess.run(["git", "clone", "-q", f"file://{origin}", str(clone)], check=True)
    run_git(origin, "commit", "-q", "--allow-empty", "-m", "second")
    elsewhere = tmp_path.parent / f"{tmp_path.name}-objects"
    (clone / ".git" / "objects").rename(elsewhere)
    (clone / ".git" / "objects").symlink_to(elsewhere)
    before = checksum(elsewhere)
    look = attach(client, clone).json()["first_look"]
    assert look["fetch_problem"] == "the repository's objects folder is a link, so nothing was fetched"
    assert checksum(elsewhere) == before


@pytest.mark.skipif(shutil.which("git-lfs") is None, reason="git-lfs is not installed")
def test_looking_with_the_installed_git_lfs_writes_nothing_into_the_project(client, repo):
    run_git(repo, "lfs", "install", "--local")
    (repo / "big.bin").write_text("one\n")
    (repo / ".gitattributes").write_text("*.bin filter=lfs\n")
    run_git(repo, "add", "big.bin", ".gitattributes")
    run_git(repo, "commit", "-qm", "a large file")
    (repo / "big.bin").write_text("two\n")
    before = checksum(repo)
    made = attach(client, repo)
    assert made.status_code == 201, made.text
    assert "big.bin" in made.json()["folder"]["changed"]
    assert client.get("/v1/attach/invoice-desk").status_code == 200
    assert checksum(repo) == before


def test_a_look_that_fails_can_be_tried_again(client, repo):
    index = (repo / ".git" / "index").read_bytes()
    (repo / ".git" / "index").write_bytes(b"not an index")
    assert attach(client, repo).json()["error"]["code"] == "GIT_FAILED"
    (repo / ".git" / "index").write_bytes(index)
    assert attach(client, repo).status_code == 201


def test_a_refused_folder_is_not_fetched(client, tmp_path, monkeypatch):
    monkeypatch.setattr(gitsafe, "EXTRA_PROTOCOLS", ("file",))
    origin = init_repo(tmp_path.parent / f"{tmp_path.name}-origin")
    clone = tmp_path.parent / f"{tmp_path.name}-clone"
    subprocess.run(["git", "clone", "-q", f"file://{origin}", str(clone)], check=True)
    assert client.post("/v1/projects", json={"name": "Todo", "repo_path": str(clone)}).status_code == 201
    run_git(clone, "rm", "-rq", ".moshpit")
    run_git(clone, "commit", "-qm", "without moshpit")
    run_git(origin, "commit", "-q", "--allow-empty", "-m", "second")
    seen = run_git(clone, "rev-parse", "origin/main")
    assert attach(client, clone, name="New name").json()["error"]["code"] == "PROJECT_EXISTS"
    assert run_git(clone, "rev-parse", "origin/main") == seen


@pytest.mark.parametrize(("route", "code"), [("/v1/attach", "ATTACH_REFUSED"), ("/v1/projects", "PROJECT_CONFLICT")])
def test_a_branch_name_that_is_not_utf8_is_refused(client, repo, route, code):
    run_git(repo, "stash", "-q", "-u")
    head = os.fsencode(repo / ".git" / "HEAD")
    commit = run_git(repo, "rev-parse", "HEAD")
    with open(os.path.join(os.fsencode(repo), b".git", b"packed-refs"), "wb") as packed:
        packed.write(commit.encode() + b" refs/heads/caf\xe9\n")
    with open(head, "wb") as f:
        f.write(b"ref: refs/heads/caf\xe9\n")
    refused = client.post(route, json={"name": "Todo", "repo_path": str(repo)})
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, code), refused.text


def test_what_the_first_look_found_is_not_said_as_the_state_now(client, repo):
    made = attach(client, repo).json()
    assert made["first_look"]["fetch_problem"] == "there is no remote to fetch from"
    os.utime(repo / ".git" / "index")
    (repo / ".git" / "FETCH_HEAD").write_text("")  # the person fetches afterwards
    later = int(datetime.now(UTC).timestamp()) + 3600
    os.utime(repo / ".git" / "FETCH_HEAD", (later, later))
    again = client.get(f"/v1/attach/{made['id']}").json()
    assert "fetch_problem" not in again["folder"]
    assert again["folder"]["last_fetch"] == datetime.fromtimestamp(later, UTC).isoformat()
    assert again["first_look"] == made["first_look"]


def test_a_later_fetch_of_the_person_counts_as_the_last_one(client, tmp_path, monkeypatch):
    monkeypatch.setattr(gitsafe, "EXTRA_PROTOCOLS", ("file",))
    origin = init_repo(tmp_path.parent / f"{tmp_path.name}-origin")
    clone = tmp_path.parent / f"{tmp_path.name}-clone"
    subprocess.run(["git", "clone", "-q", f"file://{origin}", str(clone)], check=True)
    made = attach(client, clone).json()
    (clone / ".git" / "FETCH_HEAD").write_text("")
    later = datetime.now(UTC).timestamp() + 3600
    os.utime(clone / ".git" / "FETCH_HEAD", (later, later))
    again = client.get(f"/v1/attach/{made['id']}").json()
    assert again["folder"]["last_fetch"] > made["folder"]["last_fetch"]


def test_the_persons_choices_are_kept_with_the_record(client, database, repo):
    attach(client, repo, project_type="generic", max_parallel_agents=7, share=40)
    conn = db.connect(database)
    row = conn.execute("SELECT project_type, max_agents, share FROM attach").fetchone()
    conn.close()
    assert tuple(row) == ('["generic"]', 7, 40)


def test_the_database_is_free_while_the_folder_is_looked_at(client, database, repo, monkeypatch):
    from moshpit import attach_routes

    real = attach_routes.fetched_state

    def looking(path):
        other = db.connect(database)
        other.execute("PRAGMA busy_timeout = 0")
        other.execute("BEGIN IMMEDIATE")  # raises "database is locked" when the look holds the lock
        other.rollback()
        other.close()
        return real(path)

    monkeypatch.setattr(attach_routes, "fetched_state", looking)
    assert attach(client, repo).status_code == 201


@pytest.mark.parametrize("switch", [("switch", "-q", "-c", "other"), ("switch", "-q", "--detach")])
def test_a_branch_switched_during_the_look_is_refused_and_leaves_no_row(client, repo, monkeypatch, switch):
    from moshpit import attach_routes

    real = attach_routes.fetched_state

    def switched(path):
        run_git(repo, *switch)
        return real(path)

    monkeypatch.setattr(attach_routes, "fetched_state", switched)
    refused = attach(client, repo)
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "ATTACH_REFUSED"), refused.text
    assert client.get("/v1/attach/invoice-desk").status_code == 404


@pytest.mark.parametrize(("typed", "code"), [("~nobody-of-this-name/x", "PATH_INVALID"), ("!!!", "ATTACH_REFUSED")])
def test_a_path_or_name_that_leads_nowhere_is_refused(client, repo, typed, code):
    refused = attach(client, typed) if typed.startswith("~") else attach(client, repo, name=typed)
    assert refused.json()["error"]["code"] == code, refused.text


@pytest.mark.parametrize("body", [
    {"name": "x" * 201, "repo_path": "/x"}, {"name": "A", "repo_path": "/x", "share": 101},
    {"name": "A", "repo_path": "/x", "max_parallel_agents": 201},
    {"name": "A", "repo_path": "/x", "max_parallel_agents": True},
    {"name": "", "repo_path": "/x"}, {"name": "  ", "repo_path": "/x"}, {"name": "A", "repo_path": ""},
    {"name": "A", "repo_path": "/x", "share": 0}, {"name": "A", "repo_path": "/x", "max_parallel_agents": 0},
    {"name": "A", "repo_path": "/x", "project_type": "no such type"},
])
def test_a_bad_request_is_refused(client, body):
    assert client.post("/v1/attach", json=body).status_code == 422


def test_an_older_database_gets_the_table(database, repo):
    db.init_db(database)
    conn = db.connect(database)
    conn.execute("DROP TABLE attach")
    conn.execute("UPDATE schema_version SET version = 49")
    conn.commit()
    conn.close()
    with TestClient(create_app(database)) as client:
        assert attach(client, repo).status_code == 201


def test_the_look_names_the_areas_and_what_is_left_out(client, repo):
    (repo / "package-lock.json").write_text("{}\n")
    (repo / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(10))
    run_git(repo, "add", "package-lock.json", "logo.png")
    run_git(repo, "commit", "-q", "-m", "add a lock file and a picture")
    attach(client, repo)
    got = client.get("/v1/attach/invoice-desk").json()
    assert got["areas"], "the files of the commit are cut into areas"
    assert [a["name"] for a in got["areas"]] == ["Project files"], "a top-level file only: no folder to name it by"
    named = {p for area in got["areas"] for p in area["files"]} | {p for p, _ in got["left_out"]}
    assert named == set(run_git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines())
    assert {"lock file", "picture"} <= {reason for _, reason in got["left_out"]}


def test_the_page_caps_what_it_lists_and_keeps_the_counts(client, repo):
    """Every path was sent and listed; on a phone that buries the note and Start. The page lists at most so many
    paths, and the counts and the left-out total stay true so the page can say how many more there are."""
    for n in range(260):
        (repo / "src").mkdir(exist_ok=True)
        (repo / "src" / f"part{n}.py").write_text(f"def part{n}(): pass\n")
    (repo / "img").mkdir()
    for n in range(250):
        (repo / "img" / f"pic{n}.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(4))
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "many files and many pictures")
    attach(client, repo)
    got = client.get("/v1/attach/invoice-desk").json()
    big = max(got["areas"], key=lambda a: a["source"])
    assert (big["source"], len(big["files"])) == (260, 200), "an area lists at most 200 paths and counts them all"
    assert (len(got["left_out"]), got["left_out_total"]) == (200, 250), "left out is capped and its total is kept"


def test_a_name_that_is_not_utf8_is_shown_escaped_and_the_page_works(client, repo):
    """A committed name that is not UTF-8 made the page fail. Names go out the way read_state shows them: escaped,
    in the areas, in their own name and in left out."""
    (repo / os.fsdecode(b"odd\xffname.py")).write_text("x = 1\n")
    odd_dir = repo / os.fsdecode(b"odd2\xff")
    odd_dir.mkdir()
    (odd_dir / "deep.py").write_text("x = 1\n")
    (repo / os.fsdecode(b"odd\xffpic.png")).write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(4))
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "names that are not utf-8")
    assert attach(client, repo).status_code == 201
    got = client.get("/v1/attach/invoice-desk")
    assert got.status_code == 200, got.text
    body = got.json()
    listed = {p for area in body["areas"] for p in area["files"]}
    assert {"odd\\udcffname.py", "odd2\\udcff/deep.py"} <= listed, sorted(listed)
    assert any("odd2\\udcff" in a["name"] for a in body["areas"]), [a["name"] for a in body["areas"]]
    assert ["odd\\udcffpic.png", "picture"] in body["left_out"], body["left_out"]


def test_the_note_is_kept_and_has_a_length_limit(client, repo):
    attach(client, repo)
    ok = client.post("/v1/attach/invoice-desk/note", json={"note": "customers should pay by card"})
    assert ok.status_code == 200, ok.text
    assert client.get("/v1/attach/invoice-desk").json()["note"] == "customers should pay by card"
    too_long = client.post("/v1/attach/invoice-desk/note", json={"note": "x" * 2001})
    assert too_long.status_code == 422
    assert too_long.json()["error"]["code"] == "NOTE_TOO_LONG"


def test_overview_lists_a_folder_that_has_not_started(client, repo):
    """The All projects screen reads the overview: a folder that was looked at and has not started is
    listed with its id and name, and is not a project."""
    assert attach(client, repo).status_code == 201
    body = client.get("/v1/overview").json()
    assert body["not_started"] == [{"id": "invoice-desk", "name": "Invoice desk"}]
    assert body["projects"] == []


def test_overview_leaves_out_a_folder_that_has_started(client, repo, database):
    """After the yes the folder is a project, not a folder that has not started. The skip machinery is
    tested in test_attach_skip.py; here the row is moved to its started state directly."""
    assert attach(client, repo).status_code == 201
    conn = db.connect(database)
    try:
        conn.execute("UPDATE attach SET state = 'skipped' WHERE id = 'invoice-desk'")
        conn.commit()
    finally:
        conn.close()
    assert client.get("/v1/overview").json()["not_started"] == []


def test_overview_without_folders_has_an_empty_not_started_list(client):
    assert client.get("/v1/overview").json()["not_started"] == []


def test_overview_leaves_out_a_folder_that_is_already_a_project(client, repo, database, tmp_path):
    """A folder that is already a project keeps its 'looking' row: an attached definition that starts in Discovery
    is added as usual and the row stays, and a CLI add never closes it. The overview must not list such a folder
    beside its project card. One project matches a row by id alone (its own repo_path points elsewhere), one
    matches by repo_path alone (its id differs); a folder of its own stays listed."""
    other = init_repo(tmp_path.parent / f"{tmp_path.name}-other")
    conn = db.connect(database)
    try:
        conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at, current_phase)"
                     " VALUES ('same-id', 'u-same', 'Same id', ?, '2026-12-31T00:00:00+00:00', 'build')", (str(tmp_path),))
        conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at, current_phase)"
                     " VALUES ('other-id', 'u-other', 'Other id', ?, '2026-12-31T00:00:00+00:00', 'discovery')", (str(other),))
        sha = run_git(repo, "rev-parse", "HEAD").strip()
        for aid, name, path in (("same-id", "Same id", str(repo)), ("other-repo", "Other repo", str(other)),
                                ("keep-looking", "Kept", str(repo.parent))):
            conn.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, created_at)"
                         " VALUES (?,?,?, 'looking', 'main', ?, '2026-12-31T00:00:00+00:00')", (aid, name, path, sha))
        conn.commit()
    finally:
        conn.close()
    assert client.get("/v1/overview").json()["not_started"] == [{"id": "keep-looking", "name": "Kept"}]
