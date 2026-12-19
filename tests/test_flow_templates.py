"""The shared Build-state template: every test gets a private copy, and no test can change the template."""

import os
import sqlite3

import pytest

from tests import flow_env
from tests.conftest import run_git

SETTINGS = [pytest.param({}, id="default"), pytest.param({"acceptance": True}, id="acceptance")]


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


def _files_naming(root, needle):
    """Every file under root (git objects and the database included) that holds the text `needle`."""
    nb = needle.encode()
    return sorted(str(p) for p in root.rglob("*") if p.is_file() and not p.is_symlink() and nb in p.read_bytes())


@pytest.mark.parametrize("kw", SETTINGS)
@pytest.mark.parametrize("name", ["first", "second"])
def test_copies_do_not_see_each_others_changes(build_api, name, kw):
    other = {"first": "second", "second": "first"}[name]
    client, f = build_api(**kw)
    with client:
        assert f.phase()["build"] == "active"
        assert _seen(f)[0] == [] and _seen(f)[2] == "Demo"  # a clean copy, whichever test ran before
        _mark(f, name)
        files, log, project = _seen(f)
        assert files == [f"{name}.txt"] and log.splitlines()[0] == name and project == name
        assert other not in log


@pytest.mark.parametrize("kw", SETTINGS)
def test_the_copy_lives_in_the_test_dir_and_points_there(build_api, tmp_path, flow_templates, kw):
    client, f = build_api(**kw)
    with client:
        tpl = str(flow_templates.get(**kw))
        assert str(tmp_path) in str(f.repo) and tpl not in str(f.repo)
        assert f.sql("SELECT repo_path FROM project")[0]["repo_path"] == str(f.repo)
        con = sqlite3.connect(tmp_path / "db" / "api.db")
        try:
            dump = "\n".join(con.iterdump())
        finally:
            con.close()
        assert tpl not in dump
    assert _files_naming(tmp_path, tpl) == []  # nothing in the whole copied tree, not only the database


def test_retargeting_leaves_no_template_path_in_any_file(tmp_path):
    """The built template holds its path only in the database today, so the whole-tree scan above could not fail on
    a broken _retarget_files. Here a tree with the path in text files is scanned before and after retargeting."""
    old, new = "/tpl/t0", str(tmp_path / "copy")
    tree = tmp_path / "scratch"
    (tree / ".moshpit" / "state").mkdir(parents=True)
    (tree / ".moshpit" / "project.yaml").write_text(f"repo: {old}/repo\n")
    (tree / ".moshpit" / "state" / "run.json").write_text(f'{{"cwd": "{old}/repo/wt"}}')
    (tree / "plain.txt").write_text("no path here")
    assert len(_files_naming(tree, old)) == 2  # unretargeted copy: the scan reports both files
    flow_env._retarget_files(tree, old, new)
    assert _files_naming(tree, old) == []
    assert (tree / ".moshpit" / "project.yaml").read_text() == f"repo: {new}/repo\n"


@pytest.mark.parametrize("kw", SETTINGS)
@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to read-only files and directories")
def test_the_template_is_read_only(build_api, flow_templates, kw):
    build_api(**kw)  # makes sure it exists
    tpl = flow_templates.get(**kw)
    paths = [tpl, *tpl.rglob("*")]
    entries = [p for p in paths if not p.is_symlink()]
    assert any(p.is_dir() for p in entries) and any(p.is_file() for p in entries)
    assert not [p for p in entries if os.access(p, os.W_OK)]


def test_templates_are_built_for_the_options_the_test_asks_for(build_api, flow_templates):
    """auto_review, dispatch_auto and advisor_auto are part of the template key: no copy is made for other defaults."""
    default = flow_templates.get()
    assert flow_templates.get(auto_review=True, dispatch_auto=False, advisor_auto=False) == default
    for other in ({"auto_review": False}, {"dispatch_auto": True}, {"advisor_auto": True}):
        assert flow_templates.get(**other) != default, other
    client, f = build_api(auto_review=False)
    with client:
        assert f.c.app.state.flow.auto_review is False
