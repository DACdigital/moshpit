"""The safe file-read helper: one error shape for every unreadable file, with no path and no content in the text."""

import ctypes
import fcntl
import multiprocessing
import os
import resource
import select
import signal
import socket
import stat
import subprocess
import sys
import termios
import threading
from pathlib import Path

import pytest

from tests.waiting import until

from moshpit.safe_read import FileMissing, FileTooLarge, NotARegularFile, ReadError, copyfile_under, make_dirs_under, open_safe, plain_files_under, read_bytes_safe, read_bytes_under, read_text_safe, rename_under, rmtree_under, unlink_under, write_bytes_under, write_new_under  # noqa: E501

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

CHILD_EXTRA_MEMORY = 256 * 1024 * 1024  # what a child may allocate on top of what it inherits from pytest
START_TIMEOUT = 10  # how long the parent waits for the child's ready marker: start-up is not part of a call's budget


def _child(conn, fn, args, kw):
    try:
        with open("/proc/self/statm") as f:
            used = int(f.read().split()[0]) * os.sysconf("SC_PAGE_SIZE")
        limit = used + CHILD_EXTRA_MEMORY  # an unbounded read fails with MemoryError here, it never fills the machine
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        conn.send(("ready", None))  # start-up is over: the parent starts the result clock only now
        try:
            out = ("ok", fn(*args, **kw))
        except BaseException as e:  # noqa: BLE001 - the test reports whatever came out
            out = ("err", e)
        try:
            conn.send(out)
        except Exception as e:  # noqa: BLE001 - a result that cannot be pickled
            conn.send(("err", RuntimeError(f"unsendable result: {type(e).__name__}")))
    finally:
        conn.close()
        os._exit(0)  # no pytest teardown, no atexit hooks, in the forked copy


# The limit for a call that must answer: it only has to end a hang, and a loaded runner can stall a quick call for
# more than a second.
HANG_S = 10


def _call_within(seconds, fn, *args, **kw):
    """Run fn in a forked child process with its own memory limit. Returns ("ok", value) or ("err", exception).
    A call still running after `seconds` is KILLED (a thread cannot be stopped, and a runaway read in one would go on
    filling memory after the test failed) and the test fails. The clock starts when the child reports ready, so
    start-up (fork, the statm read, setrlimit) is not part of the budget. `_call_within.pid` is the last child's pid."""
    ctx = multiprocessing.get_context("fork")
    reader, writer = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_child, args=(writer, fn, args, kw), daemon=True)
    proc.start()
    writer.close()  # the parent's copy: reader.recv() sees EOF when the child is gone
    _call_within.pid = proc.pid
    name = getattr(fn, "__name__", fn)
    try:
        if not reader.poll(START_TIMEOUT):
            proc.kill()
            proc.join(5)
            pytest.fail(f"{name}: the child did not start within {START_TIMEOUT}s")
        try:
            reader.recv()  # the ready marker: the result clock starts now
            if not reader.poll(seconds):
                proc.kill()
                proc.join(5)
                pytest.fail(f"{name} still running after {seconds}s: the child was killed")
            return reader.recv()
        except EOFError:
            proc.join(5)
            pytest.fail(f"{name}: the child died without a result (exit {proc.exitcode})")
    finally:
        if proc.is_alive():
            proc.kill()
        proc.join(5)
        reader.close()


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
    kind, val = _call_within(HANG_S, reader, fifo)
    assert kind == "err" and isinstance(val, ReadError)
    assert str(val) == "report.md cannot be read: NotARegularFile: not a regular file"


@pytest.mark.parametrize("reader", READERS, ids=IDS)
def test_a_fifo_is_refused_even_with_a_default_and_a_writer_attached(reader, fifo):
    fd = os.open(fifo, os.O_RDWR)  # a writer that never writes: a blocking read would wait for ever
    try:
        kind, val = _call_within(HANG_S, reader, fifo) if reader is not read_text_safe else _call_within(
            HANG_S, read_text_safe, fifo, default="")
    finally:
        os.close(fd)
    assert kind == "err" and type(val) is NotARegularFile


@pytest.mark.parametrize("reader", READERS, ids=IDS)
def test_a_symlink_is_refused(reader, tmp_path):
    real = tmp_path / "real.txt"
    real.write_text("secret")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    kind, val = _call_within(HANG_S, reader, link)
    assert kind == "err" and type(val) is NotARegularFile
    assert "secret" not in str(val) and str(tmp_path) not in str(val)


@pytest.mark.parametrize("reader", READERS, ids=IDS)
def test_a_symlink_to_a_fifo_is_refused_at_once(reader, fifo, tmp_path):
    link = tmp_path / "link.md"
    link.symlink_to(fifo)
    kind, val = _call_within(HANG_S, reader, link)
    assert kind == "err" and type(val) is NotARegularFile


@pytest.mark.parametrize("reader", READERS, ids=IDS)
def test_a_socket_is_refused(reader, tmp_path):
    p = tmp_path / "s.sock"
    s = socket.socket(socket.AF_UNIX)
    try:
        s.bind(str(p))
        kind, val = _call_within(HANG_S, reader, p)
    finally:
        s.close()
    assert kind == "err" and type(val) is NotARegularFile


@pytest.mark.parametrize("reader", READERS, ids=IDS)
@pytest.mark.parametrize("dev", ["/dev/null", "/dev/zero", "/dev/urandom"])
def test_a_device_node_is_refused(reader, dev):
    if not os.path.exists(dev):
        pytest.skip(f"{dev} is missing")
    kind, val = _call_within(HANG_S, reader, Path(dev))
    assert kind == "err" and type(val) is NotARegularFile  # not FileTooLarge: the type check must be what stops it


@pytest.mark.parametrize("reader", READERS, ids=IDS)
def test_a_regular_file_still_reads(reader, tmp_path):
    f = tmp_path / "a.txt"
    f.write_bytes(b"hello\nworld\n")
    kind, val = _call_within(HANG_S, reader, f)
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


# operator files: a link is fine there, the target must still be a regular file ----------------------------

@pytest.mark.parametrize("reader", [read_text_safe, read_bytes_safe, _read_bytes], ids=IDS)
def test_follow_symlinks_reads_the_target_of_a_link(reader, tmp_path):
    real = tmp_path / "real.txt"
    real.write_text("hi")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    kind, val = _call_within(HANG_S, lambda: reader(link, follow_symlinks=True) if reader is not _read_bytes else
                             open_safe(link, follow_symlinks=True).read())
    assert kind == "ok" and val in ("hi", b"hi")


@pytest.mark.parametrize("target", ["fifo", "/dev/zero", "/dev/urandom"])
@pytest.mark.parametrize("reader", [read_text_safe, read_bytes_safe], ids=["text", "bytes"])
def test_follow_symlinks_still_refuses_a_link_to_a_fifo_or_a_device(reader, target, tmp_path):
    if target == "fifo":
        os.mkfifo(tmp_path / "pipe")
        target = str(tmp_path / "pipe")
    elif not os.path.exists(target):
        pytest.skip(f"{target} is missing")
    link = tmp_path / "link.md"
    link.symlink_to(target)
    kind, val = _call_within(HANG_S, lambda: reader(link, follow_symlinks=True))
    assert kind == "err" and type(val) is NotARegularFile


def test_follow_symlinks_keeps_the_cap_on_the_target(tmp_path):
    real = tmp_path / "big.txt"
    real.write_bytes(b"x" * 200)
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    kind, val = _call_within(HANG_S, lambda: read_bytes_safe(link, follow_symlinks=True, max_bytes=100))
    assert kind == "err" and type(val) is FileTooLarge


def test_a_link_loop_is_an_error_even_when_following(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.symlink_to(b)
    b.symlink_to(a)
    for follow in (False, True):
        kind, val = _call_within(HANG_S, lambda: read_text_safe(a, follow_symlinks=follow))
        assert kind == "err" and isinstance(val, ReadError)
    kind, val = _call_within(HANG_S, lambda: read_text_safe(a, follow_symlinks=True))
    assert type(val) is not NotARegularFile  # a loop is not a link to a special file


def test_only_the_last_part_of_the_path_is_not_followed(tmp_path):
    """O_NOFOLLOW covers the final component. A link in a parent folder is followed: the readers do not contain a
    path inside a folder. That is for the caller to check."""
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "a.txt").write_text("in a linked folder")
    (tmp_path / "linked").symlink_to(tmp_path / "real")
    assert read_text_safe(tmp_path / "linked" / "a.txt") == "in a linked folder"


def test_a_loop_in_a_parent_folder_is_not_called_a_special_file(tmp_path):
    (tmp_path / "x").symlink_to(tmp_path / "y")
    (tmp_path / "y").symlink_to(tmp_path / "x")
    with pytest.raises(ReadError) as e:
        read_text_safe(tmp_path / "x" / "file.txt")
    assert type(e.value) is not NotARegularFile


