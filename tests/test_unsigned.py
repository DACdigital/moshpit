"""A folder that is being read is a project that nobody signed yet: only the reading, notes, a stop, the signature and
"Skip reading" act on it. Every other way in is refused, and the folder stays as it was."""

import re

import pytest
from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from moshpit import cli
from moshpit.runs.manager import RunError
from tests.conftest import init_repo, run_git
from tests.test_appraisal_writer import build  # noqa: F401
from tests.test_control_mcp import Mcp
from tests.test_reading_routes import AID, NAMES, URL, Readers, _over, _refused, _rows, old  # noqa: F401
from tests.test_snapshot import _checksum

P = f"/v1/projects/{AID}"
CODE = "PROJECT_NOT_SIGNED"
PAGE = {"sec-fetch-site": "same-origin"}  # moshpit's own page, which the signature and the notes need
OPEN = {("POST", "/notes"), ("POST", "/runs/{rid}/stop"), ("POST", "/runs/{rid}/interrupt")}


@pytest.fixture
def read(old):  # noqa: F811
    """The folder read once, not signed: its rows are there, nothing of moshpit is in it."""
    f = old
    Readers(f)
    f.ok(f.c.post(URL, json={}), 201)
    _over(f)
    f.before = _checksum(f.folder)
    yield f
    assert _checksum(f.folder) == f.before


def _mgr(f):
    return f.c.app.state.runs


def _flow(f):
    return f.c.app.state.flow


def _agent(f, role):
    return _rows(f, "SELECT id FROM agent WHERE project_id = ? AND role_id = ? ORDER BY id", AID, role)[0][0]


def _write_routes(app):
    """(method, path under the project) of every route that writes into a project, also one added later."""
    for path, methods in app.openapi()["paths"].items():
        if path.startswith("/v1/projects/{pid}/"):
            for method in methods:
                if method not in ("get", "head", "options"):
                    yield method.upper(), path.removeprefix("/v1/projects/{pid}")


def test_every_write_route_of_the_project_is_refused(read):
    f = read
    routes = set(_write_routes(f.c.app))
    assert len(routes) > 50 and OPEN <= routes
    passed = []
    for method, path in sorted(routes - OPEN):
        url = P + re.sub(r"\{\w+\}", "1", path)
        r = f.c.request(method, url, json={})
        if r.status_code != 409 or r.json()["error"]["code"] != CODE:
            passed.append((method, path, r.status_code))
    assert passed == []


def test_the_refusal_says_that_the_project_is_not_signed(read):
    f = read
    r = f.c.post(f"{P}/sync")
    _refused(r, 409, CODE)
    assert r.json()["error"]["message"] == ("this project is not signed yet: sign What's built or skip the reading "
                                            "first")


def test_reads_notes_and_a_stop_still_work(read):
    f = read
    f.ok(f.c.get(P), 200)
    f.ok(f.c.post(f"{P}/notes", json={"text": "look at the tests", "page": "/attach"}, headers=PAGE), 201)
    _refused(f.c.post(f"{P}/runs/A-01.99/stop", json={}), 409, "RUN_NOT_ACTIVE")


async def _socket(ws: WebSocket):
    await ws.accept()
    await ws.send_text("hello")
    await ws.close()


def _connect(f, path):
    """What a websocket at `path` says first, from moshpit's own page. The product has no websocket yet."""
    app = f.c.app
    app.add_api_websocket_route(path.replace(AID, "{pid}"), _socket)
    app.router.routes.insert(0, app.router.routes.pop())  # before the UI mount, which would claim the path
    with f.c.websocket_connect(f"ws://127.0.0.1:8765{path}", headers={"origin": "http://127.0.0.1:8765"}) as ws:
        return ws.receive_text()


@pytest.mark.parametrize("under", ["/test-ws", "/notes", "/runs/A-01.1/stop"], ids=["other", "notes", "stop"])
def test_a_websocket_of_the_project_is_refused(read, under):
    with pytest.raises(WebSocketDisconnect) as refused:
        _connect(read, P + under)
    assert (refused.value.code, refused.value.reason) == (1008, ("this project is not signed yet: sign What's built "
                                                                 "or skip the reading first"))


def test_a_websocket_of_no_project_is_accepted(read):
    assert _connect(read, "/v1/test-ws") == "hello"


def test_a_websocket_of_a_signed_project_is_accepted(read):
    f = read
    version = f.ok(f.c.get(f"/v1/attach/{AID}/built"), 200)["version"]
    f.ok(f.c.post(f"/v1/attach/{AID}/built/sign", json={"version": version}, headers=PAGE), 201)
    assert _connect(f, f"{P}/test-ws") == "hello"
    f.before = _checksum(f.folder)  # the fixture compares with the folder as signed


