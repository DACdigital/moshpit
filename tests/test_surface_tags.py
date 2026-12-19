"""surface_tags: the tag table over small fake diffs, and the git call on a tiny real repo."""

import subprocess
from pathlib import Path

import pytest

from tools import surface_tags


def diff(added: list[str], path: str = "src/app.py") -> str:
    """A fake `git diff` of one file `path` with the given added lines."""
    body = "\n".join("+" + ln for ln in added)
    return (f"diff --git a/{path} b/{path}\nindex 1111111..2222222 100644\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -0,0 +1,{len(added)} @@\n{body}\n")


@pytest.mark.parametrize("name,d,expected", [
    ("an added subprocess call", diff(["handle = subprocess.Popen(['ls', '-la'])"]), ["subprocess"]),
    ("an added file read", diff(["text = Path('notes.txt').read_text()"]), ["files"]),
    ("a quoted git command", diff(["run(['git', 'push', 'origin', 'main'])"]), ["git"]),
    ("a shell escape", diff(["os.system('make all')"]), ["shell"]),
    ("an added request", diff(["r = requests.get('https://example.invalid/x')"]), ["HTTP"]),
    ("an added credential read", diff(["password = os.environ['DB_PASSWORD']"]), ["secrets"]),
    ("an added DDL line", diff(["CREATE TABLE item (id INTEGER)"]), ["migrations"]),
    ("an added async function", diff(["async def go():", "await lock.acquire()"]), ["concurrency"]),
    ("an added DOM touch", diff(["document.getElementById('x')"]), ["UI"]),
    # the tag comes from the changed path alone
    ("a changed migration file", diff(["-- a comment"], path="db/migrations/0002.sql"), ["migrations"]),
    ("a changed UI file", diff(["export const x = 1"], path="ui/src/App.tsx"), ["UI"]),
    ("a changed env file", diff(["# config"], path=".env"), ["secrets"]),
    # several tags, in the order of the table
    ("a check_output of git", diff(["out = check_output(['git', 'rev-parse', 'HEAD'])"]), ["subprocess", "git"]),
    ("a subprocess with a shell", diff(["subprocess.run('ls -la', shell=True)"]), ["subprocess", "shell"]),
])
def test_the_table(name, d, expected):
    assert surface_tags.tags_in(d) == expected


def test_removed_lines_do_not_tag():
    d = ("diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n"
         "@@ -1 +1 @@\n-import subprocess\n+import os\n")
    assert surface_tags.tags_in(d) == []


def test_a_diff_without_added_or_matching_paths_tags_nothing():
    d = "diff --git a/src/app.py b/src/app.py\nold mode 100644\nnew mode 100755\n"
    assert surface_tags.tags_in(d) == []


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       capture_output=True, text=True, check=True)
    return r.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A tiny repo: one quiet commit, then one that adds a subprocess call."""
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "a.py").write_text("x = 1\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "base")
    (r / "b.py").write_text("import subprocess\nsubprocess.run(['ls'])\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "head")
    return r


def test_the_git_call_reads_the_diff_of_two_revisions(repo):
    base = _git(repo, "rev-parse", "HEAD~1").strip()
    assert surface_tags.tags_in(surface_tags.diff_of(base, "HEAD", repo)) == ["subprocess"]


def test_main_prints_one_tag_per_line(repo, capsys):
    base = _git(repo, "rev-parse", "HEAD~1").strip()
    assert surface_tags.main([base, "HEAD", "--repo", str(repo)]) == 0
    assert capsys.readouterr().out.split() == ["subprocess"]


def test_main_reports_a_revision_it_cannot_read(tmp_path, capsys):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    assert surface_tags.main(["no-such-rev", "HEAD", "--repo", str(r)]) == 2
    assert "surface_tags" in capsys.readouterr().err