class _Resource:
    """Stands in for a package resource that is not a path."""
    name = "res.txt"

    def __init__(self, exc=None):
        self.exc = exc

    def open(self, mode):
        raise self.exc


def test_a_resource_that_is_not_a_path_follows_the_same_rules():
    assert read_bytes_safe(_Resource(FileNotFoundError(2, "No such file or directory")), default=b"d") == b"d"
    with pytest.raises(ReadError) as e:
        read_bytes_safe(_Resource(PermissionError(13, "Permission denied")))
    assert str(e.value) == "res.txt cannot be read: PermissionError: Permission denied"
    with pytest.raises(ReadError):
        read_text_safe(_Resource(IsADirectoryError(21, "Is a directory")))


def test_package_files_may_be_links(tmp_path, monkeypatch):
    """An installer may link the files of the package (uv --link-mode=symlink): the schema and the template must load."""
    from importlib import resources

    from moshpit import db, template
    from moshpit.flow import sources
    pkg = resources.files("moshpit")
    fake = tmp_path / "pkg"
    (fake / "template" / "default" / "discovery").mkdir(parents=True)
    (fake / "schema.sql").symlink_to(Path(str(pkg.joinpath("schema.sql"))))
    (fake / "template" / "default" / "discovery" / "sources.yaml").symlink_to(
        Path(str(pkg.joinpath("template", "default", "discovery", "sources.yaml"))))
    monkeypatch.setattr(db.resources, "files", lambda name: fake)
    monkeypatch.setattr(sources.resources, "files", lambda name: fake)
    db.init_db(tmp_path / "db" / "x.db")
    assert "kinds" in sources._kinds_file(None) or sources._kinds_file(None)
    linked = tmp_path / "t.txt"
    linked.symlink_to(Path(str(pkg.joinpath("schema.sql"))))
    template._copy(linked, tmp_path / "out.txt", {})
    assert (tmp_path / "out.txt").read_text().startswith(Path(str(pkg.joinpath("schema.sql"))).read_text()[:20])


def test_operator_config_files_may_be_links(tmp_path, monkeypatch):
    import json

    from moshpit import control_mcp, userconfig
    from moshpit.integrations import config as integ
    from moshpit.integrations import plane
    real = tmp_path / "real"
    real.mkdir()
    (real / "config.yaml").write_text("hygiene:\n  no_ai_attribution: true\n")
    (tmp_path / "link.yaml").symlink_to(real / "config.yaml")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(tmp_path / "link.yaml"))
    assert userconfig.no_ai_attribution() is True

    (real / "mcp.json").write_text(json.dumps({"mcpServers": {"plane": {"command": "plane-mcp"}}}))
    (tmp_path / "mcp-link.json").symlink_to(real / "mcp.json")
    assert plane.load_server(tmp_path / "mcp-link.json", "plane")["command"] == "plane-mcp"

    data = tmp_path / "data"
    data.mkdir()
    (real / "integrations.yaml").write_text("p:\n  review_posting: true\n")
    (data / "integrations.yaml").symlink_to(real / "integrations.yaml")
    assert integ.load(data) == {"p": {"review_posting": True}}

    (real / "token").write_text("fake-token-value\n")
    (data / "mcp.token").symlink_to(real / "token")
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    assert control_mcp.load_token(data) == "fake-token-value"


# failure injection: every one of these must end within a second and read at most the cap -------------------

def _unread_bytes(fd):
    buf = bytearray(4)
    fcntl.ioctl(fd, termios.FIONREAD, buf)
    return int.from_bytes(buf, "little")


@pytest.mark.parametrize("reader", READERS, ids=IDS)
def test_a_fifo_with_a_writer_that_never_stops_is_refused_without_reading_it(reader, fifo):
    def pump():  # a separate process, so the reader test forks from a process without threads
        ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG: gone when pytest is gone
        fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        while True:
            try:
                os.write(fd, b"x" * 4096)
            except BlockingIOError:  # the pipe is full: a reader would still get data for ever
                select.select([], [fd], [])  # until the pipe can take more

    writer = multiprocessing.get_context("fork").Process(target=pump, daemon=True)
    writer.start()
    try:
        probe = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        try:
            until(lambda: _unread_bytes(probe) > 0, "the writer has put data in the pipe")
        finally:
            os.close(probe)
        kind, val = _call_within(HANG_S, reader, fifo)
    finally:
        writer.kill()
        writer.join(5)
    assert kind == "err" and isinstance(val, NotARegularFile)


@pytest.mark.parametrize("reader", READERS, ids=IDS)
def test_a_symlink_to_dev_zero_is_refused(reader, tmp_path):
    if not os.path.exists("/dev/zero"):
        pytest.skip("/dev/zero is missing")
    link = tmp_path / "zero.md"
    link.symlink_to("/dev/zero")
    kind, val = _call_within(HANG_S, reader, link)
    assert kind == "err" and type(val) is NotARegularFile


def test_a_regular_file_over_the_cap_is_refused_by_every_reader(tmp_path):
    f = tmp_path / "big.txt"
    f.write_bytes(b"x" * 200)
    for reader in (read_text_safe, read_bytes_safe):
        kind, val = _call_within(HANG_S, reader, f, max_bytes=100)
        assert kind == "err" and isinstance(val, FileTooLarge)
    kind, val = _call_within(HANG_S, lambda: open_safe(f, max_bytes=100).read())
    assert kind == "err" and isinstance(val, FileTooLarge)


def test_the_default_cap_applies_when_the_caller_gives_none(tmp_path, monkeypatch):
    from moshpit import safe_read
    monkeypatch.setattr(safe_read, "DEFAULT_MAX_BYTES", 100)
    f = tmp_path / "big.txt"
    f.write_bytes(b"x" * 101)
    for reader in (read_text_safe, read_bytes_safe):
        kind, val = _call_within(HANG_S, reader, f)
        assert kind == "err" and isinstance(val, FileTooLarge)
    f.write_bytes(b"x" * 100)
    assert _call_within(HANG_S, read_bytes_safe, f)[1] == b"x" * 100


def test_a_file_that_grows_after_the_size_check_is_still_capped(tmp_path, monkeypatch):
    """The size at open time is not trusted: a file the agent keeps appending to is cut off at the cap."""
    f = tmp_path / "grow.txt"
    f.write_bytes(b"x" * 10)
    real_fstat = os.fstat

    def small(fd):
        st = real_fstat(fd)
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, 1,
                               int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))

    monkeypatch.setattr(os, "fstat", small)
    f.write_bytes(b"x" * 500)
    kind, val = _call_within(HANG_S, read_bytes_safe, f, max_bytes=100)
    assert kind == "err" and isinstance(val, FileTooLarge)


@pytest.mark.parametrize("dev", ["/dev/zero", "/dev/urandom"])
def test_the_cap_alone_stops_a_device_even_when_the_type_check_is_bypassed(dev, monkeypatch):
    """Defence in depth: if the S_ISREG check were wrong, the read still ends at cap+1 bytes."""
    if not os.path.exists(dev):
        pytest.skip(f"{dev} is missing")
    real_fstat = os.fstat

    def lie(fd):
        st = real_fstat(fd)
        return os.stat_result((stat.S_IFREG | 0o644, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, 0,
                               int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))

    monkeypatch.setattr(os, "fstat", lie)
    for reader in (read_bytes_safe, read_text_safe):
        kind, val = _call_within(HANG_S, reader, Path(dev), max_bytes=4096)
        assert kind == "err" and isinstance(val, FileTooLarge)


# the test helper itself: a runaway read is killed, and a child cannot grow without limit -------------------

def _read_zero_for_ever():
    fd = os.open("/dev/zero", os.O_RDONLY)
    while True:
        os.read(fd, 1 << 16)


def _grow_for_ever():
    chunks = []
    while True:
        chunks.append(os.urandom(1 << 20))


def test_the_helper_kills_a_read_that_never_ends():
    with pytest.raises(pytest.fail.Exception, match="the child was killed"):  # `_call_within` has its own deadline
        _call_within(1, _read_zero_for_ever)
    with pytest.raises(ProcessLookupError):  # the child is gone and reaped, nothing keeps reading in the background
        os.kill(_call_within.pid, 0)


def test_a_slow_starting_child_still_returns_its_result(monkeypatch):
    """Start-up is not part of the result budget: on a loaded runner a fork, the statm read and setrlimit can take
    seconds, and the clock must start when the child is ready, not when the parent called proc.start()."""
    real_child = _child

    def slow_child(conn, fn, args, kw):
        select.select([], [], [], HANG_S / 2 + 1)  # a bounded wait in the child: it stands in for a slow start-up
        real_child(conn, fn, args, kw)

    monkeypatch.setattr(sys.modules[__name__], "_child", slow_child)
    assert _call_within(HANG_S / 2, lambda: "slow-but-fine") == ("ok", "slow-but-fine")