@pytest.mark.parametrize("start", ["lead", "task", "phase", "resume"])
def test_the_run_manager_starts_nothing_but_a_reader(read, start):
    f = read
    run = _rows(f, "SELECT id FROM run WHERE project_id = ? ORDER BY id", AID)[0][0]
    if start == "task":
        with _flow(f).conn() as c:
            c.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, created_by,"
                      " created_at, role_id) VALUES (?, 'T-1', 'u1', 'build', 't', 'ready', 'task/T-1', 'x', 'x',"
                      " 'backend-dev')", (AID,))
            c.commit()
    calls = {
        "lead": lambda: _mgr(f).start_lead(AID),
        "task": lambda: _mgr(f).start_run(AID, _agent(f, "backend-dev"), "T-1"),
        "phase": lambda: _mgr(f).start_phase_run(AID, _agent(f, "planner"), "plan it"),
        "resume": lambda: _mgr(f).resume_run(AID, run),
    }
    with pytest.raises(RunError) as refused:
        f.c.portal.call(calls[start])
    assert refused.value.code == CODE
    assert _rows(f, "SELECT COUNT(*) FROM run WHERE project_id = ? AND id NOT IN (SELECT run_id FROM reading_run)",
                 AID) == [(0,)]


@pytest.mark.parametrize("tool, args", [
    ("discovery_post", {"text": "hi"}),
    ("add_sources", {"text_sources": ["x"]}),
    ("draft_answer", {"approval_id": "1", "text": "x"}),
    ("decide", {"approval_id": "1", "outcome": "approve", "reason": "x"}),
    ("resume_run", {"run_id": "A-01.1"}),
])
def test_an_mcp_tool_that_writes_is_refused(read, tool, args):
    is_error, said = Mcp(read).call(tool, project_id=AID, **args)
    assert is_error and f"{CODE}: this project is not signed yet" in said


def test_an_mcp_tool_that_reads_still_works(read):
    assert Mcp(read).ok("get_project", project_id=AID)["id"] == AID


def test_init_writes_nothing_into_the_folder(read, capsys):
    f = read
    assert cli.main(["init", str(f.folder), "--db", str(f.c.app.state.db_path)]) == 1
    assert "not signed yet" in capsys.readouterr().err


@pytest.mark.parametrize("command", [["setup"], ["confirm-main", "0" * 40], ["trust-host"]])
def test_the_mirror_commands_are_refused(read, capsys, monkeypatch, command):
    f = read
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    assert cli.main(["mirror", command[0], AID, *command[1:], "--db", str(f.c.app.state.db_path)]) == 1
    assert "not signed yet" in capsys.readouterr().err


def test_adding_the_folder_as_another_project_is_refused(read, tmp_path):
    f = read
    (f.folder / ".moshpit").mkdir()  # whoever wrote it: the folder's project is still not signed
    f.before = _checksum(f.folder)
    _refused(f.c.post("/v1/projects", json={"name": "Other name", "repo_path": str(f.folder)}), 409, CODE)
    assert _rows(f, "SELECT COUNT(*) FROM project WHERE repo_path = ?", str(f.folder)) == [(1,)]


def test_the_repository_is_not_added_through_another_folder(read):
    f = read
    projects = _rows(f, "SELECT id FROM project ORDER BY id")
    body = {"name": "Other name", "repo_path": str(f.folder / "sub"), "create_repo": True}
    _refused(f.c.post("/v1/projects", json=body), 409, CODE)
    assert not (f.folder / "sub").exists()  # the fixture compares the folder and its refs
    assert _rows(f, "SELECT id FROM project ORDER BY id") == projects


def test_init_of_another_folder_of_the_repository_writes_nothing(read, tmp_path, capsys):
    f = read
    other = tmp_path / "other-tree"
    run_git(f.folder, "worktree", "add", "-q", str(other), "-b", "side")
    f.before = _checksum(f.folder)  # with the branch and the work tree that git made here
    before = _checksum(other)
    projects = _rows(f, "SELECT id FROM project ORDER BY id")
    assert cli.main(["init", str(other), "--db", str(f.c.app.state.db_path)]) == 1
    assert "not signed yet" in capsys.readouterr().err
    assert _checksum(other) == before
    assert _rows(f, "SELECT id FROM project ORDER BY id") == projects


