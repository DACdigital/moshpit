"""The temp folder of a test run (tools/tmpfolder.py, scripts/test.sh): where it goes, and what gets deleted.

Every folder here is a fake under this test's tmp_path. The real /dev/shm and /tmp are never a root.
"""

import fcntl
import os
import resource
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests.waiting import until
from tools import tmpfolder

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "test.sh"
HELPER = ROOT / "tools" / "tmpfolder.py"
GB = 1024**2  # in the kB of /proc/meminfo


def _exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class Machine:
    """Fake shared memory, disk and memory figures."""

    def __init__(self, base: Path) -> None:
        self.shm = base / "shm"
        self.disk = base / "disk"
        self.meminfo = base / "meminfo"
        for path in (self.shm, self.disk):
            path.mkdir()
        self.available(20)
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("CI", "TEST_TMP_CI_MEMORY", "PREPUSH_TMP_BASE", "PYTEST_ADDOPTS", "TEST_SH_WORKERS",
                                 "TEST_SH_TIMEOUT")}
        self.env.update(TEST_TMP_SHM_ROOT=str(self.shm), TEST_TMP_DISK_ROOT=str(self.disk),
                        TEST_TMP_MEMINFO=str(self.meminfo), TEST_TMP_GRACE="1", TEST_SH_IN_SCOPE="1")

    def available(self, gigabytes: int) -> None:
        self.meminfo.write_text(f"MemTotal: 1 kB\nMemAvailable: {gigabytes * GB} kB\n", encoding="utf-8")

    def run(self, *command: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(HELPER), *command], capture_output=True, text=True, timeout=60,
                              check=False, env={**self.env, **env})

    def where(self, **env: str) -> str:
        """"shm" or "disk": where the folder of a run went."""
        proc = self.run("sh", "-c", 'echo "$0"', "@TMP@", **env)
        assert proc.returncode == 0, proc.stderr
        return Path(proc.stdout.strip()).parent.name

    def folders(self) -> list[Path]:
        return sorted([*self.shm.glob("mpt-*"), *self.disk.glob("mpt-*")])


@pytest.fixture
def machine(tmp_path):
    return Machine(tmp_path)


@pytest.fixture
def started():
    """Processes to kill at the end, whatever the test did."""
    procs: list[subprocess.Popen] = []
    pidfiles: list[Path] = []
    yield procs, pidfiles
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    for pidfile in pidfiles:
        for pid in _pids(pidfile):
            if _alive(pid):
                os.kill(pid, signal.SIGKILL)


def _pids(pidfile: Path) -> list[int]:
    return [int(word) for word in pidfile.read_text().split()] if pidfile.exists() else []


def _alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] not in "ZX"
    except OSError:
        return False


@pytest.mark.parametrize("available,where", [(9, "disk"), (10, "shm")])
def test_little_free_memory_puts_the_folder_on_disk(machine, available, where):
    machine.available(available)
    assert machine.where() == where
    assert machine.folders() == []  # deleted after the run


ASKED = {"CI": "true", "TEST_TMP_CI_MEMORY": "1"}


@pytest.mark.parametrize("env,available,where", [
    ({}, 20, "shm"), ({"CI": "true"}, 20, "disk"), (ASKED, 20, "shm"), (ASKED, 9, "disk"),
], ids=["local", "ci", "ci job that asks for memory", "it asks and there is no room"])
def test_ci_keeps_the_folder_on_disk_unless_the_job_asks_for_memory(machine, env, available, where):
    machine.available(available)
    assert machine.where(**env) == where


def test_a_temp_base_from_the_caller_is_used_instead(machine, tmp_path):
    (tmp_path / "given").mkdir()
    assert machine.where(PREPUSH_TMP_BASE=str(tmp_path / "given")) == "given"


def test_unreadable_memory_figures_put_the_folder_on_disk(machine):
    machine.meminfo.write_text("nothing\n", encoding="utf-8")
    assert machine.where() == "disk"