def test_a_child_that_never_reports_ready_is_killed(monkeypatch):
    """The start timeout is a bound, not a courtesy: a child alive but silent past it fails the test with the start
    message instead of hanging the suite, and the child is gone afterwards, reaped and not a zombie."""

    def silent_child(conn, fn, args, kw):
        select.select([], [], [], 5)  # a bounded wait in the child: it stays alive but never sends the ready marker

    monkeypatch.setattr(sys.modules[__name__], "START_TIMEOUT", 0.5)
    monkeypatch.setattr(sys.modules[__name__], "_child", silent_child)
    with pytest.raises(pytest.fail.Exception, match="the child did not start within"):
        _call_within(1, lambda: "never-starts")
    with pytest.raises(ProcessLookupError):  # the child is gone and reaped, nothing keeps running in the background
        os.kill(_call_within.pid, 0)


def test_a_child_that_dies_without_a_result_is_reported(monkeypatch):
    """A child that closes the pipe without sending anything (a crash in start-up, or a kill from outside) must not
    leave the helper waiting on recv(): it fails with the child's exit code, and the child is gone afterwards."""

    def dying_child(conn, fn, args, kw):
        conn.close()  # the pipe ends with nothing sent: the parent's reader sees EOF instead of a result
        os._exit(0)  # leave the forked child at once, as the real _child does in its finally block

    monkeypatch.setattr(sys.modules[__name__], "_child", dying_child)
    with pytest.raises(pytest.fail.Exception, match="the child died without a result"):
        _call_within(1, lambda: "never-answers")
    with pytest.raises(ProcessLookupError):  # the child is gone and reaped, nothing keeps running in the background
        os.kill(_call_within.pid, 0)


def test_a_child_that_goes_over_its_memory_limit_fails_instead_of_growing():
    kind, val = _call_within(5, _grow_for_ever)  # a child still growing after 5 s is killed: the test fails then
    assert kind == "err" and isinstance(val, MemoryError)
    kind, val = _call_within(5, lambda: bytearray(2 * 1024 * 1024 * 1024))
    assert kind == "err" and isinstance(val, MemoryError)


def test_the_helper_returns_the_result_and_the_exception_of_the_call():
    assert _call_within(HANG_S, lambda: "x") == ("ok", "x")
    kind, val = _call_within(HANG_S, read_text_safe, Path("/nonexistent/none.txt"))
    assert kind == "err" and isinstance(val, ReadError)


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
                                 'x = "a.read_text()"  # .read_bytes().decode()\nb = p.read_bytes()\n'})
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
    r = _check(ROOT)
    assert r.returncode == 0 and "warning" not in r.stdout  # a stale allow-list line is a warning: none here


# the write rule and the serve rule of the same script

def _wtree(tmp_path, files: dict[str, str], allow: str = "") -> Path:
    t = _tree(tmp_path, files)
    (t / "scripts" / "safe-writes-allowlist.txt").write_text(allow)
    return t


WRITE_CALLS = [
    "p.write_text('x')", "p.write_bytes(b'x')", "open(p, 'w')", "open(p, mode='a')", "open(p, 'rb+')",
    "open(p, 'xb')", "p.open('wb')", "shutil.copy(a, b)", "shutil.copy2(a, b)", "shutil.copyfile(a, b)",
    "shutil.copytree(a, b)", "shutil.move(a, b)", "shutil.rmtree(a)", "os.replace(a, b)", "os.rename(a, b)",
    "os.unlink(a)", "os.remove(a)", "os.mkdir(a)", "os.makedirs(a)", "p.rename(b)", "p.replace(b)", "p.unlink()",
    "p.unlink(missing_ok=True)", "p.mkdir(parents=True)", "p.touch()", "p.symlink_to(b)",
    "os.open(p, os.O_WRONLY | os.O_CREAT)", "os.open(p, os.O_RDWR)",
]


@pytest.mark.parametrize("call", WRITE_CALLS)
def test_write_rule_flags_each_forbidden_call(tmp_path, call):
    r = _check(_wtree(tmp_path, {"sub/a.py": f"import os, shutil\n\n\ndef save(p, a, b):\n    {call}\n"}))
    assert r.returncode == 1
    assert "src/moshpit/sub/a.py:5: save:" in r.stdout
    assert ("unsafe write in src/: use write_bytes_under, write_new_under, copyfile_under, unlink_under, "
            "make_dirs_under or rmtree_under from moshpit.safe_read, or add the site to scripts/safe-writes-allowlist.txt with a reason") in r.stdout


@pytest.mark.parametrize("call", [
    "open(p)", "open(p, 'r')", "open(p, 'rb')", "p.open('rb')", "p.open()", "os.open(p, os.O_RDONLY | os.O_NOFOLLOW)",
    "s.replace('a', 'b')", "s.replace(a, b, 1)", "shutil.which('git')", "os.path.join(a, b)", "p.read_bytes()",
    "p.exists()", "write_bytes_under(r, (), 'n', b'')", "unlink_under(r, (), 'n')", "d.update(x=1)",
])
def test_write_rule_leaves_reads_and_string_calls_alone(tmp_path, call):
    r = _check(_wtree(tmp_path, {"a.py": f"import os, shutil\n\n\ndef f(p, a, b, s, r, d):\n    {call}\n"}))
    assert r.returncode == 0 and r.stdout == ""


