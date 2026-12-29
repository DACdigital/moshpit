"""The moshpit-owned push mirror: create, check on every open, and the two locks. Everything lives in a tmp data dir;
no agent clone, no network, no real ssh. A refusal carries a category and a fixed text with no host path in it."""

import fcntl
import hashlib
import json
import os
import shutil
import stat
import threading
from pathlib import Path

import pytest

from moshpit import gitsafe, mirror, mirror_remote, sandbox
from moshpit.flow.gitio import REPO_LOCK
from tests.open_files import nothing_new_left_open
from tests.test_mirror_remote import KEY_LINE
from tests.waiting import until

PID = "toy"
MAIN = "main"


@pytest.fixture(autouse=True)
def _isolated_git_env(tmp_path, monkeypatch):
    """The base has no git isolation fixture: a temp HOME and no system or global git config."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def data(tmp_path) -> Path:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    return d


@pytest.fixture
def made(data) -> Path:
    return mirror.create(data, PID, MAIN, repo_path=None)


def mirrors_of(data: Path) -> Path:
    return data / "mirrors"


def run(m: Path, *args, **kw):
    return gitsafe.run_mirror(m, *args, **kw)


# ---------------------------------------------------------------- the hand-built skeleton is a real repo


def test_the_runner_accepts_the_skeleton_empty_and_after_a_ref(made):
    assert run(made, "rev-parse", "--is-bare-repository").stdout.strip() == "true"
    assert run(made, "symbolic-ref", "HEAD").stdout.strip() == f"refs/heads/{MAIN}"
    assert run(made, "fsck", "--strict").returncode == 0
    tree = run(made, "mktree", input="").stdout.strip()
    assert run(made, "update-ref", "refs/moshpit/probe", tree).returncode == 0
    assert run(made, "rev-parse", "--verify", refs=["refs/moshpit/probe"]).stdout.strip() == tree
    assert run(made, "fsck", "--strict").returncode == 0


def test_the_config_is_the_fixed_constant_and_the_check_file_records_its_hash(made, data):
    assert (made / "config").read_bytes() == mirror.CONFIG
    check = json.loads((mirrors_of(data) / f"{PID}.check").read_text())
    assert check == {"config_sha256": hashlib.sha256(mirror.CONFIG).hexdigest(), "main_branch": MAIN}


def test_no_hooks_dir_and_the_modes_are_private(made, data):
    assert not (made / "hooks").exists()
    for p in (mirrors_of(data), made):
        assert stat.S_IMODE(os.lstat(p).st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(made / "config").st_mode) == 0o600
    assert stat.S_IMODE(os.lstat(mirrors_of(data) / f"{PID}.check").st_mode) == 0o600


def test_a_new_mirror_checks_ok_and_is_where_the_spec_says(made, data):
    assert made == mirrors_of(data) / f"{PID}.git" == mirror.mirror_path(data, PID)
    assert mirror.status(data, PID, MAIN) == mirror.Status("ok", None)


# ---------------------------------------------------------------- one table: every refusal category has a row


def _tamper(rel_path, content=b"/fake/elsewhere\n"):
    def go(data, m):
        p = m / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    return go


def _replace_with_symlink(data, m):
    real = m.with_name("real.git")
    shutil.move(m, real)
    m.symlink_to(real)


def _chmod(data, m):
    m.chmod(0o750)


def _drop_check(data, m):
    (mirrors_of(data) / f"{PID}.check").unlink()


def _write_check(**changes):
    def go(data, m):
        p = mirrors_of(data) / f"{PID}.check"
        doc = json.loads(p.read_text())
        doc.update(changes)
        p.write_text(json.dumps(doc))
    return go


def _garble_check(data, m):
    (mirrors_of(data) / f"{PID}.check").write_text("{not json")


def _non_utf8_check(data, m):
    (mirrors_of(data) / f"{PID}.check").write_bytes(b"\xff\xfe\x00")


def _symlink_check(data, m):
    p = mirrors_of(data) / f"{PID}.check"
    real = data / "elsewhere.check"
    shutil.move(p, real)
    p.symlink_to(real)


def _append_config(data, m):
    with (m / "config").open("a") as f:
        f.write("[filter \"x\"]\n\tclean = /fake/program\n")


def _symlink_config(data, m):
    real = data / "elsewhere.config"
    shutil.move(m / "config", real)
    (m / "config").symlink_to(real)


def _config_is_a_pipe(data, m):
    (m / "config").unlink()
    os.mkfifo(m / "config", 0o600)


def _other_head(data, m):
    (m / "HEAD").write_text("ref: refs/heads/other\n")


def _config_not_a_file(data, m):
    """Root reads a mode-0 file, so the row does not use the mode: a directory in the place of the file is unreadable
    for every user."""
    (m / "config").unlink()
    (m / "config").mkdir()


# (id, category, arrange(data, mirror))
STATUS_ROWS = [
    ("symlink-mirror", "symlink", _replace_with_symlink),
    ("owner-or-mode", "owner_or_mode", _chmod),
    ("commondir", "commondir", _tamper("commondir")),
    ("alternates", "alternates", _tamper("objects/info/alternates")),
    ("grafts", "grafts", _tamper("info/grafts")),
    ("shallow", "shallow", _tamper("shallow")),
    ("attributes", "attributes", _tamper("info/attributes")),
    ("replace", "replace", _tamper("refs/replace/" + "a" * 40)),
    ("config-edited", "config_hash", _append_config),
    ("check-file-missing", "config_hash", _drop_check),
    ("check-records-other-hash", "config_hash", _write_check(config_sha256="0" * 64)),
    ("head-moved", "config_hash", _other_head),
    ("config-symlink", "symlink", _symlink_config),
    ("check-symlink", "symlink", _symlink_check),
    ("check-garbled", "unreadable", _garble_check),
    ("check-not-utf8", "unreadable", _non_utf8_check),
    ("config-not-a-file", "unreadable", _config_not_a_file),
    ("main-branch-changed", "main_branch_changed", _write_check(main_branch="trunk")),
    ("config-is-a-pipe", "unreadable", _config_is_a_pipe),
    ("check-hash-not-text", "unreadable", _write_check(config_sha256=1)),
    ("check-main-not-text", "unreadable", _write_check(main_branch=1)),
]


def _refusal(call) -> mirror.MirrorUnavailable:
    with pytest.raises(mirror.MirrorUnavailable) as e:
        call()
    return e.value


def _no_host_path(err: mirror.MirrorUnavailable, tmp_path: Path):
    text = str(err)
    assert text == mirror.MESSAGES[err.category]
    assert str(tmp_path) not in text and "/" not in text and "tmp" not in text.lower()


@pytest.mark.parametrize("name,category,arrange", STATUS_ROWS, ids=[r[0] for r in STATUS_ROWS])
def test_a_tampered_mirror_is_refused_with_its_category(name, category, arrange, made, data, tmp_path):
    arrange(data, made)
    st = mirror.status(data, PID, MAIN)
    assert (st.state, st.category) == ("refused", category)
    err = _refusal(lambda: mirror.opened(data, PID, MAIN).__enter__())
    assert err.category == category and err.state == "refused"
    _no_host_path(err, tmp_path)


def test_a_project_without_a_mirror_is_missing(data, tmp_path):
    assert mirror.status(data, PID, MAIN) == mirror.Status("missing", "missing")
    err = _refusal(lambda: mirror.opened(data, PID, MAIN).__enter__())
    assert (err.state, err.category) == ("missing", "missing")
    _no_host_path(err, tmp_path)


BAD_IDS = ["", "a/b", "..", "a.b", "x" * 65, "a b", "é", "a\n", "/abs"]
BAD_BRANCHES = ["", "-x", "a b", "a..b", "x.lock", "/a", "a//b", "a\n", "é"]


@pytest.mark.parametrize("bad", BAD_IDS)
def test_a_project_id_that_is_not_path_safe_refuses_every_call(bad, data, tmp_path):
    calls = [lambda: mirror.create(data, bad, MAIN, repo_path=None), lambda: mirror.mirror_path(data, bad),
             lambda: mirror.opened(data, bad, MAIN).__enter__(), lambda: mirror.locks(data, bad).__enter__()]
    for call in calls:
        err = _refusal(call)
        assert err.category == "bad_project_id"
        _no_host_path(err, tmp_path)
    assert mirror.status(data, bad, MAIN) == mirror.Status("refused", "bad_project_id")
    assert not mirrors_of(data).exists()


@pytest.mark.parametrize("bad", BAD_BRANCHES)
def test_a_main_branch_name_outside_the_allow_list_is_refused(bad, data, made, tmp_path):
    other = "other"
    assert _refusal(lambda: mirror.create(data, other, bad, repo_path=None)).category == "bad_main_branch"
    assert not (mirrors_of(data) / f"{other}.git").exists()
    assert mirror.status(data, PID, bad) == mirror.Status("refused", "bad_main_branch")


def _exists(data):
    mirror.create(data, PID, MAIN, repo_path=None)
    return PID, {}


def _leftover(data):
    mirrors_of(data).mkdir(mode=0o700)
    (mirrors_of(data) / f"{PID}.git.tmp").mkdir()
    return PID, {}


def _dir_under_repo(data):
    return PID, {"repo_path": data.parent}


def _repo_under_dir(data):
    (data / "repo").mkdir()
    return PID, {"repo_path": data / "repo"}


def _repo_is_dir(data):
    return PID, {"repo_path": data}


def _repo_symlink_to_dir(data):
    link = data.parent / "alias"
    link.symlink_to(data)
    return PID, {"repo_path": link}


def _data_dir_is_a_symlink(data):
    link = data.parent / "datalink"
    link.symlink_to(data)
    return PID, {"data_dir": link}


def _mirrors_is_a_symlink(data):
    (data / "elsewhere").mkdir(mode=0o700)
    mirrors_of(data).symlink_to(data / "elsewhere")
    return PID, {}


def _mirrors_has_a_wide_mode(data):
    mirrors_of(data).mkdir()
    mirrors_of(data).chmod(0o755)
    return PID, {}


def _mirrors_is_a_file(data):
    mirrors_of(data).write_text("")
    return PID, {}


def _data_dir_is_absent(data):
    return PID, {"data_dir": data / "none"}


def _check_is_a_dir(data):
    """The build fails at its last step but one, after the check tmp file is written."""
    mirrors_of(data).mkdir(mode=0o700)
    (mirrors_of(data) / f"{PID}.check").mkdir()
    return PID, {}


CREATE_ROWS = [
    ("data-dir-absent", "missing", _data_dir_is_absent),
    ("check-is-a-dir", "unreadable", _check_is_a_dir),
    ("mirrors-symlink", "symlink", _mirrors_is_a_symlink),
    ("mirrors-wide-mode", "owner_or_mode", _mirrors_has_a_wide_mode),
    ("mirrors-is-a-file", "unreadable", _mirrors_is_a_file),
    ("data-dir-symlink", "symlink", _data_dir_is_a_symlink),
    ("exists", "exists", _exists),
    ("leftover-tmp", "leftover_tmp", _leftover),
    ("data-dir-under-repo", "path_overlap", _dir_under_repo),
    ("repo-under-data-dir", "path_overlap", _repo_under_dir),
    ("repo-is-data-dir", "path_overlap", _repo_is_dir),
    ("repo-symlink-to-data-dir", "path_overlap", _repo_symlink_to_dir),
]


@pytest.mark.parametrize("name,category,arrange", CREATE_ROWS, ids=[r[0] for r in CREATE_ROWS])
def test_create_refuses_what_it_must_and_changes_nothing(name, category, arrange, data, tmp_path):
    pid, kw = arrange(data)
    kw.setdefault("repo_path", None)
    data_arg = kw.pop("data_dir", data)

    def listing():  # the lock file is the one expected leftover of a refused create
        return sorted(str(p.relative_to(data)) for p in data.rglob("*") if p.suffix != ".lock")

    before = listing()
    err = _refusal(lambda: mirror.create(data_arg, pid, MAIN, **kw))
    assert err.category == category
    _no_host_path(err, tmp_path)
    assert listing() == before  # nothing created or removed


def test_a_failure_while_building_cleans_up_and_leaks_no_path(data, tmp_path):
    """A directory where the build wants to unlink its own check tmp file makes it fail halfway, after the tmp mirror
    exists: the tmp build is removed (a retry is not blocked) and the error is the fixed text, not an OSError."""
    mirrors_of(data).mkdir(mode=0o700)
    (mirrors_of(data) / f"{PID}.check.tmp").mkdir()
    err = _refusal(lambda: mirror.create(data, PID, MAIN, repo_path=None))
    assert err.category == "unreadable"
    _no_host_path(err, tmp_path)
    assert not (mirrors_of(data) / f"{PID}.git.tmp").exists() and not (mirrors_of(data) / f"{PID}.git").exists()
    (mirrors_of(data) / f"{PID}.check.tmp").rmdir()
    assert mirror.create(data, PID, MAIN, repo_path=None).is_dir()


def test_a_mirrors_dir_that_cannot_be_made_leaks_no_path(tmp_path):
    """A data dir so deep that `<data>/mirrors` is over the path limit: the mkdir fails for every user, root too."""
    deep = tmp_path
    limit = os.pathconf(tmp_path, "PC_PATH_MAX") - 1  # the NUL byte
    while limit - len(os.fsencode(deep)) > 5:
        deep = deep / ("d" * min(200, limit - len(os.fsencode(deep)) - 5))
    deep.mkdir(parents=True)
    err = _refusal(lambda: mirror.create(deep, PID, MAIN, repo_path=None))
    assert err.category == "unreadable"
    _no_host_path(err, tmp_path)


def test_a_check_file_over_the_size_cap_is_unreadable_even_when_it_is_valid_json(made, data):
    p = mirrors_of(data) / f"{PID}.check"
    p.write_text(p.read_text() + " " * 5000)
    assert mirror.status(data, PID, MAIN) == mirror.Status("refused", "unreadable")


def test_an_existing_lock_file_with_a_wide_mode_is_narrowed(made, data):
    lock = mirror.lock_path(data, PID)
    lock.chmod(0o666)
    with mirror.locks(data, PID):
        assert stat.S_IMODE(os.lstat(lock).st_mode) == 0o600


def test_a_relative_data_dir_is_refused_and_nothing_is_built(data, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    err = _refusal(lambda: mirror.create(Path("data"), PID, MAIN, repo_path=None))
    assert err.category == "unreadable"
    assert not mirrors_of(data).exists()


def test_a_check_tmp_file_left_by_a_crash_does_not_block_create(data):
    mirrors_of(data).mkdir(mode=0o700)
    (mirrors_of(data) / f"{PID}.check.tmp").write_text("half")
    assert mirror.create(data, PID, MAIN, repo_path=None).is_dir()
    assert mirror.status(data, PID, MAIN).state == "ok"


def test_a_lock_file_that_is_a_pipe_is_refused(made, data):
    lock = mirror.lock_path(data, PID)
    lock.unlink()
    os.mkfifo(lock, 0o600)
    assert _refusal(lambda: mirror.locks(data, PID).__enter__()).category == "owner_or_mode"
    assert _repo_lock_free()


def test_the_locks_leave_no_open_file_behind(made, data):
    with nothing_new_left_open():
        for _ in range(5):
            with mirror.opened(data, PID, MAIN):
                pass


def test_a_repo_beside_the_data_dir_is_fine(data, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    assert mirror.create(data, PID, MAIN, repo_path=repo).is_dir()


def test_every_category_has_a_message_and_a_row_in_the_tables():
    covered = {r[1] for r in STATUS_ROWS} | {r[1] for r in CREATE_ROWS} | {"missing", "bad_project_id",
                                                                           "bad_main_branch", "task_main_branch",
                                                                           "long_main_branch", "nested", "stopped"} | {
        "host_key", "bad_remote", "bad_ref", "missing_ref", "moved", "main_pending", "no_server_main", "remote_failed", "bad_path", "bad_key", "bad_timeout",
        "git_failed", "git_too_old"} | {  # the network side and the runner: tests/test_mirror_remote.py
        "no_sandbox", "agent_repo", "push_keys", "no_branch", "main_set", "import_failed",
        "bad_task_id", "no_main", "no_task_branch", "not_fast_forward", "no_common_history"} | {  # tests/test_mirror_import.py
        "not_waiting", "sha_mismatch", "too_large",
        "not_recorded", "main_not_recorded", "plan_is_main"}  # tests/test_mirror_setup.py, tests/test_push_plan.py
    assert covered == set(mirror.MESSAGES)


# ---------------------------------------------------------------- the runner's refusals carry a category


GITSAFE_ROWS = [r for r in STATUS_ROWS if r[0] in ("symlink-mirror", "owner-or-mode", "commondir", "alternates",
                                                    "grafts", "shallow", "attributes", "replace")]


@pytest.mark.parametrize("name,category,arrange", GITSAFE_ROWS, ids=[r[0] for r in GITSAFE_ROWS])
def test_the_runner_names_the_category_so_no_caller_parses_text(name, category, arrange, made, data):
    arrange(data, made)
    with pytest.raises(gitsafe.MirrorRefused) as e:
        gitsafe.check_mirror(made)
    assert e.value.category == category


def test_the_runner_names_missing_and_unreadable(data):
    with pytest.raises(gitsafe.MirrorRefused) as e:
        gitsafe.check_mirror(data / "mirrors" / "none.git")
    assert e.value.category == "missing"
    with pytest.raises(gitsafe.MirrorRefused) as e:
        gitsafe.check_mirror("relative/path.git")
    assert e.value.category == "unreadable"


def test_a_refused_host_key_has_a_category_too():
    assert gitsafe.HostKeyNotTrusted("x").category == "host_key"


# ---------------------------------------------------------------- the locks (spec 4.8: the file lock, never REPO_LOCK)


def _in_thread(fn):
    out = []
    t = threading.Thread(target=lambda: out.append(fn()))
    t.start()
    t.join(30)
    assert not t.is_alive()
    return out[0]


def _repo_lock_free() -> bool:
    def probe():
        if REPO_LOCK.acquire(blocking=False):
            REPO_LOCK.release()
            return True
        return False
    return _in_thread(probe)


def _flock_free(lock_file: Path) -> bool:
    fd = os.open(lock_file, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(fd)
    return True


def test_the_lock_file_is_beside_the_mirror_not_in_it_and_private(made, data):
    with mirror.locks(data, PID):
        lock = mirrors_of(data) / f"{PID}.lock"
        assert lock.is_file() and not lock.is_relative_to(made)
        assert stat.S_IMODE(os.lstat(lock).st_mode) == 0o600
        assert lock == mirror.lock_path(data, PID)


def test_inside_the_locks_the_file_lock_is_held_and_the_repo_lock_is_free(made, data):
    lock = mirror.lock_path(data, PID)
    with mirror.locks(data, PID):
        assert _repo_lock_free()
        assert not _flock_free(lock)
    assert _flock_free(lock)


def test_the_flock_and_repo_lock_are_released_when_the_body_raises(made, data):
    with pytest.raises(RuntimeError, match="boom"), mirror.locks(data, PID):
        raise RuntimeError("boom")
    assert _repo_lock_free()
    assert _flock_free(mirror.lock_path(data, PID))


def test_who_waits_for_a_mirror_leaves_the_repo_lock_free(made, data):
    """Another process (`mirror setup`) can hold the file lock for minutes. A thread that waits for it must not hold
    REPO_LOCK, which every project shares."""
    lock = mirror.lock_path(data, PID)
    outside = os.open(lock, os.O_RDWR)
    fcntl.flock(outside, fcntl.LOCK_EX)
    started, entered = threading.Event(), threading.Event()

    def worker():
        started.set()
        with mirror.locks(data, PID):
            entered.set()

    t = threading.Thread(target=worker)
    t.start()
    try:
        assert started.wait(30) and not entered.wait(0.3)
        assert _repo_lock_free()
    finally:
        fcntl.flock(outside, fcntl.LOCK_UN)
        os.close(outside)
        assert entered.wait(30), "the worker got the lock after the outside holder left"
        t.join(30)
    assert _flock_free(lock)


@pytest.mark.parametrize("take", [mirror.locks, mirror.push_lock], ids=["mirror lock", "push lock"])
def test_a_stop_ends_the_wait_for_a_lock_and_leaves_none_behind(made, data, take):
    stop, waiting = threading.Event(), threading.Event()

    def wait():
        with sandbox.stoppable(stop):
            waiting.set()
            return _refusal(lambda: take(data, PID).__enter__()).category
    with take(data, PID):
        out: list = []
        t = threading.Thread(target=lambda: out.append(wait()), daemon=True)
        t.start()
        assert waiting.wait(30)
        t.join(0.3)
        assert t.is_alive()  # it waits while nobody stops it
        stop.set()
        t.join(30)
        assert out == ["stopped"]
    with sandbox.stoppable(threading.Event()), take(data, PID):
        pass


def test_the_mirrors_of_two_projects_do_not_wait_for_each_other(made, data):
    def other():
        with mirror.locks(data, "other"):
            return True

    with mirror.locks(data, PID):
        assert _in_thread(other)


def _push_lock_file(data: Path) -> Path:
    return mirrors_of(data) / f"{PID}.push.lock"


def test_the_push_lock_leaves_the_repo_locks_free_and_ends_with_its_block(made, data):
    """It is held across the network, so nothing that commits may wait for it."""
    with mirror.push_lock(data, PID):
        assert stat.S_IMODE(os.lstat(_push_lock_file(data)).st_mode) == 0o600
        assert not _flock_free(_push_lock_file(data))
        assert _repo_lock_free()
        with mirror.locks(data, PID):  # the order: push lock, then the mirror's lock
            assert not _flock_free(_push_lock_file(data))
        assert _repo_lock_free() and not _flock_free(_push_lock_file(data))
    with pytest.raises(RuntimeError, match="boom"), mirror.push_lock(data, PID):
        raise RuntimeError("boom")
    assert _flock_free(_push_lock_file(data))


def test_a_second_push_waits_for_the_first(made, data):
    entered, started = threading.Event(), threading.Event()

    def second():
        started.set()
        with mirror.push_lock(data, PID):
            entered.set()

    t = threading.Thread(target=second)
    with mirror.push_lock(data, PID):
        t.start()
        assert started.wait(30)
        assert not entered.wait(0.3)
    assert entered.wait(30)
    t.join(30)


def test_pushes_of_two_projects_do_not_wait_for_each_other(made, data):
    def other():
        with mirror.push_lock(data, "other"):
            return True

    with mirror.push_lock(data, PID):
        assert _in_thread(other)


@pytest.mark.parametrize("outer", ["locks", "push_lock"])
@pytest.mark.parametrize("pid", [PID, "other"])
def test_the_push_lock_is_refused_inside_a_lock_of_the_same_thread(made, data, outer, pid):
    """Waiting for a push while holding the repo locks would stop every writer, or both threads for ever."""
    with getattr(mirror, outer)(data, PID):
        assert _refusal(lambda: mirror.push_lock(data, pid).__enter__()).category == "nested"
    with mirror.push_lock(data, pid):  # nothing is left marked as held
        pass


def test_a_push_lock_file_that_is_a_symlink_is_refused(made, data, tmp_path):
    _push_lock_file(data).symlink_to(tmp_path / "elsewhere")
    assert _refusal(lambda: mirror.push_lock(data, PID).__enter__()).category == "symlink"
    assert not (tmp_path / "elsewhere").exists()


def test_a_lock_file_that_is_a_symlink_is_refused(made, data, tmp_path):
    target = tmp_path / "elsewhere.lock"
    target.write_text("")
    mirror.lock_path(data, PID).unlink()  # the one create left
    mirror.lock_path(data, PID).symlink_to(target)
    err = _refusal(lambda: mirror.locks(data, PID).__enter__())
    assert err.category == "symlink"
    assert _repo_lock_free()  # a refused open leaves REPO_LOCK free too


def test_opened_checks_under_the_locks_and_releases_them(made, data):
    lock = mirror.lock_path(data, PID)
    with mirror.opened(data, PID, MAIN) as m:
        assert m == made
        assert _repo_lock_free() and not _flock_free(lock)
    assert _flock_free(lock)


def test_opened_refuses_a_tampered_mirror_and_leaves_no_lock_behind(made, data):
    _tamper("commondir")(data, made)
    with pytest.raises(mirror.MirrorUnavailable), mirror.opened(data, PID, MAIN):
        pytest.fail("the body must not run")
    assert _repo_lock_free() and _flock_free(mirror.lock_path(data, PID))


SHARED_DIRS = [("mirrors", lambda data: mirror.create(data, PID, MAIN, repo_path=None), "symlink"),
               ("known_hosts", lambda data: mirror_remote.trust_host(
                   data, PID, KEY_LINE, confirmed_fingerprint=mirror_remote.host_key_fingerprint(KEY_LINE)), "host_key")]


@pytest.mark.parametrize("name,make,refused", SHARED_DIRS, ids=[d[0] for d in SHARED_DIRS])
@pytest.mark.parametrize("kind", ["good", "symlink"])
def test_a_shared_dir_that_another_project_makes_at_the_same_moment_is_used_and_still_checked(
        data, tmp_path, monkeypatch, name, make, refused, kind):
    """All projects share these dirs. The other project's `mkdir` comes between this one's look and its own."""
    shared, real, looked = data / name, os.path.lexists, []

    def lexists(path):
        if Path(path) != shared or looked:
            return real(path)
        looked.append(path)
        if kind == "good":
            shared.mkdir(mode=0o700)
        else:
            (tmp_path / "elsewhere").mkdir(mode=0o700)
            shared.symlink_to(tmp_path / "elsewhere")
        return False
    monkeypatch.setattr(os.path, "lexists", lexists)
    if kind == "good":
        make(data)
        assert list(shared.iterdir())
    else:
        assert _refusal(lambda: make(data)).category == refused
        assert not list((tmp_path / "elsewhere").iterdir())
    assert looked


def test_create_runs_under_the_locks(data):
    """A create that waits for the flock proves it takes it: hold it outside, start create, see it wait."""
    mirrors_of(data).mkdir(mode=0o700)
    lock = mirror.lock_path(data, PID)
    outside = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(outside, fcntl.LOCK_EX)
    done = threading.Event()

    def worker():
        mirror.create(data, PID, MAIN, repo_path=None)
        done.set()

    t = threading.Thread(target=worker)
    t.start()
    try:
        assert not done.wait(0.3) and not (mirrors_of(data) / f"{PID}.git").exists()
        assert _repo_lock_free()
    finally:
        fcntl.flock(outside, fcntl.LOCK_UN)
        os.close(outside)
        until(done.is_set, "create finished once the flock was free")
        t.join(30)
    assert mirror.status(data, PID, MAIN).state == "ok"