def test_each_run_in_memory_raises_what_the_next_one_needs(machine, started):
    procs, _ = started
    for _ in range(2):  # 20 GB available: 10 and 16 are enough, 22 is not
        procs.append(subprocess.Popen([sys.executable, str(HELPER), "sleep", "300"], env=machine.env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        expected = len(procs)
        until(lambda: len(list(machine.shm.glob("mpt-*/.run"))) == expected, "the run has its folder")
    assert machine.where() == "disk"
    assert len(list(machine.shm.glob("mpt-*"))) == 2  # the running runs' folders stayed through two later starts
    assert machine.where(TEST_TMP_MEMINFO=_meminfo(machine, 22)) == "shm"


def test_a_run_waits_while_another_one_looks_at_the_memory_and_creates_its_folder(machine, started):
    procs, _ = started
    with open(machine.shm / f".mpt-lock-{os.getuid()}", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        proc = subprocess.Popen([sys.executable, str(HELPER), "true"], env=machine.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        procs.append(proc)
        waiter = f" {proc.pid} "
        until(lambda: any("->" in line and waiter in line for line in Path("/proc/locks").read_text().splitlines())
              or proc.poll() is not None, "the run waits for the lock or has ended")
        assert proc.poll() is None and machine.folders() == []

    assert proc.wait(timeout=30) == 0


def _meminfo(machine: Machine, gigabytes: int) -> str:
    path = machine.meminfo.with_name(f"meminfo{gigabytes}")
    path.write_text(f"MemAvailable: {gigabytes * GB} kB\n", encoding="utf-8")
    return str(path)


# A fake `uv` for scripts/test.sh: writes into the temp folder, starts a child in its own session, and hangs.
HANGING_UV = """for arg in "$@"; do case "$arg" in --basetemp=*) base="${arg#--basetemp=}" ;; esac; done
mkdir -p "$base/t0" && echo data > "$base/t0/file"
setsid sh -c 'trap "" TERM HUP; echo $$ >> "$PIDS"; exec sleep 300' &
echo $$ >> "$PIDS"
exec sleep 300"""


def _start_test_sh(machine: Machine, tmp_path: Path, started) -> tuple[subprocess.Popen, Path]:
    procs, pidfiles = started
    _exe(tmp_path / "bin" / "uv", HANGING_UV)
    pids = tmp_path / f"pids{len(pidfiles)}"
    env = {**machine.env, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "PIDS": str(pids)}
    proc = subprocess.Popen(["bash", str(SCRIPT), "tests/test_x.py"], env=env, start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL))
    procs.append(proc)
    pidfiles.append(pids)
    until(lambda: len(_pids(pids)) == 2, "the fake test run and its child have started")
    return proc, pids


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP], ids=["term", "hup"])
def test_a_stopped_run_leaves_no_folder_and_no_test_process(machine, tmp_path, started, signum):
    proc, pids = _start_test_sh(machine, tmp_path, started)
    assert [p.parent for p in machine.folders()] == [machine.shm]

    proc.send_signal(signum)

    assert proc.wait(timeout=30) == -signum
    assert machine.folders() == []
    assert not any(_alive(pid) for pid in _pids(pids))


def test_a_finished_run_leaves_no_process_and_keeps_the_exit_code(machine, tmp_path, started):
    _, pidfiles = started
    pids = tmp_path / "pids"
    pidfiles.append(pids)
    proc = machine.run("sh", "-c", 'sleep 300 >/dev/null 2>&1 & echo $! > "$PIDS"; exit 7', PIDS=str(pids))
    assert proc.returncode == 7, proc.stderr
    assert machine.folders() == []
    assert not any(_alive(pid) for pid in _pids(pids))


def test_the_next_start_deletes_the_folder_of_a_killed_run(machine, tmp_path, started):
    proc, pids = _start_test_sh(machine, tmp_path, started)
    (folder,) = machine.folders()
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=30)
    for pid in _pids(pids):
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)
    until(lambda: not any(_alive(pid) for pid in _pids(pids)), "the killed run is gone")
    assert folder.exists()

    machine.where()

    assert machine.folders() == []


def test_a_folder_that_a_process_still_uses_stays(machine, tmp_path, started):
    procs, _ = started
    folder = _fake_folder(machine.shm / "mpt-orphaned", _dead_mark())
    procs.append(subprocess.Popen(["sleep", "300"], cwd=folder / "pt"))

    machine.where()

    assert (folder / "pt" / "file").exists()


def _boot() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _start(pid: int) -> str:
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]


def _mark(boot: str, pid: int, start: str, namespace: str = "") -> str:
    return f"moshpit-test-tmp\n{boot}\n{pid} {start} {namespace or os.readlink('/proc/self/ns/pid')}\n"


def _dead_mark() -> str:
    return _mark(_boot(), os.getpid(), "1")  # our pid, another start time: a reused process id


def _fake_folder(path: Path, mark: str | None, *, age_days: int = 0) -> Path:
    (path / "pt").mkdir(parents=True)
    (path / "pt" / "file").write_text("data\n", encoding="utf-8")
    if mark is not None:
        (path / ".run").write_text(mark, encoding="utf-8")
    if age_days:
        old = path.stat().st_mtime - age_days * 86400
        os.utime(path, (old, old))
    return path


