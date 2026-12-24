"""Which stored findings fit a task: merged, about files it owns, and still true on main."""

import pytest

from moshpit import db
from moshpit.flow import team_findings
from moshpit.flow.gitio import branch_sha, git
from moshpit.gates.errors import GateError
from tests.conftest import run_git

LINES = "".join(f"line {n}\n" for n in range(10))


@pytest.fixture
def store(tmp_path, repo):
    (repo / "pkg").mkdir()
    for name in ("a.py", "pkg/b.py", "pkg/c.py"):
        (repo / name).write_text(LINES)
    commit(repo)
    db.init_db(tmp_path / "m.db")
    conn = db.connect(tmp_path / "m.db")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('demo', 'u', 'Demo', ?, 'now')",
                 (str(repo),))
    conn.commit()
    yield conn, repo
    conn.close()


def commit(repo):
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "work")
    return run_git(repo, "rev-parse", "HEAD")


def add(store, tid, *files, merge=True, fact="it works"):
    conn, repo = store
    task = {"project_id": "demo", "id": tid, "branch": "main"}
    finding = {"fact": fact, "checked": "ran it", "files": list(files)}
    assert team_findings.save(conn, str(repo), task, run_id="r", agent_id="a", findings=[finding]) == ""
    if merge:
        team_findings.merged(conn, "demo", tid, run_git(repo, "rev-parse", "HEAD"))
        conn.commit()


def read(store, owns, task="T-9", **kw):
    conn, repo = store
    return team_findings.matching(conn, str(repo), "main", "demo", task, owns, **kw)


def seen(store, owns, **kw):
    return [f["task_id"] for f in read(store, owns, **kw)]


def test_exact_files_come_first_then_folders_newest_first(store):
    add(store, "T-1", "a.py")
    add(store, "T-2", "pkg/b.py")
    add(store, "T-3", "a.py")
    add(store, "T-4", "pkg/c.py", "a.py")
    assert seen(store, ["pkg", "a.py"]) == ["T-4", "T-3", "T-1", "T-2"]
    assert seen(store, ["./a.py", "pkg"]) == ["T-4", "T-3", "T-1", "T-2"]  # owns stored before the cleaning rule
    (first,) = read(store, ["pkg/c.py"])
    assert (first["id"], first["matched"], first["fact"]) == ("F-4", ["pkg/c.py"], "it works")


def test_what_is_left_out(store):
    add(store, "T-1", "a.py", merge=False)
    add(store, "T-2", "a.py")
    add(store, "T-9", "a.py")  # the reading task's own
    conn = store[0]
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('other', 'o', 'O', 'r', 'now')")
    conn.execute("INSERT INTO team_finding (project_id, id, task_id, run_id, agent_id, fact, checked, files, created_at,"
                 " base_commit) SELECT 'other', id, task_id, run_id, agent_id, fact, checked, files, created_at,"
                 " base_commit FROM team_finding WHERE task_id = 'T-2'")
    assert seen(store, ["a.py"]) == ["T-2"]
    assert seen(store, []) == [] and seen(store, None) == [] and seen(store, ["pkg"]) == []
    conn.execute("UPDATE team_finding SET state = 'dropped'")
    assert seen(store, ["a.py"]) == []


def test_text_is_cleaned_again_on_read(store):
    add(store, "T-1", "a.py")
    store[0].execute("UPDATE team_finding SET fact = 'one' || char(10) || 'two', checked = 'x' || char(8238)")
    (row,) = read(store, ["a.py"])
    assert (row["fact"], row["checked"]) == ("one two", "x")


@pytest.mark.parametrize("change, fresh", [
    (lambda p: p.write_text(LINES.replace("line 1\n", "new\n")), True),   # 2 of 10 lines
    (lambda p: p.write_text(LINES + "x\ny\nz\n"), True),                  # 3 of 10: not over 30%
    (lambda p: p.write_text(LINES + "w\nx\ny\nz\n"), False),
    (lambda p: p.unlink(), False),
    (lambda p: p.rename(p.with_name("moved.py")), False),
    (lambda p: p.write_bytes(b"\0binary"), False),
])
def test_stale_when_the_file_changed_a_lot(store, change, fresh):
    repo = store[1]
    add(store, "T-1", "a.py")
    change(repo / "a.py")
    commit(repo)
    assert seen(store, ["a.py"]) == (["T-1"] if fresh else [])


def test_one_stale_file_hides_the_finding(store):
    repo = store[1]
    add(store, "T-1", "a.py", "pkg/b.py")
    (repo / "pkg/b.py").unlink()
    commit(repo)
    assert seen(store, ["a.py"]) == []


def test_an_unchanged_binary_and_an_empty_file(store):
    repo = store[1]
    (repo / "logo").write_bytes(b"\0logo")
    (repo / "empty").write_text("")
    commit(repo)
    add(store, "T-1", "logo")
    add(store, "T-2", "empty")
    assert seen(store, ["logo", "empty"]) == ["T-2", "T-1"]
    (repo / "empty").write_text("now full\n")
    commit(repo)
    assert seen(store, ["logo", "empty"]) == ["T-1"]
    (repo / "gone").write_text("")
    commit(repo)
    add(store, "T-3", "gone")
    (repo / "gone").unlink()  # no line differs, but the file is not on main
    commit(repo)
    assert seen(store, ["gone"]) == []


def test_git_trouble_or_no_time_left_shows_nothing(store, monkeypatch):
    add(store, "T-1", "a.py")
    assert seen(store, ["a.py"], budget_s=0) == []
    store[0].execute("UPDATE team_finding SET base_commit = ?", ("0" * 40,))
    assert seen(store, ["a.py"]) == []
    assert team_findings.matching(store[0], str(store[1]), "gone", "demo", "T-9", ["a.py"]) == []
    monkeypatch.setenv("PATH", "/nonexistent")  # git itself cannot start
    assert seen(store, ["a.py"]) == []


def test_only_the_newest_matches_are_checked(store):
    for n in range(22):
        add(store, f"T-{n + 100}", "a.py")
    assert seen(store, ["a.py"]) == [f"T-{n + 100}" for n in range(21, 1, -1)]


def test_a_git_call_over_its_time_is_a_git_failure(repo):
    with pytest.raises(GateError, match="timed out"):
        git(repo, "log", timeout=1e-9)
    with pytest.raises(GateError, match="timed out"):
        branch_sha(repo, "main", timeout=1e-9)