# Every way to reach a writing call that is not the plain spelling: an import alias, a call whose mode or flags the
# guard cannot read (fails closed), and the calls that make, change or unpack a file without "write" in the name.
BYPASS_WRITES = [
    "from shutil import copy\ndef f(a, b):\n    copy(a, b)\n",
    "from shutil import move as mv\ndef f(a, b):\n    mv(a, b)\n",
    "import shutil as sh\ndef f(a, b):\n    sh.copy(a, b)\n",
    "import os as o\ndef f(a, b):\n    o.replace(a, b)\n",
    "from os import replace\ndef f(a, b):\n    replace(a, b)\n",
    "import os.path, os\ndef f(a, b):\n    os.rename(a, b)\n",
    "def f(p, m):\n    open(p, m)\n",
    "def f(p, m):\n    p.open(mode=m)\n",
    "def f(p):\n    m = 'w'\n    p.open(m)\n",
    "def f(p, m):\n    open(p, mode=m)\n",
    "import io\ndef f(p):\n    io.open(p, 'w')\n",
    "import codecs\ndef f(p):\n    codecs.open(p, 'w')\n",
    "import gzip\ndef f(p):\n    gzip.open(p, 'wb')\n",
    "import bz2\ndef f(p):\n    bz2.open(p, 'wb')\n",
    "import lzma\ndef f(p):\n    lzma.open(p, 'ab')\n",
    "import builtins\ndef f(p):\n    builtins.open(p, 'w')\n",
    "import gzip as g\ndef f(p, m):\n    g.open(p, m)\n",
    "import os\ndef f(p):\n    os.open(p, flags=os.O_WRONLY)\n",
    "import os\ndef f(p):\n    W = os.O_WRONLY\n    os.open(p, W)\n",
    "import os\ndef f(p, fl):\n    os.open(p, fl)\n",
    "import os\ndef f(p):\n    os.open(p, 65)\n",
    "from os import open as oo, O_WRONLY\ndef f(p):\n    oo(p, O_WRONLY)\n",
    "from os import open as oo\ndef f(p, fl):\n    oo(p, flags=fl)\n",
    "import os as o\ndef f(p):\n    o.open(p, o.O_CREAT | o.O_RDONLY)\n",
    "def f(p):\n    p.rmdir()\n",
    "import os\ndef f(p):\n    os.rmdir(p)\n",
    "def f(p):\n    p.chmod(0o777)\n",
    "import os\ndef f(p):\n    os.chmod(p, 0o777)\n",
    "import os\ndef f(p):\n    os.mkfifo(p)\n",
    "import os\ndef f(p):\n    os.mknod(p)\n",
    "import os\ndef f(p):\n    os.utime(p)\n",
    "import os\ndef f(a, b):\n    os.symlink(a, b)\n",
    "import tempfile\ndef f(d):\n    tempfile.mkstemp(dir=d)\n",
    "import tempfile as t\ndef f(d):\n    t.mkdtemp(dir=d)\n",
    "from tempfile import NamedTemporaryFile\ndef f(d):\n    NamedTemporaryFile(dir=d)\n",
    "import tempfile\ndef f(d):\n    tempfile.TemporaryDirectory(dir=d)\n",
    "import zipfile\ndef f(p):\n    zipfile.ZipFile(p, 'w')\n",
    "from zipfile import ZipFile as Z\ndef f(p, m):\n    Z(p, m)\n",
    "import tarfile\ndef f(p):\n    tarfile.open(p, 'w:gz')\n",
    "def f(t, d):\n    t.extractall(d)\n",
    "def f(t, d):\n    t.extract('x', d)\n",
    "import shutil\ndef f(a, d):\n    shutil.unpack_archive(a, d)\n",
    # the branches the first table left out
    "import os\ndef f(p):\n    os.open(p, os.O_RDONLY | os.O_TRUNC)\n",
    "import os\ndef f(p):\n    os.open(p, os.O_TRUNC | os.O_RDONLY)\n",
    "import os\ndef f(p):\n    os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_APPEND)\n",
    "import tempfile\ndef f(r):\n    tempfile.mkstemp('', '', r)\n",
    "import tempfile\ndef f(r):\n    tempfile.NamedTemporaryFile('w+b', -1, None, None, '', '', r)\n",
    "import tarfile\ndef f(p):\n    tarfile.TarFile(p, 'w')\n",
    "import os\ndef f(fd):\n    os.fdopen(fd, 'w')\n",
    "import io\ndef f(p):\n    io.FileIO(p, 'w')\n",
    # a mode or flags the guard cannot read: starred and **kwargs arguments, for every opener
    *[f"{imp}def f(p, *a, **k):\n    {call}\n" for imp, call in [
        ("", "open(p, *a)"), ("", "open(*a)"), ("", "open(p, **k)"), ("", "p.open(*a)"), ("", "p.open(**k)"),
        ("import os\n", "os.open(p, *a)"), ("import os\n", "os.open(p, **k)"),
        ("import io\n", "io.open(p, *a)"), ("import io\n", "io.open(p, **k)"),
        ("import gzip\n", "gzip.open(p, *a)"), ("import gzip\n", "gzip.open(p, **k)"),
        ("import bz2\n", "bz2.open(p, *a)"), ("import lzma\n", "lzma.open(p, **k)"),
        ("import codecs\n", "codecs.open(p, *a)"), ("import tarfile\n", "tarfile.open(p, *a)"),
        ("import tarfile\n", "tarfile.TarFile(p, **k)"), ("import zipfile\n", "zipfile.ZipFile(p, *a)"),
        ("import zipfile\n", "zipfile.ZipFile(p, **k)"), ("import os\n", "os.fdopen(p, *a)"),
        ("import io\n", "io.FileIO(p, **k)"), ("import builtins\n", "builtins.open(p, *a)"),
    ]],
    # more openers and more calls that change a file
    "import gzip\ndef f(p):\n    gzip.GzipFile(p, 'wb')\n",
    "import bz2\ndef f(p):\n    bz2.BZ2File(p, 'w')\n",
    "import lzma\ndef f(p):\n    lzma.LZMAFile(p, 'w')\n",
    "import gzip\ndef f(p, m):\n    gzip.GzipFile(p, m)\n",
    "def f(p, b):\n    p.replace(target=b)\n",
    "import shelve\ndef f(p):\n    shelve.open(p)\n",
    "import shelve\ndef f(p):\n    shelve.open(p, 'c')\n",
    "import dbm\ndef f(p):\n    dbm.open(p, 'n')\n",
    "import logging\ndef f(p):\n    logging.FileHandler(p)\n",
    "from logging import FileHandler as FH\ndef f(p):\n    FH(p, 'w')\n",
    "import sqlite3\ndef f(p):\n    sqlite3.connect(p)\n",
    "import os\ndef f(p):\n    os.setxattr(p, 'user.x', b'1')\n",
    "import os\ndef f(p):\n    os.removexattr(p, 'user.x')\n",
    "import os\ndef f(p):\n    os.chflags(p, 0)\n",
    "import os\ndef f(p):\n    os.lchflags(p, 0)\n",
    # tempfile called with arguments the guard cannot read, and every other function the guard names
    "import tempfile\ndef f(*a):\n    tempfile.mkstemp(*a)\n",
    "import tempfile\ndef f(**k):\n    tempfile.mkdtemp(**k)\n",
    "import tempfile\ndef f(**k):\n    tempfile.TemporaryDirectory(**k)\n",
    "from tempfile import NamedTemporaryFile\ndef f(*a):\n    NamedTemporaryFile(*a)\n",
    "import logging.handlers\ndef f(p):\n    logging.handlers.WatchedFileHandler(p)\n",
    "import logging.handlers\ndef f(p):\n    logging.handlers.RotatingFileHandler(p)\n",
    "import logging.handlers\ndef f(p):\n    logging.handlers.TimedRotatingFileHandler(p)\n",
    "import shutil\ndef f(a, b):\n    shutil.copyfile(a, b)\n",
    "import shutil\ndef f(a, b):\n    shutil.copymode(a, b)\n",
    "import shutil\ndef f(a, b):\n    shutil.copystat(a, b)\n",
    "import shutil\ndef f(p):\n    shutil.chown(p, 'u')\n",
    "import shutil\ndef f(a):\n    shutil.make_archive('x', 'zip', a)\n",
    "import os\ndef f(a, b):\n    os.renames(a, b)\n",
    "import os\ndef f(a):\n    os.removedirs(a)\n",
    "import os\ndef f(a):\n    os.truncate(a, 0)\n",
    "import os\ndef f(a, b):\n    os.link(a, b)\n",
    "import os\ndef f(a):\n    os.lchmod(a, 0)\n",
    "import os\ndef f(a):\n    os.chown(a, 0, 0)\n",
    "import os\ndef f(a):\n    os.lchown(a, 0, 0)\n",
    "def f(p):\n    p.lchmod(0)\n",
    "def f(p, t):\n    p.symlink_to(t)\n",
    "def f(p, t):\n    p.hardlink_to(t)\n",
    "def f(p, d):\n    p.copy(d)\n",
    "def f(p, d):\n    p.move(d)\n",
    "def f(p, d):\n    p.copy_into(d)\n",
    "def f(p, d):\n    p.move_into(d)\n",
    "def f(p):\n    p.rmtree()\n",
]


@pytest.mark.parametrize("code", BYPASS_WRITES)
def test_write_rule_sees_through_aliases_and_fails_closed_on_what_it_cannot_read(tmp_path, code):
    r = _check(_wtree(tmp_path, {"a.py": code}))
    assert r.returncode == 1, code
    assert " f: " in r.stdout and "unsafe write in src/" in r.stdout


@pytest.mark.parametrize("code", [
    "import io\ndef f(p):\n    io.open(p, 'r')\n",
    "import gzip\ndef f(p):\n    gzip.open(p)\n",
    "import gzip\ndef f(p):\n    gzip.open(p, 'rb')\n",
    "import tarfile\ndef f(p):\n    tarfile.open(p)\n",
    "import zipfile\ndef f(p):\n    zipfile.ZipFile(p)\n",
    "import tempfile\ndef f():\n    tempfile.mkstemp()\n",
    "import tempfile\ndef f():\n    tempfile.TemporaryDirectory()\n",
    "import os\ndef f(p):\n    os.open(p, os.O_RDONLY | os.O_NOFOLLOW)\n",
    "from os import open as oo, O_RDONLY\ndef f(p):\n    oo(p, O_RDONLY)\n",
    "import os\ndef f(p):\n    os.open(p, 0)\n",
    "import os as o\ndef f(a):\n    o.path.join(a, 'b')\n",
    "from shutil import which as w\ndef f():\n    w('git')\n",
    "from PIL import Image\ndef f(m):\n    Image.open(m)\n",
    "import webbrowser\ndef f(u):\n    webbrowser.open(u)\n",
    "def f(p):\n    p.open('r')\n",
    "import shelve\ndef f(p):\n    shelve.open(p, 'r')\n",
    "import dbm\ndef f(p):\n    dbm.open(p, 'r')\n",
    "def f(d):\n    d.copy()\n",
    "import copy\ndef f(d):\n    copy.copy(d)\n",
    "def f(s):\n    s.replace('a', 'b')\n",
    "import gzip\ndef f(p):\n    gzip.GzipFile(p, 'rb')\n",
    "import os\ndef f(p):\n    os.getxattr(p, 'user.x')\n",
])
def test_write_rule_leaves_the_aliased_read_forms_alone(tmp_path, code):
    r = _check(_wtree(tmp_path, {"a.py": code}))
    assert r.returncode == 0 and r.stdout == "", code


def test_write_rule_ignores_comments_and_strings_and_the_helper_file(tmp_path):
    t = _wtree(tmp_path, {"a.py": '"""p.write_text(x) is banned."""\n# p.unlink()\nx = "p.write_bytes(b)"\n',
                          "safe_read.py": "def w(p):\n    p.write_bytes(b'')\n    os.mkdir(p)\n"})
    assert _check(t).returncode == 0


def test_write_rule_skips_only_the_real_helper_file(tmp_path):
    t = _wtree(tmp_path, {"sub/safe_read.py": "def w(p):\n    p.write_bytes(b'')\n"})
    assert _check(t).returncode == 1


