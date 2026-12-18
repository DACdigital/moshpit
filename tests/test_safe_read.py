"""The safe file-read helper: one error shape for every unreadable file, with no path and no content in the text."""

import os
import subprocess
from pathlib import Path

import pytest

from moshpit.safe_read import ReadError, read_text_safe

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