@pytest.mark.parametrize("name,mark,age,stays", [
    ("mpt-deadpid0", lambda: _dead_mark(), 0, False),
    ("mpt-oldboot0", lambda: _mark("another-boot", os.getpid(), _start(os.getpid())), 0, False),
    ("mpt-running0", lambda: _mark(_boot(), os.getpid(), _start(os.getpid())), 9, True),
    # a run we cannot see (a container that shares the folder): its process ids mean nothing here
    ("mpt-otherns0", lambda: _mark(_boot(), os.getpid(), "1", "pid:[1]"), 9, True),
    ("mpt-nomark00", lambda: None, 0, True),
    ("mpt-nomark00", lambda: None, 9, True),  # no mark and not empty: not provably ours
    ("mpt-foreign0", lambda: _dead_mark().replace("moshpit-test-tmp", "another-tool"), 9, True),
    ("other-folder", lambda: _dead_mark(), 9, True),
    ("mpt-deadpid0-repo", lambda: _dead_mark(), 9, True),
], ids=["reused pid", "other boot", "running", "other pid namespace", "new, no mark", "old, no mark", "foreign mark", "other name", "longer name"])
def test_only_the_marked_folder_of_a_gone_run_is_deleted(machine, name, mark, age, stays):
    folder = _fake_folder(machine.disk / name, mark(), age_days=age)

    machine.where()

    assert (folder / "pt" / "file").exists() is stays
    assert folder.exists() is stays


@pytest.mark.parametrize("age,stays", [(0, True), (2, False)], ids=["new", "old"])
def test_an_empty_folder_without_a_mark_goes_after_a_day(machine, age, stays):
    folder = machine.shm / "mpt-empty000"
    folder.mkdir()
    if age:
        old = folder.stat().st_mtime - age * 86400
        os.utime(folder, (old, old))

    machine.where()

    assert folder.exists() is stays


def test_a_link_with_our_name_is_not_followed(machine, tmp_path):
    target = _fake_folder(tmp_path / "precious", _dead_mark())
    link = machine.shm / "mpt-alink000"
    link.symlink_to(target, target_is_directory=True)

    machine.where()

    assert link.is_symlink() and (target / "pt" / "file").exists()


def test_a_link_with_our_name_is_not_counted_as_a_run(machine, tmp_path):
    target = _fake_folder(tmp_path / "running", _mark(_boot(), os.getpid(), _start(os.getpid())))
    (machine.shm / "mpt-alink000").symlink_to(target, target_is_directory=True)
    machine.available(10)  # enough for one run in memory, not for two

    assert machine.where() == "shm"


def test_a_linked_mark_is_no_mark(machine, tmp_path):
    (tmp_path / "mark").write_text(_dead_mark(), encoding="utf-8")
    folder = _fake_folder(machine.shm / "mpt-linkmark", None, age_days=9)
    (folder / ".run").symlink_to(tmp_path / "mark")

    machine.where()

    assert (folder / "pt" / "file").exists()


def test_links_inside_a_deleted_folder_are_removed_and_their_targets_stay(machine, tmp_path):
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "keep").write_text("x\n", encoding="utf-8")
    precious.chmod(0o500)
    folder = _fake_folder(machine.shm / "mpt-haslinks", _dead_mark())
    (folder / "pt" / "dirlink").symlink_to(precious, target_is_directory=True)
    (folder / "pt" / "filelink").symlink_to(precious / "keep")
    locked = folder / "pt" / "locked"  # a test may leave a folder that nobody can read or write
    locked.mkdir()
    (locked / "file").write_text("x\n", encoding="utf-8")
    locked.chmod(0)

    machine.where()

    assert not folder.exists()
    assert (precious / "keep").read_text(encoding="utf-8") == "x\n"
    assert stat.S_IMODE(precious.stat().st_mode) == 0o500
    precious.chmod(0o700)


def test_a_folder_that_cannot_be_emptied_keeps_its_mark_for_the_next_start(machine):
    folder = _fake_folder(machine.shm / "mpt-toodeep0", _dead_mark())
    deep = folder / "pt" / Path(*["d"] * 100)
    deep.mkdir(parents=True)
    proc = subprocess.run(  # too few open files to walk down the whole tree
        [sys.executable, str(HELPER), "true"], env=machine.env, capture_output=True, text=True, timeout=60,
        check=False, preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (40, 40)),
    )
    assert proc.returncode == 0, proc.stderr
    assert deep.parent.exists() and (folder / ".run").exists()

    machine.where()

    assert not folder.exists()


def _changed(info: os.stat_result, *, uid: int | None = None, device: int | None = None) -> os.stat_result:
    values = list(info)
    values[2] = info.st_dev if device is None else device
    values[4] = info.st_uid if uid is None else uid
    return os.stat_result(values)


# Another user's files and a mounted file system need root to make, so the answer of one os call is changed instead.