def test_write_rule_reports_a_write_at_module_level_in_a_class_and_in_a_nested_function(tmp_path):
    t = _wtree(tmp_path, {"m.py": "P.write_text('x')\n", "c.py": "class K:\n    def go(self):\n        self.p.unlink()\n",
                          "n.py": "def outer(p):\n    def inner():\n        p.mkdir()\n    return inner\n"})
    r = _check(t)
    assert "m.py:1: <module>:" in r.stdout and "c.py:3: go:" in r.stdout and "n.py:3: inner:" in r.stdout


def test_an_allow_listed_site_passes_by_function_and_not_by_line(tmp_path):
    code = "def save(p):\n    p.write_text('x')\n\n\ndef other(p):\n    p.write_text('y')\n"
    allow = "# comment\n\nsrc/moshpit/a.py:save:write: pending: write part 9\n"
    r = _check(_wtree(tmp_path, {"a.py": code}, allow))
    assert r.returncode == 1 and "a.py:6: other:" in r.stdout and "a.py:2" not in r.stdout
    moved = "# a blank line moves every line number\n\n\n" + code.replace("def other", "def done")
    allow2 = allow + "src/moshpit/a.py:done:write: not agent-writable: a log of the operator\n"
    r2 = _check(_wtree(tmp_path / "t2", {"a.py": moved}, allow2))
    assert r2.returncode == 0 and r2.stdout == ""


def test_an_allow_list_entry_is_for_one_file_and_one_function(tmp_path):
    t = _wtree(tmp_path, {"a.py": "def save(p):\n    p.write_text('x')\n", "b.py": "def save(p):\n    p.write_text('x')\n"},
               "src/moshpit/a.py:save:write: pending: write part 9\n")
    r = _check(t)
    assert r.returncode == 1 and "b.py:2: save:" in r.stdout and "a.py:2" not in r.stdout


def test_a_stale_allow_list_line_warns_and_does_not_fail(tmp_path):
    t = _wtree(tmp_path, {"a.py": "def save(p):\n    return p\n"},
               "src/moshpit/a.py:save:write: pending: write part 9\n"
               "src/moshpit/gone.py:x:serve: pending: serve part 9\n")
    r = _check(t)
    assert r.returncode == 0
    assert "warning: scripts/safe-writes-allowlist.txt: 'src/moshpit/a.py:save:write' matches no site" in r.stdout
    assert "'src/moshpit/gone.py:x:serve' matches no site" in r.stdout


def test_an_allow_list_line_for_the_other_kind_does_not_cover_the_site(tmp_path):
    """A function that writes is not allowed by a serve line, and the other way round: the kind is part of the key."""
    t = _wtree(tmp_path, {"a.py": "def save(p):\n    p.write_text('x')\n"}, "src/moshpit/a.py:save:serve: pending: serve part 9\n")
    r = _check(t)
    assert r.returncode == 1 and "a.py:2: save:" in r.stdout and "'src/moshpit/a.py:save:serve' matches no site" in r.stdout


@pytest.mark.parametrize("line", [
    "src/moshpit/a.py:save", "src/moshpit/a.py:save:write", "src/moshpit/a.py:save:write:", "src/moshpit/a.py::write:why",
    ":save:write:why", "src/moshpit/a.py:save:bogus:why", "src/moshpit/a.py:save: the old format has no kind",
])
def test_a_malformed_write_allow_list_line_stops_the_check(tmp_path, line):
    r = _check(_wtree(tmp_path, {"a.py": "def save(p):\n    p.write_text('x')\n"}, line + "\n"))
    assert r.returncode == 2 and "needs 'path:function:kind: reason'" in r.stdout


@pytest.mark.parametrize(("reason", "ok"), [
    ("pending: write part 2", True), ("not agent-writable: a log in a temporary folder", True),
    ("agent-writable, already safe: a descriptor walk with O_NOFOLLOW", True),
    ("not agent writable: typo", False), ("fine", False), ("Pending: write part 2", False),
])
def test_an_allow_list_reason_starts_with_one_of_the_three_labels(tmp_path, reason, ok):
    """A reason that claims nothing checkable (a bare word, a typo of a label) is refused, so the label stays the
    one place that says why a site is let through."""
    t = _wtree(tmp_path, {"a.py": "def save(p):\n    p.write_text('x')\n"}, f"src/moshpit/a.py:save:write: {reason}\n")
    r = _check(t)
    assert r.returncode == (0 if ok else 2)
    if not ok:
        assert "reason must start with" in r.stdout


def test_two_functions_of_one_name_cannot_share_an_allow_list_line(tmp_path):
    """The key is file, function name and kind, so a second function of the same name would be let through by the
    line meant for the first. That is refused, with the line numbers, instead of guessed."""
    code = "class A:\n    def go(self, p):\n        p.write_text('x')\n\n\nclass B:\n    def go(self, p):\n        p.unlink()\n"
    r = _check(_wtree(tmp_path, {"a.py": code}, "src/moshpit/a.py:go:write: pending: write part 9\n"))
    assert r.returncode == 1
    assert "a.py:3: go:" in r.stdout and "a.py:8: go:" in r.stdout and "two functions named go" in r.stdout
    one = _check(_wtree(tmp_path / "t2", {"a.py": code.replace("def go(self, p):\n        p.unlink()", "def stop(self, p):\n        p.unlink()")},
                        "src/moshpit/a.py:go:write: pending: write part 9\nsrc/moshpit/a.py:stop:write: pending: write part 9\n"))
    assert one.returncode == 0


def test_two_calls_in_one_function_share_one_line(tmp_path):
    t = _wtree(tmp_path, {"a.py": "def save(p):\n    p.mkdir()\n    p.write_text('x')\n"},
               "src/moshpit/a.py:save:write: pending: write part 9\n")
    assert _check(t).returncode == 0


SERVE_CODE = [
    "from fastapi.responses import FileResponse\n\n\ndef get(p):\n    return FileResponse(p)\n",
    "import fastapi.responses as r\n\n\ndef get(p):\n    return r.FileResponse(p)\n",
    "from fastapi.staticfiles import StaticFiles\n\n\ndef mount(app):\n    app.mount('/', StaticFiles(directory='x'))\n",
    "class Spa(StaticFiles):\n    pass\n",
    "def get(p):\n    return send_file(p)\n",
    "def get(p):\n    with open(p, 'rb') as f:\n        return Response(f.read())\n",
    "def get(p):\n    f = p.open('rb')\n    return StreamingResponse(f)\n",
    "from fastapi.responses import FileResponse as FR\n\n\ndef get(p):\n    return FR(p)\n",
    "from fastapi.staticfiles import StaticFiles as SF\n\n\ndef mount(app):\n    app.mount('/', SF(directory='x'))\n",
    "from fastapi.staticfiles import StaticFiles as SF\n\n\nclass Spa(SF):\n    pass\n",
    "import fastapi.responses as fr\n\n\ndef get(p):\n    return fr.FileResponse(p)\n",
    "from starlette import responses as rs\n\n\ndef get(p):\n    return rs.FileResponse(p)\n",
    "from flask import send_file as sf\n\n\ndef get(p):\n    return sf(p)\n",
    "from fastapi import Response\n\n\ndef get(p):\n    return Response(p.read_bytes())\n",
    "from fastapi import Response\n\n\ndef get(p):\n    return Response(content=p.read_text())\n",
    "from fastapi.responses import HTMLResponse as H\n\n\ndef get(p):\n    return H(p.read_text())\n",
    "from fastapi.responses import StreamingResponse\n\n\ndef get(p):\n    return StreamingResponse(open(p, 'rb'))\n",
    "from fastapi import Response as R\n\n\ndef get(p):\n    return R(p.open('rb').read())\n",
    # a read saved in a variable and sent later
    "from fastapi import Response\n\n\ndef get(p):\n    b = p.read_bytes()\n    return Response(b)\n",
    "from fastapi import Response as R\n\n\ndef get(p):\n    b = p.read_bytes()\n    return R(content=b)\n",
    "from fastapi.responses import HTMLResponse\n\n\ndef get(p):\n    t = p.read_text()\n    return HTMLResponse(t)\n",
    "from fastapi.responses import Response\n\n\nasync def get(p):\n    t = p.read_text()\n    return Response(t, media_type='text/plain')\n",
]


@pytest.mark.parametrize("code", SERVE_CODE)
def test_serve_rule_flags_each_way_to_send_a_file_by_path(tmp_path, code):
    r = _check(_wtree(tmp_path, {"a.py": code}))
    assert r.returncode == 1
    assert ("unsafe serve in src/: read the bytes with read_bytes_under and return them in a Response, or add the "
            "site to scripts/safe-writes-allowlist.txt with a reason") in r.stdout


def test_serve_rule_leaves_a_response_built_from_bytes_alone(tmp_path):
    code = ("from fastapi import Response\n\n\ndef get(root):\n"
            "    return Response(read_bytes_under(root, ('d',), 'f'), media_type='image/png')\n")
    assert _check(_wtree(tmp_path, {"a.py": code})).returncode == 0


