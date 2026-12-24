"""After a sandboxed run moshpit must not read, write or move a file through a path the sandbox could write: the
command can plant a symlink (or a FIFO) there. One table over every such site; each plants the link to a VICTIM outside
the sandbox and expects the victim untouched and a clear error. Real bwrap, FAKE files only."""

import shutil
from pathlib import Path

import pytest

from moshpit.flow import acceptance, render

pytestmark = [pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed"),
              pytest.mark.usefixtures("real_toolchain")]  # the render runs its python driver in the real sandbox

JUNIT = '<testsuite><testcase name="test_s1"/></testsuite>'
VICTIM_TEXT = JUNIT  # valid results: a host read of the victim as the results file would make S1 pass


@pytest.fixture
def victim(tmp_path):
    v = tmp_path / "victim.txt"
    v.write_text(VICTIM_TEXT)
    return v


def _chrome(tmp_path, monkeypatch, body: str) -> Path:
    fake = tmp_path / "chrome"
    fake.write_text(f"#!/bin/sh\n{body}\n")
    fake.chmod(0o755)
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake))
    html = tmp_path / "site" / "a.html"
    html.parent.mkdir()
    html.write_text("<html></html>")
    return html


def _render(tmp_path):
    render.render_png(tmp_path, ("site",), "a.html", "a.png")


# render: the profile dir is the sandbox's read-write cwd ---------------------------------------------------------

def render_log_symlink(tmp_path, monkeypatch, victim):
    _chrome(tmp_path, monkeypatch, f'ln -s {victim} "$PWD/chrome.log"; ln -sf {victim} "$PWD/page.html"; '
                                   'echo FAKE-CHROME-SAID-THIS')
    with pytest.raises(render.RenderError, match="no screenshot.*FAKE-CHROME-SAID-THIS"):
        _render(tmp_path)


def render_shot_symlink(tmp_path, monkeypatch, victim):
    _chrome(tmp_path, monkeypatch, f'for a in "$@"; do case "$a" in --screenshot=*) ln -s {victim} "${{a#--screenshot=}}";; esac; done')
    with pytest.raises(render.RenderError, match="no screenshot"):
        _render(tmp_path)
    assert not (tmp_path / "site" / "a.png").exists()


def render_shot_fifo(tmp_path, monkeypatch, victim):
    _chrome(tmp_path, monkeypatch, 'for a in "$@"; do case "$a" in --screenshot=*) mkfifo "${a#--screenshot=}";; esac; done')
    with pytest.raises(render.RenderError, match="no screenshot"):
        _render(tmp_path)


# acceptance: the results file and the evidence dir live in a dir the command writes ---------------------------------

def _acceptance(tmp_path, cmd: str) -> tuple[dict, Path]:
    wt, data = tmp_path / "wt", tmp_path / "data"
    wt.mkdir(exist_ok=True)
    spec = {"item": "it", "command": ["sh", "-c", cmd], "pid": "demo", "scenarios": [{"id": "S1"}]}
    return acceptance.run({}, spec, wt, data, task_id="T-1", commit=None, timeout=30), data


def _kept(data: Path) -> list[str]:
    return sorted(p.name for p in (data / "evidence" / "demo" / "it" / "S1").glob("*/*") if p.name != "result.json")


def acceptance_results_symlink(tmp_path, monkeypatch, victim):
    out, _ = _acceptance(tmp_path, f"ln -s {victim} {{results}}")
    assert not out["ok"], "the victim's XML was read as the results"
    assert "results were refused" in out["scenarios"][0]["message"]  # the detail is in the server log


def acceptance_results_fifo(tmp_path, monkeypatch, victim):
    out, _ = _acceptance(tmp_path, "mkfifo {results}")  # a blocking read on the host would hang here
    assert not out["ok"] and "results were refused" in out["scenarios"][0]["message"]


def acceptance_results_too_big(tmp_path, monkeypatch, victim):
    monkeypatch.setattr(acceptance, "MAX_RESULTS_BYTES", 100)
    out, _ = _acceptance(tmp_path, "head -c 5000 /dev/zero > {results}")
    assert not out["ok"] and "results" in out["scenarios"][0]["message"]


def acceptance_evidence_dir_symlink(tmp_path, monkeypatch, victim):
    other = tmp_path / "otherdir"
    other.mkdir()
    (other / "test-s1").mkdir()
    (other / "test-s1" / "ok.png").write_text("VICTIM-PNG")  # named like evidence of S1: it would be copied
    out, data = _acceptance(tmp_path, f"rm -rf {{evidence}}; ln -s {other} {{evidence}}")
    assert _kept(data) == [] and not out["ok"] and "evidence" in out["scenarios"][0]["message"]


def acceptance_evidence_subdir_symlink(tmp_path, monkeypatch, victim):
    other = tmp_path / "otherdir"
    other.mkdir()
    (other / "ok.png").write_text("VICTIM-PNG")
    _, data = _acceptance(tmp_path, f"mkdir {{evidence}}/test-s1; echo x > {{evidence}}/test-s1/ok.png; "
                                    f"ln -s {other} {{evidence}}/test-s1/sub")
    assert _kept(data) == ["ok.png"]  # the real file is kept, nothing from the linked dir


def acceptance_evidence_file_symlink(tmp_path, monkeypatch, victim):
    _, data = _acceptance(tmp_path, f"mkdir {{evidence}}/test-s1; ln -s {victim} {{evidence}}/test-s1/shot.png")
    assert _kept(data) == []


SITES = {fn.__name__: fn for fn in (
    render_log_symlink, render_shot_symlink, render_shot_fifo, acceptance_results_symlink, acceptance_results_fifo,
    acceptance_results_too_big, acceptance_evidence_dir_symlink, acceptance_evidence_subdir_symlink,
    acceptance_evidence_file_symlink)}


@pytest.mark.parametrize("site", sorted(SITES))
def test_a_planted_link_never_reaches_a_host_file_op(tmp_path, monkeypatch, victim, site):
    before = victim.read_text()
    SITES[site](tmp_path, monkeypatch, victim)
    assert victim.read_text() == before, f"{site}: the victim was written"