def _nested(f):
    """A repository of its own inside the waiting folder."""
    inner = init_repo(f.folder / "vendor")
    f.before = _checksum(f.folder)  # with the repository made here
    return inner


def test_init_of_a_repository_inside_the_folder_writes_nothing(read, capsys):
    f = read
    inner = _nested(f)
    projects = _rows(f, "SELECT id FROM project ORDER BY id")
    assert cli.main(["init", str(inner), "--db", str(f.c.app.state.db_path)]) == 1
    assert "not signed yet" in capsys.readouterr().err
    assert _rows(f, "SELECT id FROM project ORDER BY id") == projects


def test_a_repository_inside_the_folder_is_not_attached(read):
    f = read
    inner = _nested(f)
    attached = _rows(f, "SELECT id FROM attach ORDER BY id")
    _refused(f.c.post("/v1/attach", json={"name": "Vendor", "repo_path": str(inner)}), 409, CODE)
    assert _rows(f, "SELECT id FROM attach ORDER BY id") == attached


def test_moshpit_takes_no_step_of_its_own(read, monkeypatch):
    f = read
    flow = _flow(f)
    looked = []
    monkeypatch.setattr("moshpit.flow.github_main.take", lambda *a, **kw: looked.append("main"))
    monkeypatch.setattr("moshpit.flow.autopilot.advance", _record(looked, "step"))
    monkeypatch.setattr("moshpit.flow.advisor.check", lambda c, p: looked.append("advisor") or [])
    monkeypatch.setattr(f.c.app.state.plane, "_cfg", lambda pid: looked.append("plane"))
    with flow.conn() as c:
        c.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = ?", (AID,))
        c.commit()

    async def all_steps():
        await flow._look(AID)
        await flow._advance(AID)
        await flow.advisor_check(AID)
        await f.c.app.state.plane.sync_project(AID)

    f.c.portal.call(all_steps)
    assert looked == []


def _record(seen, what):
    async def step(*args, **kwargs):
        seen.append(what)
    return step


def test_a_failed_first_start_can_still_skip(old, monkeypatch):  # noqa: F811
    f = old

    async def broken(*args, **kwargs):
        raise RuntimeError("no copy")

    with monkeypatch.context() as m:
        m.setattr(f.c.app.state.readers, "start", broken)
        with pytest.raises(RuntimeError):
            f.c.post(URL, json={})
    _refused(f.c.post(f"{P}/sync"), 409, CODE)
    f.ok(f.c.post(f"/v1/attach/{AID}/skip"), 201)
    f.ok(f.c.post(f"{P}/sync"), 200)


def test_a_signed_project_takes_writes(read):
    f = read
    version = f.ok(f.c.get(f"/v1/attach/{AID}/built"), 200)["version"]
    f.ok(f.c.post(f"/v1/attach/{AID}/built/sign", json={"version": version}, headers=PAGE), 201)
    f.ok(f.c.post(f"{P}/sync"), 200)
    assert run_git(f.folder, "status", "--porcelain") == ""  # the signature committed its files
    f.before = _checksum(f.folder)  # the fixture compares with the folder as signed


@pytest.mark.parametrize("yes", ["skip", "sign"])
def test_the_yes_of_a_folder_inside_a_waiting_one_writes_nothing(old, yes):  # noqa: F811
    f = old
    Readers(f)
    inner = init_repo(f.folder / "vendor")
    for name in NAMES:
        (inner / name).mkdir()
        (inner / name / f"{name}.py").write_text(f"{name} = 1\n")
    run_git(inner, "add", "-A")
    run_git(inner, "commit", "-qm", "files")
    f.ok(f.c.post("/v1/attach", json={"name": "Vendor", "repo_path": str(inner)}), 201)
    if yes == "sign":  # read before the outer folder's reading starts
        f.ok(f.c.post("/v1/attach/vendor/reading", json={}), 201)
        f.until(lambda: f.c.get("/v1/attach/vendor/reading").json()["state"] == "done", "the inner one is read")
    f.ok(f.c.post(URL, json={}), 201)
    _over(f)
    before = _checksum(f.folder)
    if yes == "skip":
        r = f.c.post("/v1/attach/vendor/skip")
    else:
        version = f.ok(f.c.get("/v1/attach/vendor/built"), 200)["version"]
        r = f.c.post("/v1/attach/vendor/built/sign", json={"version": version}, headers=PAGE)
    _refused(r, 409, CODE)
    assert r.json()["error"]["message"] == (f"Old shop in {f.folder} is not signed yet: sign its What's built or skip "
                                            "its reading first")  # the other folder, not the one asked about
    assert _checksum(f.folder) == before
