"""The safe file-read helper: one error shape for every unreadable file, with no path and no content in the text."""

import fcntl
import os
import socket
import subprocess
import threading
from pathlib import Path

import pytest

from moshpit.safe_read import FileTooLarge, ReadError, open_safe, read_bytes_safe, read_text_safe

ROOT = Path(__file__).resolve().parent.parent


def test_a_normal_file_is_read_as_is(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("héllo\nworld\n", encoding="utf-8")
    assert read_text_safe(f) == "héllo\nworld\n"
    assert read_text_safe(str(f)) == "héllo\nworld\n"


def test_missing_file_gives_the_default_or_an_error(tmp_path):
    f = tmp_path / "gone.txt"
    assert read_text_safe(f, default="") == ""
    assert read_text_safe(f, default=None) is None
    with pytest.raises(ReadError) as e:
        read_text_safe(f)
    assert str(e.value) == "gone.txt cannot be read: FileNotFoundError: No such file or directory"


def test_a_directory_is_an_error_even_with_a_default(tmp_path):
    d = tmp_path / "folder.md"
    d.mkdir()
    with pytest.raises(ReadError) as e:
        read_text_safe(d, default="")
    assert "IsADirectoryError: Is a directory" in str(e.value)
    assert str(tmp_path) not in str(e.value)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
def test_an_unreadable_file_is_an_error_without_the_path(tmp_path):
    f = tmp_path / "locked.txt"
    f.write_text("secret-token-123")
    f.chmod(0)
    with pytest.raises(ReadError) as e:
        read_text_safe(f, default="")
    assert "PermissionError: Permission denied" in str(e.value)
    assert str(tmp_path) not in str(e.value)
    assert "secret-token-123" not in str(e.value)


def test_non_utf8_is_an_error_without_a_snippet(tmp_path):
    f = tmp_path / "bad.txt"
    f.write_bytes(b"password=hunter2 \xff\xfe more")
    with pytest.raises(ReadError) as e:
        read_text_safe(f, default="")
    msg = str(e.value)
    assert msg == "bad.txt cannot be read: UnicodeDecodeError: invalid start byte"
    assert "hunter2" not in msg and str(tmp_path) not in msg


def test_errors_replace_reads_non_utf8(tmp_path):
    f = tmp_path / "bad.log"
    f.write_bytes(b"ok \xff end")
    assert read_text_safe(f, errors="replace") == "ok \ufffd end"


def test_max_bytes_caps_the_size(tmp_path):
    f = tmp_path / "big.txt"
    f.write_text("x" * 100)
    assert read_text_safe(f, max_bytes=100) == "x" * 100
    with pytest.raises(ReadError) as e:
        read_text_safe(f, max_bytes=99)
    assert str(e.value) == "big.txt cannot be read: FileTooLarge: more than 99 bytes"


def test_the_error_is_a_value_error(tmp_path):
    # callers that already catch ValueError for "not UTF-8" keep working
    assert issubclass(ReadError, ValueError)


def test_a_package_resource_can_be_read():
    from importlib import resources
    assert "CREATE TABLE" in read_text_safe(resources.files("moshpit").joinpath("schema.sql"))


# a file an agent replaced with a FIFO, a socket or a device must never block a read ----------------------

def _call_within(seconds, fn, *args, **kw):
    """Run fn in a daemon thread. Returns ("ok", value) or ("err", exception); a call still running after
    `seconds` fails the test, so a hang never hangs pytest."""
    box: list = []

    def run():
        try:
            box.append(("ok", fn(*args, **kw)))
        except BaseException as e:  # noqa: BLE001 - the test reports whatever came out
            box.append(("err", e))

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        pytest.fail(f"{getattr(fn, '__name__', fn)} blocked for more than {seconds}s")
    return box[0]


@pytest.fixture
def fifo(tmp_path):
    p = tmp_path / "report.md"
    os.mkfifo(p)
    yield p
    try:  # free a reader that a failing test left blocked in open()
        os.close(os.open(p, os.O_RDWR | os.O_NONBLOCK))
    except OSError:
        pass


def _read_bytes(p, **kw):
    with open_safe(p) as f:
        return f.read(1 << 20)  # never an unbounded read in a test: /dev/zero would fill memory


READERS = [read_text_safe, read_bytes_safe, _read_bytes]
IDS = ["read_text_safe", "read_bytes_safe", "open_safe"]


@pytest.mark.parametrize("reader", READERS, ids=IDS)
def test_a_fifo_is_refused_at_once(reader, fifo):
    kind, val = _call_within(1, reader, fifo)
    assert kind == "err" and isinstance(val, ReadError)
    assert str(val) == "report.md cannot be read: NotARegularFile: not a regular file"


@pytest.mark.parametrize("reader", READERS, ids=IDS)
def test_a_fifo_is_refused_even_with_a_default_and_a_writer_attached(reader, fifo):
    fd = os.open(fifo, os.O_RDWR)  # a writer that never writes: a blocking read would wait for ever
    try:
        kind, val = _call_within(1, reader, fifo) if reader is not read_text_safe else _call_within(
            1, read_text_safe, fifo, default="")
    finally:
        os.close(fd)
    assert kind == "err" and isinstance(val, ReadError)


@pytest.mark.parametrize("reader", READERS, ids=IDS)
def test_a_symlink_is_refused(reader, tmp_path):
    real = tmp_path / "real.txt"
    real.write_text("secret")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    kind, val = _call_within(1, reader, link)
    assert kind == "err" and isinstance(val, ReadError)
    assert "secret" not in str(val) and str(tmp_path) not in str(val)


@pytest.mark.parametrize("reader", READERS, ids=IDS)
def test_a_symlink_to_a_fifo_is_refused_at_once(reader, fifo, tmp_path):
    link = tmp_path / "link.md"
    link.symlink_to(fifo)
    kind, val = _call_within(1, reader, link)
    assert kind == "err" and isinstance(val, ReadError)


@pytest.mark.parametrize("reader", READERS, ids=IDS)
def test_a_socket_is_refused(reader, tmp_path):
    p = tmp_path / "s.sock"
    s = socket.socket(socket.AF_UNIX)
    try:
        s.bind(str(p))
        kind, val = _call_within(1, reader, p)
    finally:
        s.close()
    assert kind == "err" and isinstance(val, ReadError)


@pytest.mark.parametrize("reader", READERS, ids=IDS)
@pytest.mark.parametrize("dev", ["/dev/null", "/dev/zero", "/dev/urandom"])
def test_a_device_node_is_refused(reader, dev):
    if not os.path.exists(dev):
        pytest.skip(f"{dev} is missing")
    kind, val = _call_within(1, reader, Path(dev))
    assert kind == "err" and isinstance(val, ReadError)


@pytest.mark.parametrize("reader", READERS, ids=IDS)
def test_a_regular_file_still_reads(reader, tmp_path):
    f = tmp_path / "a.txt"
    f.write_bytes(b"hello\nworld\n")
    kind, val = _call_within(1, reader, f)
    assert kind == "ok"
    assert val in ("hello\nworld\n", b"hello\nworld\n")


def test_open_safe_does_not_leave_the_file_non_blocking(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x")
    with open_safe(f) as h:
        assert os.get_blocking(h.fileno())
        assert fcntl.fcntl(h.fileno(), fcntl.F_GETFD) & fcntl.FD_CLOEXEC


def test_the_size_cap_holds_for_the_bytes_reader(tmp_path):
    f = tmp_path / "big.bin"
    f.write_bytes(b"x" * 100)
    assert read_bytes_safe(f, max_bytes=100) == b"x" * 100
    with pytest.raises(FileTooLarge) as e:
        read_bytes_safe(f, max_bytes=99)
    assert str(e.value) == "big.bin cannot be read: FileTooLarge: more than 99 bytes"


def test_a_missing_file_is_still_the_only_case_for_the_default(tmp_path):
    assert read_text_safe(tmp_path / "none", default="d") == "d"
    assert read_bytes_safe(tmp_path / "none", default=b"d") == b"d"


# the script that keeps bare read_text calls out of src/ -------------------------------------------------

def _check(tree: Path) -> subprocess.CompletedProcess:
    return subprocess.run([str(ROOT / "scripts" / "check-safe-reads.sh"), str(tree)],
                          capture_output=True, text=True)


def _tree(tmp_path, files: dict[str, str], allow: str = "") -> Path:
    for rel, text in files.items():
        p = tmp_path / "src" / "moshpit" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "safe-reads-allowlist.txt").write_text(allow)
    return tmp_path


def test_script_passes_a_clean_tree(tmp_path):
    t = _tree(tmp_path, {"a.py": "x = read_text_safe(p)\n"})
    assert _check(t).returncode == 0


def test_script_fails_on_a_bare_read_text(tmp_path):
    t = _tree(tmp_path, {"a.py": "x = p.read_text()\n", "sub/b.py": "y = (a / 'b').read_text(errors='replace')\n"})
    r = _check(t)
    assert r.returncode == 1
    assert "a.py:1" in r.stdout and "b.py:1" in r.stdout


@pytest.mark.parametrize("code", [
    "x = p.read_text ()\n",
    "x = p.read_text(\n)\n",
    "x = (p\n     .read_text\n     ())\n",
    "x = p.read_bytes().decode()\n",
    "x = p.read_bytes().decode('utf-8')\n",
    "x = p.read_bytes(\n).decode(\n)\n",
])
def test_script_catches_the_spacing_and_bytes_variants(tmp_path, code):
    r = _check(_tree(tmp_path, {"a.py": code}))
    assert r.returncode == 1 and "a.py" in r.stdout


def test_script_ignores_comments_and_strings(tmp_path):
    t = _tree(tmp_path, {"a.py": '"""Use read_safe, not .read_text(."""\n# p.read_text() is banned\n'
                                 'x = "a.read_text()"  # .read_bytes().decode()\nb = "p.read_bytes()"\n'})
    assert _check(t).returncode == 0


@pytest.mark.parametrize("code", [
    "b = p.read_bytes()\n",
    "with open(p) as f:\n    pass\n",
    "with open(p, 'rb') as f:\n    pass\n",
    "with open(p, errors='replace') as f:\n    pass\n",
    "with p.open() as f:\n    pass\n",
    "with p.open('rb') as f:\n    pass\n",
    "d = json.load(open(p))\n",
    "d = yaml.safe_load(open(p))\n",
    "fd = os.open(p, os.O_RDONLY)\n",
    "fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)\n",
    "shutil.copyfile(a, b)\n",
    "shutil.copy2(a, b)\n",
    "shutil.copytree(a, b)\n",
])
def test_script_catches_any_plain_read_of_a_path(tmp_path, code):
    r = _check(_tree(tmp_path, {"a.py": code}))
    assert r.returncode == 1 and "a.py:" in r.stdout


@pytest.mark.parametrize("code", [
    "with p.open('wb') as f:\n    pass\n",
    "with open(p, 'w') as f:\n    pass\n",
    "with open(p, mode='a') as f:\n    pass\n",
    "fd = os.open(p, os.O_WRONLY | os.O_CREAT)\n",
    "fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\n",
    "x = read_bytes_safe(p)\n",
    "with open_safe(p) as f:\n    pass\n",
    "with os.fdopen(fd, 'rb') as f:\n    pass\n",
    "s = urlopen(u)\n",
])
def test_script_allows_writes_and_the_safe_forms(tmp_path, code):
    assert _check(_tree(tmp_path, {"a.py": code})).returncode == 0


@pytest.mark.parametrize("code", [
    "async def f():\n    return read_text_safe(p)\n",
    "async def f():\n    return read_bytes_safe(p)\n",
    "async def f():\n    with open_safe(p) as h:\n        return h.read()\n",
    "async def f():\n    def g():\n        return 1\n    return read_text_safe(p)\n",
    "class A:\n    async def f(self):\n        return yaml.safe_load(read_text_safe(p))\n",
    "async def f():\n    return await asyncio.to_thread(lambda: 1) or read_text_safe(p)\n",
])
def test_script_catches_a_safe_read_on_the_event_loop(tmp_path, code):
    r = _check(_tree(tmp_path, {"a.py": code}))
    assert r.returncode == 1 and "a.py:" in r.stdout and "event loop" in r.stdout


@pytest.mark.parametrize("code", [
    "async def f():\n    return await asyncio.to_thread(read_text_safe, p)\n",
    "async def f():\n    return await run_in_threadpool(read_bytes_safe, p, max_bytes=5)\n",
    "async def f():\n    return await asyncio.to_thread(lambda: read_text_safe(p))\n",
    "def f():\n    return read_text_safe(p)\n",
    "async def f():\n    def g():\n        return read_text_safe(p)\n    return await asyncio.to_thread(g)\n",
])
def test_script_allows_a_safe_read_in_a_thread_or_a_sync_function(tmp_path, code):
    assert _check(_tree(tmp_path, {"a.py": code})).returncode == 0


def test_the_allowlist_covers_the_new_rules_too(tmp_path):
    t = _tree(tmp_path, {"x.py": "with open(p) as f:\n    pass\n"}, allow="src/moshpit/x.py: reads its own log\n")
    assert _check(t).returncode == 0


def test_script_skips_only_the_real_helper_file(tmp_path):
    t = _tree(tmp_path, {"safe_read.py": "t = p.read_text()\n", "sub/safe_read.py": "t = p.read_text()\n"})
    r = _check(t)
    assert r.returncode == 1 and "sub/safe_read.py" in r.stdout and "moshpit/safe_read.py:" not in r.stdout


def test_script_skips_the_helper_and_allowlisted_files(tmp_path):
    t = _tree(tmp_path, {"safe_read.py": "t = p.read_text()\n", "x.py": "t = p.read_text()\n", "y.py": "t = p.read_text()\n"},
              allow="# comment\nsrc/moshpit/x.py: other change in flight\n")
    r = _check(t)
    assert r.returncode == 1
    assert "y.py" in r.stdout and "x.py" not in r.stdout and "safe_read.py" not in r.stdout


def test_script_rejects_an_allowlist_line_without_a_reason(tmp_path):
    t = _tree(tmp_path, {"x.py": "t = p.read_text()\n"}, allow="src/moshpit/x.py\n")
    assert _check(t).returncode == 2


def test_script_passes_on_this_repo():
    assert _check(ROOT).returncode == 0


# call sites that used to crash on an unreadable or non-UTF-8 file ---------------------------------------------

BAD = b"api_key: hunter2 \xff\xfe"


def _clean(texts, tmp_path):
    joined = " ".join(texts)
    assert str(tmp_path) not in joined and "hunter2" not in joined


def test_loader_reports_a_non_utf8_definition_file_as_a_problem(repo):
    from moshpit.loader import LoadError, load_definition
    from moshpit.template import write_template
    write_template(repo, "demo", commit=False)
    folder = repo / ".moshpit"
    (folder / "project.yaml").write_bytes(BAD)
    (folder / "roles" / "qa.md").write_bytes(BAD)
    (folder / "rules").mkdir(exist_ok=True)
    (folder / "rules" / "style.md").write_bytes(BAD)
    with pytest.raises(LoadError) as e:
        load_definition(repo)
    assert "project.yaml cannot be read: UnicodeDecodeError: invalid start byte" in e.value.problems
    assert "roles/qa.md cannot be read: UnicodeDecodeError: invalid start byte" in e.value.problems
    assert "rules/style.md cannot be read: UnicodeDecodeError: invalid start byte" in e.value.problems
    _clean(e.value.problems, repo)


def test_advisor_roadmap_that_cannot_be_read_counts_as_empty(tmp_path):
    from moshpit.flow import advisor
    (tmp_path / ".moshpit").mkdir()
    (tmp_path / ".moshpit" / "roadmap.yaml").write_bytes(BAD)
    assert advisor._roadmap(tmp_path) == []


def test_a_source_that_cannot_be_read_is_a_clean_422_and_does_not_hide_the_others(tmp_path):
    from moshpit.flow import sources
    from moshpit.gates.errors import GateError
    d = sources.sdir(tmp_path)
    d.mkdir(parents=True)
    (d / "S-001.md").write_bytes(BAD)
    (d / "S-002.md").write_text("---\nid: S-002\nkind: text\n---\nbody\n")
    with pytest.raises(GateError) as e:
        sources.read(tmp_path, "S-001")
    assert e.value.status == 422 and e.value.code == "SOURCE_UNREADABLE"
    _clean([e.value.message], tmp_path)
    assert [s["id"] for s in sources.list_sources(tmp_path)] == ["S-002"]


def test_decisions_that_cannot_be_read_raise_a_clean_error_and_find_answer_treats_them_as_none(tmp_path):
    from moshpit.flow import po
    f = po.path(tmp_path)
    f.parent.mkdir(parents=True)
    f.write_bytes(BAD)
    with pytest.raises(ReadError) as e:
        po.list_decisions(tmp_path)
    _clean([str(e.value)], tmp_path)
    assert po.find_answer(tmp_path, "any question") is None


def test_a_discovery_document_that_cannot_be_read_raises_a_clean_error(tmp_path):
    from moshpit.flow import discovery
    d = discovery.ddir(tmp_path)
    d.mkdir(parents=True)
    (d / "brief.md").write_bytes(BAD)
    with pytest.raises(ReadError) as e:
        discovery.read_sections(tmp_path, "brief")
    _clean([str(e.value)], tmp_path)


def test_a_broken_mcp_token_file_raises_a_clean_error(tmp_path, monkeypatch):
    from moshpit import control_mcp
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    (tmp_path / "mcp.token").write_bytes(BAD)
    with pytest.raises(ReadError) as e:
        control_mcp.load_token(tmp_path)
    _clean([str(e.value)], tmp_path)


def test_the_converted_log_tail_is_still_empty_for_an_unreadable_path(tmp_path):
    """A regression guard for the converted `_tail`, not a bug fix: the old OSError catch gave "" here too."""
    from moshpit.flow import mobilecheck
    assert mobilecheck._tail(tmp_path) == ""


def test_crlf_and_lone_cr_are_read_as_newlines(tmp_path):
    f = tmp_path / "a.txt"
    f.write_bytes(b"a\r\nb\rc\n")
    assert read_text_safe(f) == "a\nb\nc\n" == f.read_text()


def test_a_crlf_source_is_still_listed(tmp_path):
    from moshpit.flow import sources
    d = sources.sdir(tmp_path)
    d.mkdir(parents=True)
    (d / "S-001.md").write_bytes(b"---\r\nid: S-001\r\nkind: text\r\n---\r\nbody\r\n")
    assert [s["id"] for s in sources.list_sources(tmp_path)] == ["S-001"]


def test_a_prompt_context_file_that_cannot_be_read_falls_back(tmp_path):
    from moshpit.flow.service import _context_text
    f = tmp_path / "roadmap.yaml"
    f.write_bytes(BAD)
    assert _context_text(f, "(roadmap unreadable)") == "(roadmap unreadable)"
    f.write_text("ok")
    assert _context_text(f, "x") == "ok"


def test_the_worktree_exclude_file_that_cannot_be_read_raises_a_clean_error(repo):
    from moshpit.worktree import WorktreeManager
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_bytes(BAD)
    mgr = WorktreeManager(repo, repo / ".wt")
    with pytest.raises(ReadError) as e:
        mgr._exclude_root()
    _clean([str(e.value)], repo)


def test_the_accepted_design_file_that_cannot_be_read_raises_a_clean_error(conn, repo):
    from moshpit import db
    from moshpit.flow import design
    from moshpit.gates.errors import GateError
    from moshpit.sync import sync_project
    from moshpit.template import write_template
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    conn.execute("INSERT INTO design_version (project_id, version, accepted, created_at) VALUES ('demo', 2, 1, ?)",
                 (db.now(),))
    conn.commit()
    d = design.design_dir(repo)
    d.mkdir(parents=True)
    (d / "accepted").write_bytes(BAD)
    with pytest.raises(GateError) as e:
        design.write_accepted(conn, {"id": "demo", "repo_path": str(repo)})
    assert e.value.status == 422 and e.value.code == "ACCEPTED_UNREADABLE"
    assert "accepted cannot be read" in e.value.message
    _clean([e.value.message], repo)
    (d / "accepted").unlink()
    (d / "accepted").mkdir()
    with pytest.raises(GateError) as e:
        design.write_accepted(conn, {"id": "demo", "repo_path": str(repo)})
    assert e.value.code == "ACCEPTED_UNREADABLE" and "IsADirectoryError" in e.value.message


# call sites that read a file an agent may have replaced ----------------------------------------------------

def test_a_transcript_that_is_a_fifo_is_refused_at_once(fifo):
    from moshpit.runs import transcript
    kind, val = _call_within(1, transcript.summarize, fifo)
    assert kind == "err" and isinstance(val, ReadError)


def test_a_normal_transcript_is_still_summarised(tmp_path):
    from moshpit.runs import transcript
    f = tmp_path / "s.jsonl"
    f.write_text('{"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 3, "output_tokens": 4}}}\n'
                 "not json\n")
    assert _call_within(1, transcript.summarize, f)[1].tokens_out == 4


def test_a_design_version_copy_leaves_out_links_and_special_files(tmp_path):
    from moshpit.flow import design
    src, dst = tmp_path / "v1", tmp_path / "v2"
    src.mkdir()
    (src / "a.html").write_text("<p>ok</p>")
    (src / "sub").mkdir()
    (src / "sub" / "b.png").write_bytes(b"png")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (src / "link.html").symlink_to(outside)
    os.mkfifo(src / "pipe.html")
    kind, val = _call_within(2, design.copy_version, src, dst)
    assert kind == "ok", val
    assert sorted(p.relative_to(dst).as_posix() for p in dst.rglob("*")) == ["a.html", "sub", "sub/b.png"]
    assert (dst / "a.html").read_text() == "<p>ok</p>"


def test_a_snapshot_of_a_fifo_gives_none_or_an_error_at_once(fifo):
    from moshpit.flow import gitio
    kind, val = _call_within(1, gitio.snapshot, fifo.parent, fifo.name)
    assert kind == "err" or val is None


def test_a_snapshot_that_is_swapped_for_a_fifo_after_the_check_is_refused(fifo, monkeypatch):
    """is_file() said yes, then the agent swapped the file: the read itself must not block."""
    from moshpit.flow import gitio
    monkeypatch.setattr(Path, "is_file", lambda self: True)
    kind, val = _call_within(1, gitio.snapshot, fifo.parent, fifo.name)
    assert kind == "err" and isinstance(val, (ReadError, OSError))