def test_a_folder_of_another_user_is_left_alone(machine, monkeypatch):
    folder = _fake_folder(machine.shm / "mpt-otheruid", _dead_mark())
    real = os.lstat

    def lstat(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        return _changed(info, uid=info.st_uid + 1) if os.fspath(path) == str(folder) else info

    monkeypatch.setattr(os, "lstat", lstat)
    tmpfolder.sweep(machine.shm)

    assert (folder / "pt" / "file").exists()


def test_a_mark_of_another_user_is_no_mark(machine, monkeypatch):
    folder = _fake_folder(machine.shm / "mpt-othermrk", _dead_mark())
    real = os.fstat

    def fstat(fd):
        info = real(fd)
        return _changed(info, uid=info.st_uid + 1) if stat.S_ISREG(info.st_mode) else info

    monkeypatch.setattr(os, "fstat", fstat)
    tmpfolder.sweep(machine.shm)

    assert (folder / "pt" / "file").exists()


def test_another_file_system_inside_a_dead_folder_is_kept_and_so_is_the_mark(machine, monkeypatch):
    folder = _fake_folder(machine.shm / "mpt-mounted0", _dead_mark())
    mounted = folder / "mounted"  # directly below the folder: nothing else would notice that it was skipped
    mounted.mkdir()
    (mounted / "keep").write_text("x\n", encoding="utf-8")
    inode = mounted.stat().st_ino
    real = os.fstat

    def fstat(fd):
        info = real(fd)
        return _changed(info, device=info.st_dev + 1) if info.st_ino == inode else info

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", fstat)
        tmpfolder.sweep(machine.shm)

    assert (mounted / "keep").exists()
    assert (folder / ".run").exists()  # the next start tries again, when it may be unmounted
    tmpfolder.sweep(machine.shm)
    assert not folder.exists()


def test_little_free_space_in_shared_memory_puts_the_folder_on_disk(machine, monkeypatch):
    real = os.statvfs

    def statvfs(path):
        values = list(real(path))
        values[1], values[4] = 4096, 1024  # f_frsize, f_bavail: 4 MB free
        return os.statvfs_result(values)

    monkeypatch.setattr(os, "statvfs", statvfs)
    path, where = tmpfolder.make(machine.env)
    tmpfolder.remove_tree(path)

    assert path.parent == machine.disk and "free in" in where


def test_a_closed_error_stream_leaves_no_folder(machine):
    read, write = os.pipe()
    os.close(read)  # every write to the pipe now fails
    try:
        subprocess.run([sys.executable, str(HELPER), "true"], env=machine.env, stdout=subprocess.DEVNULL,
                       stderr=write, timeout=60, check=False)
    finally:
        os.close(write)
    assert machine.folders() == []


@pytest.mark.parametrize("args,addopts", [(["--basetemp=/x"], ""), (["--basetemp", "/x"], ""), ([], "--basetemp=/x")],
                         ids=["one word", "two words", "PYTEST_ADDOPTS"])
def test_a_basetemp_from_the_caller_wins(machine, tmp_path, args, addopts):
    _exe(tmp_path / "bin" / "uv", 'echo "$*"')
    env = {**machine.env, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "PYTEST_ADDOPTS": addopts}
    proc = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.count("--basetemp") == len([a for a in args if a.startswith("--basetemp")])
    assert "temp folder" not in proc.stderr


def test_test_sh_says_where_the_temp_folder_is_and_hands_it_to_pytest(machine, tmp_path):
    _exe(tmp_path / "bin" / "uv", 'echo "$*"')
    env = {**machine.env, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0, proc.stderr
    path = proc.stderr.split("temp folder in memory: ")[1].split()[0]
    assert f"--basetemp={path}/pt" in proc.stdout.split()
    assert not Path(path).exists()


TWO_TESTS = """
def _sibling(tmp_path):
    path = tmp_path.parent / f"{tmp_path.name}-repo"
    path.mkdir()


def test_passes(tmp_path):
    _sibling(tmp_path)


def test_fails(tmp_path):
    _sibling(tmp_path)
    assert False
"""


def test_the_folders_of_a_passed_test_go_and_those_of_a_failed_test_stay(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    shutil.copy(ROOT / "pyproject.toml", work / "pyproject.toml")
    (work / "test_two.py").write_text(TWO_TESTS, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT), "MOSHPIT_GUARDED_GIT_CONFIG": str(tmp_path / "no-such-config")}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "tests.conftest", "--rootdir", str(work),
         "-c", str(work / "pyproject.toml"), f"--basetemp={tmp_path / 'pt'}", str(work / "test_two.py")],
        cwd=work, capture_output=True, text=True, timeout=60, check=False, env=env,
    )
    assert "1 failed, 1 passed" in proc.stdout, proc.stdout + proc.stderr
    left = sorted(p.name for p in (tmp_path / "pt").iterdir()
                  if p.name.startswith(("test_passes", "test_fails")) and not p.is_symlink())
    assert left == ["test_fails0", "test_fails0-repo", "test_fails0-user-config"]
