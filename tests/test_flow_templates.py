"""The shared Build-state template: every test gets a private copy, and no test can change the template."""

import os
import sqlite3

import pytest

from tests.conftest import run_git


def _mark(f, name):
    """Change the copy in all three places a test can: the repo files, git history and the database."""
    (f.repo / f"{name}.txt").write_text(name)
    run_git(f.repo, "add", ".")
    run_git(f.repo, "commit", "-q", "-m", name)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET name = ? WHERE id = 'demo'", (name,))
        c.commit()


def _seen(f):
    files = sorted(p.name for p in f.repo.glob("*.txt"))
    return files, run_git(f.repo, "log", "--format=%s", "-3"), f.sql("SELECT name FROM project WHERE id = 'demo'")[0]["name"]


@pytest.mark.parametrize("name", ["first", "second"])
def test_copies_do_not_see_each_others_changes(build_api, name):
    other = {"first": "second", "second": "first"}[name]
    client, f = build_api()
    with client:
        assert f.phase()["build"] == "active"
        assert _seen(f)[0] == [] and _seen(f)[2] == "Demo"  # a clean copy, whichever test ran before
        _mark(f, name)
        files, log, project = _seen(f)
        assert files == [f"{name}.txt"] and log.splitlines()[0] == name and project == name
        assert other not in log


def test_the_copy_lives_in_the_test_dir_and_points_there(build_api, tmp_path, flow_templates):
    client, f = build_api()
    with client:
        tpl = str(flow_templates.get())
        assert str(tmp_path) in str(f.repo) and tpl not in str(f.repo)
        assert f.sql("SELECT repo_path FROM project")[0]["repo_path"] == str(f.repo)
        con = sqlite3.connect(tmp_path / "api.db")
        try:
            dump = "\n".join(con.iterdump())
        finally:
            con.close()
        assert tpl not in dump


def test_the_template_is_read_only(build_api, flow_templates):
    build_api()  # makes sure it exists
    tpl = flow_templates.get()
    files = [p for p in tpl.rglob("*") if p.is_file()]
    assert files and not any(os.access(p, os.W_OK) for p in files)