def test_a_serve_site_is_allowed_by_function_and_the_class_is_a_scope(tmp_path):
    code = "class SpaFiles(StaticFiles):\n    pass\n\n\ndef design_file(p):\n    return FileResponse(p)\n"
    t = _wtree(tmp_path, {"a.py": code}, "src/moshpit/a.py:SpaFiles:serve: not agent-writable: the built UI of the operator\n")
    r = _check(t)
    assert r.returncode == 1 and "a.py:6: design_file: FileResponse" in r.stdout and "SpaFiles" not in r.stdout
    t2 = _wtree(tmp_path / "t2", {"a.py": code}, "src/moshpit/a.py:SpaFiles:serve: not agent-writable: x\n"
                                                  "src/moshpit/a.py:design_file:serve: pending: serve part 1\n")
    assert _check(t2).returncode == 0


# Forms the guard does not flag, and says so in its docstring. A row here documents the limit: if a later change makes
# the guard see one of them, the row moves to BYPASS_WRITES and the docstring line goes.
KNOWN_LIMITS = [
    "import dbm.dumb\ndef f(p):\n    dbm.dumb.open(p, 'n')\n",
    "import dbm.gnu\ndef f(p):\n    dbm.gnu.open(p, 'n')\n",
    "import dbm.ndbm\ndef f(p):\n    dbm.ndbm.open(p, 'n')\n",
    "import dbm.sqlite3\ndef f(p):\n    dbm.sqlite3.open(p, 'n')\n",
    "import shelve\ndef f(d):\n    shelve.Shelf(d)\n",
    "import shelve\ndef f(p):\n    shelve.DbfilenameShelf(p)\n",
    "def f(p, d):\n    p.copy(d, follow_symlinks=False)\n",
    "def f(p, d):\n    p.copy(target=d)\n",
    "def f(p, d):\n    p.move(target=d)\n",
    "def f(p, d):\n    p.copy(d, preserve_metadata=True)\n",
    "from fastapi import Response\nBODY = open('x', 'rb').read()\n\n\ndef get():\n    return Response(BODY)\n",
    "from fastapi import Response\nfrom pathlib import Path\nBODY = Path('x').read_bytes()\n\n\ndef get():\n    return Response(BODY)\n",
]


@pytest.mark.parametrize("code", KNOWN_LIMITS)
def test_the_guard_does_not_flag_the_forms_its_docstring_names_as_limits(tmp_path, code):
    r = _check(_wtree(tmp_path, {"a.py": code}))
    assert r.returncode == 0 and r.stdout == "", code


def test_the_guard_says_what_it_does_not_see_and_where_the_real_boundary_is():
    """The guard is a tripwire. Its text names the boundary (the allow list and the sandbox) and every form it does
    not flag, so a reader never takes a clean run for proof."""
    text = (ROOT / "scripts" / "check_safe_writes.py").read_text()
    doc = text.split('"""')[1].lower()
    for needed in ("tripwire", "allow list", "sandbox", "known limits", "subprocess", "os.system", "posix_spawn",
                   "getattr", "bound method", "eval", "importlib", "ctypes", "dbm.dumb", "dbm.gnu", "dbm.ndbm",
                   "dbm.sqlite3", "shelve.shelf", "dbfilenameshelf", "follow_symlinks", "target=", "module level"):
        assert needed in doc, needed


def test_a_missing_write_allow_list_file_is_an_empty_list(tmp_path):
    t = _tree(tmp_path, {"a.py": "def save(p):\n    p.write_text('x')\n"})
    assert _check(t).returncode == 1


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
    with pytest.raises(RuntimeError) as e:  # load_token maps ReadError to its one fixed message
        control_mcp.load_token(tmp_path)
    assert not isinstance(e.value, ReadError) and e.value.__suppress_context__ is True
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
    from moshpit.worktree import WorktreeError, WorktreeManager
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_bytes(BAD)
    with pytest.raises(WorktreeError) as e:
        WorktreeManager(repo, ".wt").create("T-1")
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


# read_bytes_under and write_bytes_under: a walk from a root, no link below it ---------------------------------

def under_tree(tmp_path):
    root, out = tmp_path / "root", tmp_path / "out"
    (root / "d" / "e").mkdir(parents=True)
    (out / "e").mkdir(parents=True)
    (root / "d" / "e" / "f.txt").write_text("INSIDE")
    (out / "secret.txt").write_text("OUTSIDE")
    (out / "e" / "f.txt").write_text("OUTSIDE")
    (root / "d" / "link.txt").symlink_to(out / "secret.txt")
    (root / "d" / "linkdir").symlink_to(out)
    (root / "linkd").symlink_to(root / "d")  # a link to a folder inside the root is a link too
    (root / "d" / "dir.txt").mkdir()
    os.mkfifo(root / "d" / "pipe.txt")
    (root / "d" / "big.txt").write_bytes(b"x" * 100)
    return root, out


@pytest.mark.parametrize(("parts", "name", "error"), [
    (("d", "e"), "f.txt", None),
    (("d",), "link.txt", NotARegularFile), (("d", "linkdir"), "secret.txt", ReadError), (("linkd", "e"), "f.txt", ReadError),
    (("d",), "dir.txt", ReadError), (("d",), "pipe.txt", NotARegularFile), (("d",), "big.txt", FileTooLarge),
    (("d",), "missing.txt", FileMissing), (("nope",), "f.txt", ReadError), (("d", "e", "f.txt"), "x", ReadError),
])
def test_read_bytes_under_refuses_every_link_and_every_other_kind(tmp_path, parts, name, error):
    root, _ = under_tree(tmp_path)
    if error is None:
        assert read_bytes_under(root, parts, name, max_bytes=50) == b"INSIDE"
        return
    with pytest.raises(error) as err:
        read_bytes_under(root, parts, name, max_bytes=50)
    assert str(tmp_path) not in str(err.value) and "OUTSIDE" not in str(err.value)


