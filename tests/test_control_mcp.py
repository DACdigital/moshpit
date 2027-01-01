"""The control MCP server at /mcp: token, tools, deciding rules, audit. Fake SDK, no network."""

import ast
import errno
import inspect
import json
import os
import stat
import textwrap
from pathlib import Path

import pytest

from moshpit import control_mcp, db, digest
from moshpit.events import append_run_event
from moshpit.marks import PERSON_MARK
from moshpit.safe_read import ReadError
from tests.flow_env import MOCKUP, make_api
from tests.raised_gates import open_gate

HOST = {"Host": "127.0.0.1:8765"}  # the transport only accepts local host names


class Mcp:
    """A tiny JSON-RPC client over the TestClient (stateless streamable HTTP, JSON responses)."""

    def __init__(self, f, caller="orchestrator"):
        self.f, self.caller, self.n = f, caller, 0
        self.token = f.c.app.state.mcp_token

    def headers(self, token="", caller=None):
        h = {**HOST, "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
             "Authorization": f"Bearer {token or self.token}"}
        name = self.caller if caller is None else caller
        if name:
            h["X-Moshpit-Caller"] = name
        return h

    def raw(self, method, params=None, **kw):
        self.n += 1
        return self.f.c.post("/mcp", json={"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}},
                             headers=self.headers(**kw))

    def call(self, tool, **args):
        """Returns (is_error, data). data is the parsed JSON of the tool, or the error text."""
        r = self.raw("tools/call", {"name": tool, "arguments": args})
        assert r.status_code == 200, r.text
        res = r.json()["result"]
        text = res["content"][0]["text"]
        return res["isError"], (text if res["isError"] else json.loads(text))

    def ok(self, tool, **args):
        err, data = self.call(tool, **args)
        assert not err, data
        return data


@pytest.fixture
def mc(tmp_path, repo, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f, Mcp(f)


def audit_of(f, actor_type=None):
    items = f.get("/audit", params={"limit": 200}).json()["items"]
    return [e for e in items if actor_type in (None, e["actor_type"])]


def tool_rows(items):
    """The one row each changing tool call writes about itself; the call's other rows are the caller's too."""
    return [e for e in items if e["action"].startswith("mcp ")]


def raise_human_gate(f, gate="merge", payload=None):
    return open_gate(f.c.app, gate, "Please decide", payload=payload or {})


# token -------------------------------------------------------------------------------------------

def test_token_is_required(mc):
    f, m = mc
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    h = m.headers()
    no_token = {k: v for k, v in h.items() if k != "Authorization"}
    r = f.c.post("/mcp", json=body, headers=no_token)
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    assert f.c.post("/mcp", json=body, headers=m.headers(token="wrong")).status_code == 401
    assert f.c.post("/mcp", json=body, headers={**h, "Authorization": f"Basic {m.token}"}).status_code == 401
    assert f.c.post("/mcp", json=body, headers=h).status_code == 200


def test_token_file_is_made_once_with_mode_600(tmp_path, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    token = control_mcp.load_token(tmp_path / "data")
    f = tmp_path / "data" / "mcp.token"
    assert len(token) == 64 and int(token, 16) >= 0
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    assert control_mcp.load_token(tmp_path / "data") == token


def test_token_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv(control_mcp.TOKEN_ENV, "from-env")
    assert control_mcp.load_token(tmp_path / "data") == "from-env"
    assert not (tmp_path / "data").exists()
    assert control_mcp.token_ok("Bearer from-env", "from-env")
    assert not control_mcp.token_ok("Bearer from-env2", "from-env")
    assert not control_mcp.token_ok(None, "from-env")


def test_a_missing_token_file_is_made_with_mode_600_and_a_64_hex_token(tmp_path, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    data = tmp_path / "data"
    token = control_mcp.load_token(data)
    f = data / "mcp.token"
    assert len(token) == 64 and int(token, 16) >= 0
    assert f.read_text().strip() == token
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600


def test_an_existing_empty_token_file_is_replaced_with_mode_600(tmp_path, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    data = tmp_path / "data"
    data.mkdir()
    f = data / "mcp.token"
    f.write_text("")
    os.chmod(f, 0o644)
    token = control_mcp.load_token(data)
    assert len(token) == 64 and int(token, 16) >= 0
    assert f.read_text().strip() == token
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600


def test_an_existing_non_empty_token_file_is_returned_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    data = tmp_path / "data"
    data.mkdir()
    f = data / "mcp.token"
    f.write_text("a" * 64 + "\n")
    assert control_mcp.load_token(data) == "a" * 64
    assert f.read_text() == "a" * 64 + "\n"  # the read path does not rewrite the operator's file


# Token-path states. A row sets the state up and returns (outcome, verify):
#   "made"    a new 64-hex token is written to a 0600 regular file
#   "same"    the token that is already there comes back, the file is not rewritten
#   "refused" RuntimeError, and nothing was written through or over what is at the path
# verify(token, exc) checks what the row cares about. Nothing may hang: a FIFO must not be opened.

TOKEN = "b" * 64


def _row_missing(data, tmp, mp, request):
    return "made", lambda token, exc: None


def _row_empty(data, tmp, mp, request):
    (data / "mcp.token").write_text("")
    os.chmod(data / "mcp.token", 0o644)
    return "made", lambda token, exc: None


def _row_hardlinked_empty(data, tmp, mp, request):
    other = data / "other"
    other.write_text("")
    os.link(other, data / "mcp.token")
    ino = os.stat(other).st_ino

    def verify(token, exc):
        assert other.read_text() == "" and os.stat(other).st_ino == ino  # the other name is untouched
        assert os.stat(data / "mcp.token").st_ino != ino
    return "made", verify


def _row_dangling_link(data, tmp, mp, request):
    (data / "mcp.token").symlink_to(tmp / "target")
    return "refused", lambda token, exc: None if not (tmp / "target").exists() else pytest.fail("target created")


def _row_live_link_to_empty_file(data, tmp, mp, request):
    target = tmp / "target"
    target.write_text("")
    os.chmod(target, 0o644)
    (data / "mcp.token").symlink_to(target)

    def verify(token, exc):
        assert target.read_text() == "" and stat.S_IMODE(os.stat(target).st_mode) == 0o644
    return "refused", verify


def _row_link_to_dev_null(data, tmp, mp, request):
    (data / "mcp.token").symlink_to("/dev/null")
    return "refused", lambda token, exc: None


def _row_fifo(data, tmp, mp, request):
    os.mkfifo(data / "mcp.token")  # opening it with no writer blocks forever
    return "refused", lambda token, exc: None


def _row_socket(data, tmp, mp, request):
    import socket
    mp.chdir(data)  # a relative bind keeps the path under the AF_UNIX length limit
    s = socket.socket(socket.AF_UNIX)
    request.addfinalizer(s.close)
    s.bind("mcp.token")
    return "refused", lambda token, exc: None


def _row_directory(data, tmp, mp, request):
    (data / "mcp.token").mkdir()
    return "refused", lambda token, exc: None


def _row_existing_valid_token(data, tmp, mp, request):
    (data / "mcp.token").write_text(TOKEN + "\n")
    return "same", lambda token, exc: None


def _row_link_planted_right_after_the_unlink(data, tmp, mp, request):
    f = data / "mcp.token"
    f.write_text("")
    victim = tmp / "victim"
    real_unlink = os.unlink

    def unlink_then_plant(path, *a, **kw):
        real_unlink(path, *a, **kw)
        if os.fspath(path) == os.fspath(f):
            os.symlink(victim, f)  # the race: someone links the name between our unlink and our create
    mp.setattr(os, "unlink", unlink_then_plant)

    def verify(token, exc):
        assert not victim.exists()  # nothing was written through the link
    return "refused", verify


def _row_other_server_wins_the_create(data, tmp, mp, request):
    f = data / "mcp.token"
    real_link = os.link

    def link_after_a_rival_wrote(src, dst, *a, **kw):
        if os.fspath(dst) == os.fspath(f):
            f.write_text(TOKEN + "\n")  # a second server got there first
        return real_link(src, dst, *a, **kw)
    mp.setattr(os, "link", link_after_a_rival_wrote)
    return "same", lambda token, exc: None


def _row_strict_umask(data, tmp, mp, request):
    old = os.umask(0o277)  # the open mode 0600 would become 0400: only fchmod gives 0600
    request.addfinalizer(lambda: os.umask(old))
    return "made", lambda token, exc: None


def _row_open_fails_with_a_raw_oserror(data, tmp, mp, request):
    def deny(path, *a, **kw):
        raise PermissionError(13, "Permission denied", os.fspath(path))
    mp.setattr(os, "open", deny)

    def verify(token, exc):
        text = str(exc.value)
        assert "Permission denied" not in text and "Errno" not in text and str(tmp) not in text
    return "refused", verify


def _row_double_unlink_race(data, tmp, mp, request):
    f = data / "mcp.token"
    f.write_text("")
    real_unlink = os.unlink

    def other_server_unlinks_first(path, *a, **kw):
        if os.fspath(path) == os.fspath(f):
            real_unlink(path, *a, **kw)  # the rival's unlink won; ours now finds nothing
        return real_unlink(path, *a, **kw)
    mp.setattr(os, "unlink", other_server_unlinks_first)
    return "made", lambda token, exc: None


def _row_mkdir_denied(data, tmp, mp, request):
    data.rmdir()  # mkdir(exist_ok=True) swallows an error on a dir that exists, so the dir must be missing

    def deny(path, *a, **kw):
        raise PermissionError(13, "Permission denied", os.fspath(path))
    mp.setattr(os, "mkdir", deny)
    return "refused", lambda token, exc: None


def _row_data_dir_is_a_file(data, tmp, mp, request):
    data.rmdir()
    data.write_text("not a directory")
    return "refused", lambda token, exc: None if data.read_text() == "not a directory" else pytest.fail("data file changed")


def _row_lstat_denied(data, tmp, mp, request):
    f = data / "mcp.token"
    real_lstat = os.lstat

    def deny(path, *a, **kw):
        if os.fspath(path) == os.fspath(f):
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_lstat(path, *a, **kw)
    mp.setattr(os, "lstat", deny)
    return "refused", lambda token, exc: None


def _plant_at_the_race(data, mp, plant):
    """Run `plant(f)` right before our os.link, so the link meets an existing name (EEXIST)."""
    f = data / "mcp.token"
    real_link = os.link

    def link_after_a_plant(src, dst, *a, **kw):
        if os.fspath(dst) == os.fspath(f):
            plant(f)
        return real_link(src, dst, *a, **kw)
    mp.setattr(os, "link", link_after_a_plant)


def _row_fifo_planted_at_the_race(data, tmp, mp, request):
    _plant_at_the_race(data, mp, os.mkfifo)  # the read after EEXIST must not block on it
    return "refused", lambda token, exc: None


def _row_directory_planted_at_the_race(data, tmp, mp, request):
    _plant_at_the_race(data, mp, os.mkdir)
    return "refused", lambda token, exc: None


def _row_live_link_planted_at_the_race(data, tmp, mp, request):
    target = tmp / "target"
    target.write_text(TOKEN + "\n")  # a link to a non-empty file: a following read would return TOKEN
    _plant_at_the_race(data, mp, lambda f: os.symlink(target, f))
    return "refused", lambda token, exc: None if target.read_text() == TOKEN + "\n" else pytest.fail("target changed")


def _row_eexist_empty(data, tmp, mp, request):
    _plant_at_the_race(data, mp, lambda f: f.write_text(""))  # the winner's file is empty: never accepted as a token
    return "refused", lambda token, exc: None


def _row_eexist_whitespace(data, tmp, mp, request):
    _plant_at_the_race(data, mp, lambda f: f.write_text("  \n\t\n"))
    return "refused", lambda token, exc: None


def _row_existing_whitespace_at_start(data, tmp, mp, request):
    (data / "mcp.token").write_text(" \n")
    return "made", lambda token, exc: None


TOKEN_ROWS = {
    "eexist-empty": _row_eexist_empty,
    "eexist-whitespace": _row_eexist_whitespace,
    "existing-whitespace-at-start": _row_existing_whitespace_at_start,
    "missing": _row_missing,
    "empty": _row_empty,
    "hardlinked-empty": _row_hardlinked_empty,
    "dangling-link": _row_dangling_link,
    "live-link-to-empty-file": _row_live_link_to_empty_file,
    "link-to-dev-null": _row_link_to_dev_null,
    "fifo": _row_fifo,
    "socket": _row_socket,
    "directory": _row_directory,
    "existing-valid-token": _row_existing_valid_token,
    "link-planted-after-unlink": _row_link_planted_right_after_the_unlink,
    "other-server-wins-the-create": _row_other_server_wins_the_create,
    "strict-umask": _row_strict_umask,
    "open-fails-with-oserror": _row_open_fails_with_a_raw_oserror,
    "double-unlink-race": _row_double_unlink_race,
    "mkdir-denied": _row_mkdir_denied,
    "data-dir-is-a-file": _row_data_dir_is_a_file,
    "lstat-denied": _row_lstat_denied,
    "eexist-fifo": _row_fifo_planted_at_the_race,
    "eexist-directory": _row_directory_planted_at_the_race,
    "eexist-live-link-to-token": _row_live_link_planted_at_the_race,
}


@pytest.mark.parametrize("row", list(TOKEN_ROWS))
def test_load_token_over_every_state_of_the_token_path(row, tmp_path, monkeypatch, request):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    data = tmp_path / "data"
    data.mkdir()  # first: the umask row must not make the parent unwritable
    f = data / "mcp.token"
    outcome, verify = TOKEN_ROWS[row](data, tmp_path, monkeypatch, request)
    before = os.lstat(f).st_mode if os.path.lexists(f) else None
    if outcome == "refused":
        with pytest.raises(RuntimeError) as exc:
            control_mcp.load_token(data)
        if before is not None and not stat.S_ISREG(before):
            assert os.lstat(f).st_mode == before  # the refused thing is still what it was
        text = str(exc.value)  # a fixed message: no host path, no errno text, in every refused row
        assert str(tmp_path) not in text and "Errno" not in text and "Permission denied" not in text
        assert exc.value.__suppress_context__ is True and exc.value.__cause__ is None  # `from None`: no chained detail
        verify(None, exc)
    else:
        token = control_mcp.load_token(data)
        if outcome == "same":
            assert token == TOKEN and f.read_text() == TOKEN + "\n"
        else:
            assert len(token) == 64 and int(token, 16) >= 0
            assert f.read_text() == token + "\n"
        assert stat.S_ISREG(os.lstat(f).st_mode)
        if outcome == "made":
            assert stat.S_IMODE(os.lstat(f).st_mode) == 0o600
        verify(token, None)
    if os.path.isdir(data):  # every row, success or refused: no temp file left behind
        assert [n for n in os.listdir(data) if n.startswith(".mcp.token.")] == []


def test_token_ok_never_accepts_an_empty_expected_token():
    for expected in ("", " ", "\n", "  \t"):
        for header in ("Bearer ", "Bearer  ", f"Bearer {expected}", "Bearer x", None, ""):
            assert not control_mcp.token_ok(header, expected)


# Fault injection over every OS entry point load_token uses. The keys are the call names as they appear in the source
# of load_token and _create_token_file. Each row makes ONE of them raise OSError(EACCES, <fake host path>) and expects
# the fixed RuntimeError: no path, no errno text, no chained context. The guard test below fails when the source
# calls anything that is neither in this table nor in PURE_CALLS, so a new OS call needs a row.

FAKE_PATH = "/fake/host/path/mcp.token"


def _eacces(*a, **kw):
    raise PermissionError(errno.EACCES, "Permission denied", FAKE_PATH)


def _under(data, path):
    return os.fspath(path).startswith(os.fspath(data))


def _patch_path_method(mp, data, name):
    real = getattr(Path, name)

    def wrapper(self, *a, **kw):
        if _under(data, self):
            _eacces()
        return real(self, *a, **kw)
    mp.setattr(Path, name, wrapper)


def _patch_os(mp, data, name):
    real = getattr(os, name)

    def wrapper(path, *a, **kw):
        if _under(data, path):
            _eacces()
        return real(path, *a, **kw)
    mp.setattr(os, name, wrapper)


def _fault_is_file(data, mp):
    _patch_path_method(mp, data, "is_file")


def _fault_read_start(data, mp):
    (data / "mcp.token").write_text(TOKEN + "\n")
    mp.setattr(control_mcp, "read_text_safe", _eacces)


def _fault_read_start_read_error(data, mp):
    (data / "mcp.token").write_text(TOKEN + "\n")

    def fail(*a, **kw):
        raise ReadError(f"{FAKE_PATH}: Errno 13 Permission denied")
    mp.setattr(control_mcp, "read_text_safe", fail)


def _fault_mkdir(data, mp):
    data.rmdir()
    _patch_path_method(mp, data, "mkdir")


def _fault_lstat(data, mp):
    _patch_os(mp, data, "lstat")


def _fault_unlink_existing(data, mp):
    (data / "mcp.token").write_text("")
    _patch_os(mp, data, "unlink")


def _fault_unlink_tmp(data, mp):
    _patch_os(mp, data, "unlink")  # the cleanup of the temp file in `finally`


def _fault_os_open(data, mp):
    _patch_os(mp, data, "open")


def _fault_fdopen(data, mp):
    real = os.fdopen

    def fail(fd, *a, **kw):
        os.close(fd)
        _eacces()
    mp.setattr(os, "fdopen", fail)
    assert real


def _fault_fchmod(data, mp):
    mp.setattr(os, "fchmod", _eacces)


def _fault_write(data, mp):
    real = os.fdopen

    class Out:
        def __init__(self, inner):
            self.inner = inner

        def __enter__(self):
            self.inner.__enter__()
            return self

        def __exit__(self, *a):
            return self.inner.__exit__(*a)

        def fileno(self):
            return self.inner.fileno()

        def write(self, *a):
            _eacces()
    mp.setattr(os, "fdopen", lambda *a, **kw: Out(real(*a, **kw)))


def _fault_link(data, mp):
    mp.setattr(os, "link", _eacces)


def _fault_eexist_read(data, mp):
    f = data / "mcp.token"
    real_link = os.link

    def rival(src, dst, *a, **kw):
        f.write_text(TOKEN + "\n")
        return real_link(src, dst, *a, **kw)
    mp.setattr(os, "link", rival)
    mp.setattr(control_mcp, "read_text_safe", _eacces)


# call name in the source -> list of (row id, setup, leftover temp file allowed)
FAULTS = {
    "f.is_file": [("is_file", _fault_is_file, False)],
    "read_text_safe": [("read-start", _fault_read_start, False),
                       ("read-start-read-error", _fault_read_start_read_error, False),
                       ("read-after-eexist", _fault_eexist_read, False)],
    "f.parent.mkdir": [("mkdir", _fault_mkdir, False)],
    "os.lstat": [("lstat", _fault_lstat, False)],
    "os.unlink": [("unlink-existing", _fault_unlink_existing, False), ("unlink-tmp", _fault_unlink_tmp, True)],
    "os.open": [("open", _fault_os_open, False)],
    "os.fdopen": [("fdopen", _fault_fdopen, False)],
    "os.fchmod": [("fchmod", _fault_fchmod, False)],
    "out.write": [("write", _fault_write, False)],
    "os.link": [("link", _fault_link, False)],
}
# calls with no OS access: allowed without a row
PURE_CALLS = {"os.environ.get", "?.strip", "Path", "stat.S_ISREG", "contextlib.suppress", "secrets.token_hex",
              "f.with_name", "out.fileno", "_create_token_file", "log.warning", "RuntimeError"}
# the only calls allowed in load_token outside its one try: they touch no file
OUTSIDE_TRY_CALLS = {"os.environ.get", "?.strip", "Path"}

FAULT_ROWS = [(call, row, setup, leftover) for call, rows in FAULTS.items() for row, setup, leftover in rows]


@pytest.mark.parametrize("call,row,setup,leftover", FAULT_ROWS, ids=[r[1] for r in FAULT_ROWS])
def test_load_token_maps_every_os_failure_to_the_fixed_message(call, row, setup, leftover, tmp_path, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    data = tmp_path / "data"
    data.mkdir()
    setup(data, monkeypatch)
    with pytest.raises(RuntimeError) as exc:
        control_mcp.load_token(data)
    text = str(exc.value) + repr(exc.value)
    assert "fake" not in text and "Errno" not in text and "Permission denied" not in text and str(tmp_path) not in text
    assert "13" not in text and "EACCES" not in text
    assert exc.value.__suppress_context__ is True and exc.value.__cause__ is None
    monkeypatch.undo()
    if not leftover and data.is_dir():
        assert [n for n in os.listdir(data) if n.startswith(".mcp.token.")] == []


def _dotted(n):
    if isinstance(n, ast.Name):
        return n.id
    if isinstance(n, ast.Attribute):
        base = _dotted(n.value)
        return f"{base or '?'}.{n.attr}"
    return None


def _call_names(fn, skip_try=False):
    """Names of every call in `fn`; with skip_try, only those outside every ast.Try node."""
    names = set()

    def walk(node):
        if skip_try and isinstance(node, ast.Try):
            return
        if isinstance(node, ast.Call):
            names.add(_dotted(node.func) or "?")
        for child in ast.iter_child_nodes(node):
            walk(child)

    walk(ast.parse(textwrap.dedent(inspect.getsource(fn))))
    return names


def test_every_call_in_load_token_has_a_fault_row_or_is_pure():
    calls = _call_names(control_mcp.load_token) | _call_names(control_mcp._create_token_file)
    unknown = sorted(calls - set(FAULTS) - PURE_CALLS)
    assert unknown == [], f"load_token calls something with no fault row: {unknown}"
    assert set(FAULTS) <= calls, "a fault row names a call that is no longer in the source"
    assert PURE_CALLS <= calls, f"PURE_CALLS names a call that is no longer in the source: {sorted(PURE_CALLS - calls)}"
    outside = _call_names(control_mcp.load_token, skip_try=True)
    assert outside <= OUTSIDE_TRY_CALLS, f"load_token calls outside its try: {sorted(outside - OUTSIDE_TRY_CALLS)}"


def test_tool_list(mc):
    _, m = mc
    names = {t["name"] for t in m.raw("tools/list").json()["result"]["tools"]}
    assert names == {"list_projects", "get_project", "create_project", "discovery_post", "add_sources",
                     "discovery_chat", "brief", "roadmap", "inbox", "decisions", "proposals", "list_approvals",
                     "get_approval", "draft_answer", "decide", "status", "queue", "usage", "list_runs", "run_log",
                     "stop_run", "resume_run", "kill_the_amps", "audit"}
    assert not any("can_decide" in n for n in names)  # only REST and the UI change that


# reads -------------------------------------------------------------------------------------------

def test_list_and_get_projects(mc):
    _, m = mc
    assert [p["id"] for p in m.ok("list_projects")["items"]] == ["demo"]
    p = m.ok("get_project", project_id="demo")
    assert p["name"] == "Demo" and p["mcp_can_decide"] == 0 and len(p["roles"]) == 16
    err, text = m.call("get_project", project_id="nope")
    assert err and "PROJECT_NOT_FOUND" in text


def test_get_project_gives_no_prompt_text(mc):
    f, m = mc
    planted = f"ROLE-MARK sk-FAKE0000000000 {Path.home()}/private"
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE role SET prompt = ? WHERE project_id = 'demo'", (planted,))
        c.execute("UPDATE agent SET prompt_additions = ? WHERE project_id = 'demo'", (planted,))
        c.commit()
    text = json.dumps(m.ok("get_project", project_id="demo"))
    for part in ("ROLE-MARK", "sk-FAKE0000000000", f"{Path.home()}/private"):
        assert part not in text, part


def test_read_calls_are_not_audited(mc):
    f, m = mc
    before = len(audit_of(f))
    m.ok("list_projects")
    m.ok("get_project", project_id="demo")
    m.ok("status")
    m.ok("status", project_id="demo")
    m.ok("queue")
    m.ok("usage")
    m.ok("list_runs", project_id="demo")
    m.ok("list_approvals", project_id="demo", status="open")
    m.ok("inbox", project_id="demo")
    m.ok("decisions", project_id="demo")
    m.ok("proposals", project_id="demo")
    m.ok("brief", project_id="demo")
    m.ok("roadmap", project_id="demo")
    m.ok("discovery_chat", project_id="demo")
    m.ok("audit", project_id="demo")
    assert len(audit_of(f)) == before and not audit_of(f, "mcp")


def test_status_shows_phase_and_next_step(mc):
    _, m = mc
    s = m.ok("status", project_id="demo")
    assert s["projects"][0]["phase"] == "discovery" and s["next"]["phase"] == "discovery"
    assert "cap" in s["queue"]


# writes ------------------------------------------------------------------------------------------

def test_what_a_program_posts_to_discovery_gets_no_persons_mark(mc, tmp_path):
    f, m = mc
    m.ok("create_project", name="Second", repo_path=str(tmp_path / "other"), create_repo=True,
         first_message="The PO wants a web page.")
    m.ok("discovery_post", project_id="demo", text="The PO wants a web page.")

    for pid in ("demo", "second"):
        with f.c.app.state.flow.conn() as c:
            lines = digest.build_digest(c, pid).splitlines()
        assert any(x.startswith('- (sender not confirmed) "The PO wants a web page." (at ') for x in lines)
        assert not any(PERSON_MARK in line for line in lines)


def test_create_project_through_mcp(mc, tmp_path):
    f, m = mc
    repo = tmp_path / "newrepo"
    p = m.ok("create_project", name="Second", repo_path=str(repo), create_repo=True, project_type=None)
    assert p["id"] == "second" and (repo / ".moshpit").is_dir()
    assert {x["id"] for x in m.ok("list_projects")["items"]} == {"demo", "second"}
    e = tool_rows(f.c.get("/v1/projects/second/audit").json()["items"])
    assert [x["action"] for x in e] == ["mcp create_project"]
    assert e[0]["actor_id"] == "orchestrator" and e[0]["detail"]["args"]["name"] == "Second"
    err, text = m.call("create_project", name="Second", repo_path=str(repo))
    assert err and "PROJECT_EXISTS" in text


def test_discovery_post_starts_the_analyst_and_is_audited(mc):
    f, m = mc
    out = m.ok("discovery_post", project_id="demo", text="A tiny add function.", to="analyst")
    assert out["started"] == ["analyst"]
    f.until(lambda: any(role == "analyst" for role, _ in f.script.calls), "analyst got the message")
    chat = m.ok("discovery_chat", project_id="demo")
    assert any(i.get("text") == "A tiny add function." for i in chat["items"])
    e = tool_rows(audit_of(f, "mcp"))
    assert [x["action"] for x in e] == ["mcp discovery_post"]
    assert e[0]["actor_id"] == "orchestrator" and e[0]["detail"]["args"] == {"text": "A tiny add function.", "to": "analyst"}


def test_add_sources_whose_fetcher_cannot_start_keeps_links_and_texts(mc, tmp_path):
    f, m = mc
    conn = db.connect(tmp_path / "db" / "api.db")
    conn.execute("UPDATE agent SET def_status = 'retired' WHERE role_id = 'fetcher'")
    conn.commit()
    conn.close()
    out = m.ok("add_sources", project_id="demo", links_text="https://example.com/a", text_sources=["a note"])
    assert out["links"]["fetch"] is None and "no active agent with role 'fetcher'" in out["links"]["fetch_error"]
    assert len(out["texts"]) == 1
    assert [e["action"] for e in tool_rows(audit_of(f, "mcp"))] == ["mcp add_sources"]


def test_add_sources_text_and_links_without_fetch(mc):
    f, m = mc
    out = m.ok("add_sources", project_id="demo", links_text="https://example.com/a\nhttps://example.com/b",
               text_sources=["Some notes from the customer."], fetch=False)
    assert len(out["links"]["added"]) == 2 and out["links"]["fetch"] is None
    assert out["texts"][0]["status"] == "fetched"
    assert len(f.get("/discovery/sources").json()["items"]) == 3
    err, _ = m.call("add_sources", project_id="demo")
    assert err
    assert [e["action"] for e in tool_rows(audit_of(f, "mcp"))] == ["mcp add_sources"]


def test_long_text_is_cut_in_the_audit(mc):
    f, m = mc
    m.ok("add_sources", project_id="demo", text_sources=["x" * 5000])
    args = tool_rows(audit_of(f, "mcp"))[0]["detail"]["args"]
    assert len(args["text_sources"][0]) < 400 and "5000 chars" in args["text_sources"][0]


def test_caller_name_default_and_limit(mc):
    f, m = mc
    m.caller = ""
    m.ok("add_sources", project_id="demo", text_sources=["one"])
    m.caller = "n" * 200
    m.ok("add_sources", project_id="demo", text_sources=["two"])
    ids = [e["actor_id"] for e in tool_rows(audit_of(f, "mcp"))]
    assert ids == ["n" * 80, "mcp"]


# approvals ---------------------------------------------------------------------------------------

def test_decide_is_refused_by_default_on_human_gates_and_po_questions(mc):
    f, m = mc
    merge = raise_human_gate(f)
    q = raise_human_gate(f, "question", {"blocking": True, "question": "Which colour?"})
    lead = open_gate(f.c.app, gate="spec", title="A spec", action="x")
    for a, outcome in ((merge, "approve"), (q, "answer"), (lead, "approve")):
        err, text = m.call("decide", project_id="demo", approval_id=a["id"], outcome=outcome, reason="looks fine",
                           answer="Blue" if outcome == "answer" else None)
        assert err and "MCP_DECIDE_OFF" in text
        assert f.get(f"/approvals/{a['id']}").json()["status"] == "open"
    refused = [e for e in audit_of(f, "mcp") if e["action"] == "refused mcp decide"]
    assert len(refused) == 3 and refused[0]["actor_id"] == "orchestrator" and refused[0]["detail"]["gate"] in ("merge", "question", "spec")


def test_decide_works_when_a_human_turned_it_on(mc):
    f, m = mc
    a = raise_human_gate(f)
    assert f.get("/mcp-can-decide").json() == {"mcp_can_decide": False}
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    assert m.ok("get_project", project_id="demo")["mcp_can_decide"] == 1
    err, text = m.call("decide", project_id="demo", approval_id=a["id"], outcome="approve", reason="  ")
    assert err and "REASON_REQUIRED" in text
    assert f.get(f"/approvals/{a['id']}").json()["status"] == "open"
    done = m.ok("decide", project_id="demo", approval_id=a["id"], outcome="approve", reason="Checked the diff.",
                note="ok")
    assert done["status"] == "approved" and done["decider_kind"] == "mcp" and done["decided_by"] == "orchestrator"
    e = [x for x in audit_of(f, "mcp") if x["action"] == "approved approval"]
    assert len(e) == 1 and e[0]["actor_id"] == "orchestrator"
    assert e[0]["detail"] == {"decider_kind": "mcp", "note": "ok", "reason": "Checked the diff."}
    e = [x for x in audit_of(f, "mcp") if x["action"] == "mcp decide"]
    assert e[0]["detail"]["args"]["reason"] == "Checked the diff."
    # a human can still overturn it
    f.ok(f.post(f"/approvals/{a['id']}/reverse", {"note": "no"}))


def test_decide_reports_an_unreadable_accepted_file_in_the_reply_and_phases_on(mc):
    f, m = mc
    f.sign_discovery()

    async def designer(client, text, tools):
        await tools.design_write("home", MOCKUP, None)

    f.script.on["designer"] = designer
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: f.get("/design").json()["versions"][0]["screens"], "v1")
    a = f.ok(f.post("/design/approve", {"version": 1}), 201)["approval"]
    (f.repo / ".moshpit/design/accepted").mkdir()  # a directory where the file should be
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    done = m.ok("decide", project_id="demo", approval_id=a["id"], outcome="approve", reason="Checked the design.",
                note="Go with the blue header.")
    assert done["status"] == "approved" and done["decider_kind"] == "mcp"
    assert "accepted cannot be read" in done["effects"]["accepted_error"]
    assert done["effects"]["decision"] and str(f.repo) not in json.dumps(done)
    assert f.phase()["build"] == "active"


def test_decide_answers_a_po_question_when_allowed(mc):
    f, m = mc
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    q = raise_human_gate(f, "question", {"blocking": False, "question": "Which colour?", "kind": "what"})
    done = m.ok("decide", project_id="demo", approval_id=q["id"], outcome="answer", answer="Blue", reason="Brand colour")
    assert done["status"] == "answered" and done["answer"] == "Blue"


def test_turning_it_off_again_and_the_setting_is_audited_as_human(mc):
    f, m = mc
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": False}))
    a = raise_human_gate(f)
    err, text = m.call("decide", project_id="demo", approval_id=a["id"], outcome="approve", reason="x")
    assert err and "MCP_DECIDE_OFF" in text
    e = [x for x in audit_of(f) if x["action"] == "changed mcp_can_decide"]
    assert len(e) == 2 and {x["actor_type"] for x in e} == {"human"}


def test_draft_answer_leaves_the_approval_open(mc):
    f, m = mc
    q = raise_human_gate(f, "question", {"blocking": True, "question": "Which colour?"})
    out = m.ok("draft_answer", project_id="demo", approval_id=q["id"], text="I suggest blue.")
    assert out["status"] == "open" and out["draft_answer"]["text"] == "I suggest blue."
    assert out["draft_answer"]["by"] == "orchestrator"
    got = f.get(f"/approvals/{q['id']}").json()  # the UI reads the same field
    assert got["status"] == "open" and got["answer"] is None and got["draft_answer"]["text"] == "I suggest blue."
    assert m.ok("get_approval", project_id="demo", approval_id=q["id"])["draft_answer"]["text"] == "I suggest blue."
    assert [a["id"] for a in m.ok("list_approvals", project_id="demo", status="open")["items"]] == [q["id"]]
    assert [e["action"] for e in audit_of(f, "mcp")] == ["mcp draft_answer"]
    m.ok("draft_answer", project_id="demo", approval_id=q["id"], text="Better: green.")  # the last draft wins
    assert f.get(f"/approvals/{q['id']}").json()["draft_answer"]["text"] == "Better: green."
    f.ok(f.decide(q["id"], "answer", answer="Red"))
    err, text = m.call("draft_answer", project_id="demo", approval_id=q["id"], text="late")
    assert err and "APPROVAL_NOT_OPEN" in text


def test_list_approvals_filters(mc):
    f, m = mc
    a = raise_human_gate(f)
    q = raise_human_gate(f, "question", {"blocking": False})
    assert {x["id"] for x in m.ok("list_approvals", project_id="demo")["items"]} == {a["id"], q["id"]}
    assert [x["id"] for x in m.ok("list_approvals", project_id="demo", inbox_only=True)["items"]] == [q["id"]]
    assert [x["id"] for x in m.ok("inbox", project_id="demo")["questions"]] == [q["id"]]
    f.ok(f.decide(a["id"]))
    assert [x["id"] for x in m.ok("list_approvals", project_id="demo", status="approved")["items"]] == [a["id"]]


# runs --------------------------------------------------------------------------------------------

def test_runs_log_stop_and_kill(mc):
    f, m = mc
    m.ok("discovery_post", project_id="demo", text="go", to="analyst")
    f.until(lambda: f.get("/runs").json()["items"], "a run")
    rid = f.get("/runs").json()["items"][0]["id"]
    log = m.ok("run_log", project_id="demo", run_id=rid, limit=1)
    assert log["id"] == rid and len(log["events"]) <= 1
    assert [r["id"] for r in m.ok("list_runs", project_id="demo")["items"]] == [rid]
    out = m.ok("kill_the_amps")
    assert set(out) == {"stopped", "dropped_from_queue"}
    with f.c.app.state.flow.conn() as c:
        rows = c.execute("SELECT project_id, actor_id FROM audit_event WHERE action = 'mcp kill_the_amps'").fetchall()
    assert {r["project_id"] for r in rows} >= {None} and {r["actor_id"] for r in rows} == {"orchestrator"}
    err, text = m.call("stop_run", project_id="demo", run_id="R-999")
    assert err and "RUN_NOT_ACTIVE" in text


def test_run_log_leaves_out_the_call_records_before_it_cuts_to_the_limit(mc):
    f, m = mc
    m.ok("discovery_post", project_id="demo", text="go", to="analyst")
    f.until(lambda: f.get("/runs").json()["items"], "a run")
    rid = f.get("/runs").json()["items"][0]["id"]
    m.ok("kill_the_amps")
    f.until(lambda: f.get(f"/runs/{rid}").json()["status"] != "running", "the run ended")
    seen = m.ok("run_log", project_id="demo", run_id=rid, limit=1000)["next_after_seq"]
    with f.c.app.state.flow.conn() as c:
        for event in ("call_usage", "call_usage", "status"):
            append_run_event(c, None, "demo", rid, "system", {"event": event})
    log = m.ok("run_log", project_id="demo", run_id=rid, after_seq=seen, limit=1)
    assert [e["payload"]["event"] for e in log["events"]] == ["status"]
    assert log["next_after_seq"] == log["events"][0]["seq"]


@pytest.mark.parametrize("after_seq", [pytest.param(2**63, id="past-int64"),
                                       pytest.param(99999999999999999999, id="far-past"),
                                       pytest.param(-1, id="negative"),
                                       pytest.param(-(2**63) - 1, id="below-int64")])
def test_run_log_tool_refuses_an_after_seq_sqlite_cannot_bind(mc, after_seq):
    """`after_seq` is a run_event seq and sqlite binds an int as int64: one past either edge raises OverflowError and the
    call dies with an internal error. Below zero there is no such seq, and the whole log would come back to a request
    that named one. Both ends are refused first, with the code the run route answers with and a line that names the
    field and the range."""
    f, m = mc
    m.ok("discovery_post", project_id="demo", text="go", to="analyst")
    f.until(lambda: f.get("/runs").json()["items"], "a run")
    rid = f.get("/runs").json()["items"][0]["id"]
    err, text = m.call("run_log", project_id="demo", run_id=rid, after_seq=after_seq)
    assert err, "the tool answered instead of refusing"
    assert "VALIDATION_ERROR" in text, text
    assert "after_seq must be between 0 and 9223372036854775807" in text, text


def test_audit_tool_reads_the_log(mc):
    f, m = mc
    m.ok("add_sources", project_id="demo", text_sources=["one"])
    items = m.ok("audit", project_id="demo", limit=5)["items"]
    assert items[0]["action"] == "mcp add_sources" and items[0]["actor_type"] == "mcp"


@pytest.mark.parametrize("cursor", [pytest.param(2**63, id="past-int64"), pytest.param(-1, id="negative")])
def test_audit_tool_refuses_a_cursor_sqlite_cannot_bind(mc, cursor):
    """The cursor is an audit row id and sqlite binds an int as int64: one past that edge raises OverflowError and the
    call dies with an internal error, a negative one is taken and silently answers with an empty page. Both are
    refused instead, with the code the REST route uses and a line that names the field and the range."""
    f, m = mc
    err, text = m.call("audit", project_id="demo", cursor=cursor)
    assert err, "the tool answered instead of refusing"
    assert "VALIDATION_ERROR" in text, text
    assert "cursor must be between 0 and 9223372036854775807" in text, text


def test_audit_tool_cursor_at_the_int64_edge_still_reads(mc):
    """The control for the bound above: the largest cursor sqlite can hold is a good request and, newest first, gives
    the same page as no cursor at all."""
    f, m = mc
    m.ok("add_sources", project_id="demo", text_sources=["one"])
    assert m.ok("audit", project_id="demo", cursor=2**63 - 1) == m.ok("audit", project_id="demo")