def test_read_bytes_under_follows_the_root_only(tmp_path):
    root, _ = under_tree(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(root)  # the root is the operator's: a link to it is fine
    assert read_bytes_under(alias, ("d", "e"), "f.txt") == b"INSIDE"


def outside_state(out):
    return {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}


@pytest.mark.parametrize("name", ["link.txt", "pipe.txt", "hard.txt", "new.txt"])
def test_write_bytes_under_replaces_the_name_and_never_writes_through_it(tmp_path, name):
    """A link, a FIFO or a hard link at the name is replaced as a name: the file behind it keeps its bytes."""
    root, out = under_tree(tmp_path)
    os.link(out / "secret.txt", root / "d" / "hard.txt")
    before = outside_state(out)
    write_bytes_under(root, ("d",), name, b"NEW")
    target = root / "d" / name
    assert stat.S_ISREG(target.lstat().st_mode) and target.read_bytes() == b"NEW"
    assert outside_state(out) == before
    assert [p.name for p in (root / "d").iterdir() if p.name.endswith(".tmp")] == []


@pytest.mark.parametrize(("parts", "name"), [
    (("d", "linkdir"), "secret.txt"), (("linkd",), "new.txt"), (("d",), "dir.txt"), (("d", "link.txt"), "x.txt"),
])
def test_write_bytes_under_refuses_a_link_in_the_folder_chain_and_a_folder_at_the_name(tmp_path, parts, name):
    root, out = under_tree(tmp_path)
    before = outside_state(out)
    with pytest.raises((ReadError, IsADirectoryError)) as err:  # a link in the chain: ReadError; a folder at the name
        write_bytes_under(root, parts, name, b"NEW")
    assert str(tmp_path) not in str(err.value) or isinstance(err.value, IsADirectoryError)
    assert outside_state(out) == before
    assert not (root / "d" / "new.txt").exists()
    assert [p.name for p in (root / "d").iterdir() if p.name.endswith(".tmp")] == []


def test_unlink_under_removes_the_name_and_not_what_a_link_points_at(tmp_path):
    root, out = under_tree(tmp_path)
    before = outside_state(out)
    unlink_under(root, ("d",), "link.txt")
    unlink_under(root, ("d",), "missing.txt")  # missing is fine
    assert not (root / "d" / "link.txt").is_symlink() and outside_state(out) == before
    with pytest.raises(ReadError):
        unlink_under(root, ("d", "linkdir"), "secret.txt")
    assert outside_state(out) == before


def test_make_dirs_under_makes_what_is_missing_and_refuses_a_link_or_a_file(tmp_path):
    root, out = under_tree(tmp_path)
    make_dirs_under(root, ("d", "n", "m"))
    make_dirs_under(root, ("d", "n", "m"))  # there already: fine
    assert (root / "d" / "n" / "m").is_dir()
    before = sorted(out.rglob("*"))
    for parts in (("d", "linkdir", "n"), ("linkd",), ("d", "link.txt"), ("d", "e", "f.txt", "n")):
        with pytest.raises(ReadError) as err:
            make_dirs_under(root, parts)
        assert str(tmp_path) not in str(err.value)
    assert sorted(out.rglob("*")) == before


def test_rmtree_under_removes_a_folder_and_nothing_behind_a_link(tmp_path):
    root, out = under_tree(tmp_path)
    before = outside_state(out)
    (root / "d" / "e" / "in").symlink_to(out)  # a link inside the folder is removed as a name
    rmtree_under(root, ("d",), "e")
    rmtree_under(root, ("d",), "e")  # missing: fine
    assert not (root / "d" / "e").exists()
    rmtree_under(root, ("d",), "linkdir")  # a link at the name stays, and so does what it points at
    assert (root / "d" / "linkdir").is_symlink()
    (out / "sub").mkdir()
    with pytest.raises(ReadError) as err:
        rmtree_under(root, ("d", "linkdir"), "sub")
    assert str(tmp_path) not in str(err.value) and (out / "sub").is_dir() and outside_state(out) == before


BAD_COMPONENTS = ["..", ".", "", "a/b", "/abs", "../x", "x/..", "a\0b"]


@pytest.mark.parametrize("bad", BAD_COMPONENTS)
@pytest.mark.parametrize("helper", ["read name", "read part", "write name", "write part", "unlink name",
                                    "unlink part", "list part", "dirs part", "rmtree name", "rmtree part",
                                    "rename name", "rename part", "rename to"])
def test_every_under_helper_refuses_what_is_not_a_single_path_component(tmp_path, helper, bad):
    """`..`, `.`, an empty name, a slash and a NUL in a folder part or in the file name are refused with a
    ReadError, and nothing is read, written or removed outside the root."""
    root = tmp_path / "root"
    (root / "d").mkdir(parents=True)
    (root / "d" / "f").write_bytes(b"IN")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x").write_bytes(b"OUT")
    (tmp_path / "abs").write_bytes(b"OUT")
    calls = {
        "read name": lambda: read_bytes_under(root, ["d"], bad),
        "read part": lambda: read_bytes_under(root, ["d", bad], "f"),
        "rename name": lambda: rename_under(root, ["d"], bad, []),
        "rename part": lambda: rename_under(root, ["d", bad], "f", []),
        "rename to": lambda: rename_under(root, ["d"], "f", [bad]),
        "write name": lambda: write_bytes_under(root, ["d"], bad, b"NEW"),
        "write part": lambda: write_bytes_under(root, ["d", bad], "f", b"NEW"),
        "unlink name": lambda: unlink_under(root, ["d"], bad),
        "unlink part": lambda: unlink_under(root, ["d", bad], "f"),
        "list part": lambda: plain_files_under(root, ["d", bad]),
        "dirs part": lambda: make_dirs_under(root, ["new", bad]),
        "rmtree name": lambda: rmtree_under(root, ["d"], bad),
        "rmtree part": lambda: rmtree_under(root, ["d", bad], "f"),
    }
    with pytest.raises(ReadError) as err:
        calls[helper]()
    assert str(tmp_path) not in str(err.value)
    assert (root / "d" / "f").read_bytes() == b"IN" and (outside / "x").read_bytes() == b"OUT"
    assert (tmp_path / "abs").read_bytes() == b"OUT" and sorted(p.name for p in root.iterdir()) == ["d"]
    assert sorted(p.name for p in (root / "d").iterdir()) == ["f"]  # no temp file left behind


def test_write_bytes_under_refuses_dotdot_before_it_makes_any_folder(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(ReadError):
        write_bytes_under(root, ["new", "..", ".."], "f", b"x")
    assert list(root.iterdir()) == [] and list(tmp_path.iterdir()) == [root]


def test_write_bytes_under_makes_folders_and_replaces_a_file(tmp_path):
    root, _ = under_tree(tmp_path)
    write_bytes_under(root, ("n", "m"), "a.txt", b"ONE")
    write_bytes_under(root, ("n", "m"), "a.txt", b"2")
    assert (root / "n" / "m" / "a.txt").read_bytes() == b"2"  # replaced, not appended


# write_new_under and copyfile_under -----------------------------------------------------------------------

def _no_leftovers(folder):
    return [p.name for p in folder.iterdir() if p.name.endswith(".tmp")] == []


def test_write_new_under_creates_the_file_and_the_folders(tmp_path):
    root, _ = under_tree(tmp_path)
    write_new_under(root, ("n", "m"), "a.txt", b"ONE")
    assert (root / "n" / "m" / "a.txt").read_bytes() == b"ONE"
    write_new_under(root, ("n", "m"), "empty.txt", b"")
    assert (root / "n" / "m" / "empty.txt").read_bytes() == b""


@pytest.mark.parametrize("name", ["e", "dir.txt", "pipe.txt", "link.txt", "big.txt", "linkdir"])
def test_write_new_under_refuses_anything_already_at_the_name(tmp_path, name):
    """A file, a folder, a FIFO and a link (also one to a missing target) all count as taken; nothing is written
    through them and the one that stood there is untouched."""
    root, out = under_tree(tmp_path)
    (root / "d" / "dangling").symlink_to(out / "not-yet")
    before, taken = outside_state(out), (root / "d" / name).lstat()
    for n in (name, "dangling"):
        kind, val = _call_within(10, write_new_under, root, ("d",), n, b"NEW")
        assert kind == "err" and isinstance(val, FileExistsError)
    assert outside_state(out) == before and not (out / "not-yet").exists()
    assert (root / "d" / name).lstat().st_ino == taken.st_ino and _no_leftovers(root / "d")
    assert (root / "d" / "big.txt").read_bytes() == b"x" * 100


@pytest.mark.parametrize(("parts", "name"), [
    (("d", "linkdir"), "fresh.txt"), (("linkd",), "fresh.txt"), (("d", "link.txt"), "fresh.txt"),
    (("d", "pipe.txt"), "fresh.txt"),
])
def test_write_new_under_refuses_a_link_or_a_file_in_the_folder_chain(tmp_path, parts, name):
    root, out = under_tree(tmp_path)
    before = outside_state(out)
    with pytest.raises(ReadError) as err:
        write_new_under(root, parts, name, b"NEW")
    assert str(tmp_path) not in str(err.value)
    assert outside_state(out) == before and not (out / "fresh.txt").exists() and not (root / "d" / "fresh.txt").exists()


@pytest.mark.parametrize("write", [write_new_under, write_bytes_under], ids=["new", "bytes"])
@pytest.mark.parametrize("bad", ["text, not bytes", None, 5])
def test_data_that_is_not_bytes_leaves_no_file_and_the_name_stays_free(tmp_path, write, bad):
    """A caller that passes str (or anything else that is no buffer) gets a TypeError and the folder is as it was:
    no half-made file under the name and no temp file."""
    root, _ = under_tree(tmp_path)
    before = sorted(p.name for p in (root / "d").iterdir())
    with pytest.raises(TypeError):
        write(root, ("d",), "fresh.txt", bad)
    assert sorted(p.name for p in (root / "d").iterdir()) == before
    with pytest.raises(TypeError):  # a folder that is missing is not made for data that is refused
        write(root, ("missing", "deeper"), "fresh.txt", bad)
    assert not (root / "missing").exists()
    write_new_under(root, ("d",), "fresh.txt", b"OK")  # the name was never taken
    assert (root / "d" / "fresh.txt").read_bytes() == b"OK"


@pytest.mark.parametrize("write", [write_new_under, write_bytes_under], ids=["new", "bytes"])
def test_an_interrupt_during_the_write_leaves_no_file_and_no_temp_file(tmp_path, monkeypatch, write):
    """KeyboardInterrupt is not an OSError: the cleanup must run for it too."""
    root, _ = under_tree(tmp_path)
    before = sorted(p.name for p in (root / "d").iterdir())

    def interrupted(fd, data):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(os, "write", interrupted)
        with pytest.raises(KeyboardInterrupt):
            write(root, ("d",), "fresh.txt", b"data")
    assert sorted(p.name for p in (root / "d").iterdir()) == before
    write_new_under(root, ("d",), "fresh.txt", b"OK")  # the name stays free
    assert (root / "d" / "fresh.txt").read_bytes() == b"OK"


def test_copyfile_under_checks_the_destination_names_before_it_looks_at_the_source(tmp_path):
    """A missing source with a bad destination name is the name error, not FileMissing: the names are checked first,
    so nothing is read for a copy that could never be written."""
    root, _ = under_tree(tmp_path)
    for dst_parts, dst_name in [((), ".."), ((), "a/b"), (("..",), "x"), ((), "")]:
        with pytest.raises(ReadError) as err:
            copyfile_under(root, ("d",), "missing.txt", root, dst_parts, dst_name)
        assert not isinstance(err.value, FileMissing) and "single plain path component" in str(err.value)
    with pytest.raises(ReadError) as err:  # a bad source name too, before the source is opened
        copyfile_under(root, ("d",), "..", root, ("d",), "ok")
    assert "single plain path component" in str(err.value)


def test_write_new_under_follows_the_root_only(tmp_path):
    root, _ = under_tree(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(root)
    write_new_under(alias, ("d",), "fresh.txt", b"NEW")
    assert (root / "d" / "fresh.txt").read_bytes() == b"NEW"


def test_write_new_under_removes_the_half_written_file_when_the_write_fails(tmp_path):
    """The cap on the file size (RLIMIT_FSIZE) makes the write fail after the file was made."""
    root, _ = under_tree(tmp_path)

    def hit_the_limit():
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (10, 10))
        write_new_under(root, ("d",), "toobig.txt", b"x" * 100)

    kind, val = _call_within(10, hit_the_limit)
    assert kind == "err" and isinstance(val, OSError) and not isinstance(val, ReadError)
    assert not (root / "d" / "toobig.txt").exists()


def test_write_new_under_never_writes_through_a_name_swapped_for_a_link(tmp_path):
    """A racer swaps the name between nothing and a link to a file outside while the helper runs: every call either
    makes a new file of its own or refuses, and the outside file never changes."""
    root, out = under_tree(tmp_path)
    target, folder = root / "d" / "race.txt", root / "d"
    stop, done = threading.Event(), threading.Event()

    def racer():
        while not stop.is_set():
            for step in (lambda: target.symlink_to(out / "secret.txt"), target.unlink, target.touch, target.unlink):
                try:
                    step()
                except OSError:
                    pass
        done.set()

    t = threading.Thread(target=racer)
    t.start()
    try:
        for _ in range(300):
            try:
                write_new_under(root, ("d",), "race.txt", b"NEW")
            except FileExistsError:
                pass
    finally:
        stop.set()
        done.wait(10)
        t.join()
    assert (out / "secret.txt").read_bytes() == b"OUTSIDE" and _no_leftovers(folder)


def test_write_new_under_lets_exactly_one_of_two_writers_win(tmp_path):
    root, _ = under_tree(tmp_path)
    results = []
    gate = threading.Barrier(2)

    def writer(data):
        gate.wait(10)
        try:
            write_new_under(root, ("d",), "upload.bin", data)
            results.append("won")
        except FileExistsError:
            results.append("exists")

    threads = [threading.Thread(target=writer, args=(d,)) for d in (b"AAAA", b"BBBB")]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert sorted(results) == ["exists", "won"]
    assert (root / "d" / "upload.bin").read_bytes() in (b"AAAA", b"BBBB")


@pytest.mark.parametrize("bad", BAD_COMPONENTS)
@pytest.mark.parametrize("helper", ["new name", "new part", "copy src name", "copy src part", "copy dst name",
                                    "copy dst part"])
def test_the_new_helpers_refuse_what_is_not_a_single_path_component(tmp_path, helper, bad):
    root = tmp_path / "root"
    (root / "d").mkdir(parents=True)
    (root / "d" / "f").write_bytes(b"IN")
    (tmp_path / "abs").write_bytes(b"OUT")
    calls = {
        "new name": lambda: write_new_under(root, ["d"], bad, b"NEW"),
        "new part": lambda: write_new_under(root, ["d", bad], "f2", b"NEW"),
        "copy src name": lambda: copyfile_under(root, ["d"], bad, root, ["d"], "g"),
        "copy src part": lambda: copyfile_under(root, ["d", bad], "f", root, ["d"], "g"),
        "copy dst name": lambda: copyfile_under(root, ["d"], "f", root, ["d"], bad),
        "copy dst part": lambda: copyfile_under(root, ["d"], "f", root, ["d", bad], "g"),
    }
    with pytest.raises(ReadError) as err:
        calls[helper]()
    assert str(tmp_path) not in str(err.value)
    assert sorted(p.name for p in root.iterdir()) == ["d"] and sorted(p.name for p in (root / "d").iterdir()) == ["f"]
    assert (tmp_path / "abs").read_bytes() == b"OUT"


def test_copyfile_under_copies_between_two_roots(tmp_path):
    root, out = under_tree(tmp_path)
    copyfile_under(root, ("d", "e"), "f.txt", out, ("new", "sub"), "copy.txt")
    assert (out / "new" / "sub" / "copy.txt").read_bytes() == b"INSIDE"
    copyfile_under(root, ("d", "e"), "f.txt", out, ("new", "sub"), "copy.txt")  # replaces, as write_bytes_under does
    alias = tmp_path / "alias"
    alias.symlink_to(root)  # a root may be a link
    copyfile_under(alias, ("d", "e"), "f.txt", alias, ("d",), "dup.txt")
    assert (root / "d" / "dup.txt").read_bytes() == b"INSIDE"


@pytest.mark.parametrize(("parts", "name", "error"), [
    (("d",), "link.txt", NotARegularFile), (("d", "linkdir"), "secret.txt", ReadError), (("linkd", "e"), "f.txt", ReadError),
    (("d",), "dir.txt", ReadError), (("d",), "pipe.txt", NotARegularFile), (("d",), "big.txt", FileTooLarge),
    (("d",), "missing.txt", FileMissing),
])
def test_copyfile_under_refuses_a_bad_source_and_makes_no_copy(tmp_path, parts, name, error):
    root, out = under_tree(tmp_path)
    kind, val = _call_within(10, copyfile_under, root, parts, name, out, ("dest",), "copy.txt", max_bytes=50)
    assert kind == "err" and isinstance(val, error)
    assert str(tmp_path) not in str(val) and "OUTSIDE" not in str(val)
    assert not (out / "dest").exists()


def test_copyfile_under_stops_at_the_size_cap(tmp_path):
    root, out = under_tree(tmp_path)
    copyfile_under(root, ("d",), "big.txt", out, (), "ok.bin", max_bytes=100)
    assert (out / "ok.bin").read_bytes() == b"x" * 100
    with pytest.raises(FileTooLarge):
        copyfile_under(root, ("d",), "big.txt", out, (), "no.bin", max_bytes=99)
    assert not (out / "no.bin").exists()


@pytest.mark.parametrize("name", ["link.txt", "pipe.txt", "hard.txt"])
def test_copyfile_under_replaces_a_link_or_a_fifo_at_the_destination_and_writes_nothing_through_it(tmp_path, name):
    root, out = under_tree(tmp_path)
    os.link(out / "secret.txt", root / "d" / "hard.txt")
    before = outside_state(out)
    copyfile_under(root, ("d", "e"), "f.txt", root, ("d",), name)
    assert stat.S_ISREG((root / "d" / name).lstat().st_mode) and (root / "d" / name).read_bytes() == b"INSIDE"
    assert outside_state(out) == before


@pytest.mark.parametrize(("parts", "name"), [
    (("d", "linkdir"), "secret.txt"), (("linkd",), "new.txt"), (("d",), "dir.txt"),
])
def test_copyfile_under_refuses_a_link_in_the_destination_chain_and_a_folder_at_the_name(tmp_path, parts, name):
    root, out = under_tree(tmp_path)
    before = outside_state(out)
    with pytest.raises((ReadError, IsADirectoryError)):
        copyfile_under(root, ("d", "e"), "f.txt", root, parts, name)
    assert outside_state(out) == before and not (root / "d" / "new.txt").exists() and _no_leftovers(root / "d")


def test_copyfile_under_never_copies_a_file_from_outside_when_the_source_is_swapped_for_a_link(tmp_path):
    """A racer swaps the source between a real file and a link to a file outside. A copy holds the real bytes (or
    none, while the racer rewrites the file) or the call is refused; the outside bytes never reach the copy."""
    root, out = under_tree(tmp_path)
    src, dst_root = root / "d" / "e" / "swap.txt", tmp_path / "dst"
    dst_root.mkdir()
    stop, done = threading.Event(), threading.Event()

    def racer():
        while not stop.is_set():
            for step in (lambda: src.unlink(), lambda: src.symlink_to(out / "secret.txt"), lambda: src.unlink(),
                         lambda: src.write_bytes(b"INSIDE")):
                try:
                    step()
                except OSError:
                    pass
        done.set()

    src.write_bytes(b"INSIDE")
    t = threading.Thread(target=racer)
    t.start()
    try:
        for _ in range(300):
            try:
                copyfile_under(root, ("d", "e"), "swap.txt", dst_root, (), "copy.txt")
            except ReadError:
                continue
            assert (dst_root / "copy.txt").read_bytes() in (b"INSIDE", b"")  # b"": read while the racer rewrote it
    finally:
        stop.set()
        done.wait(10)
        t.join()
    assert (out / "secret.txt").read_bytes() == b"OUTSIDE"
