"""Tests never read or write the real repo's git config or the person's global config."""
import os
import subprocess
import sys
from pathlib import Path

from tests import git_isolation

ROOT = Path(__file__).resolve().parents[1]


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def test_git_in_a_subdirectory_without_dash_C_cannot_find_the_real_repo():
    sub = Path.cwd() / "deep" / "er"
    sub.mkdir(parents=True)
    r = git("rev-parse", "--git-dir", cwd=sub)
    assert r.returncode != 0, r.stdout
    r = git("config", "user.name", "leaked", cwd=sub)
    assert r.returncode != 0, "a write with no -C must not land in any repo"


def test_the_session_runs_in_a_scratch_dir_not_in_the_checkout():
    assert not Path.cwd().resolve().is_relative_to(ROOT)
    assert Path.cwd().resolve().is_relative_to(Path(os.environ["GIT_CEILING_DIRECTORIES"]).resolve())


def test_global_and_system_config_are_fake():
    assert os.environ["GIT_CONFIG_NOSYSTEM"] == "1"
    g = Path(os.environ["GIT_CONFIG_GLOBAL"])
    assert g.is_file() and not g.resolve().is_relative_to(_real_home())
    assert git("config", "--global", "--get", "user.email").stdout.strip() == "tests@example.invalid"
    assert git("config", "--get", "user.name").stdout.strip() == "moshpit tests"


def test_git_in_a_test_repo_starts_no_background_maintenance(tmp_path):
    # A commit runs `git maintenance run --auto` detached; it writes .git/objects/maintenance.lock while a fixture
    # rmtree()s the repo, which then fails with FileNotFoundError. The fake global config turns both triggers off.
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    assert git("-C", str(tmp_path), "config", "--get", "maintenance.auto").stdout.strip() == "false"
    assert git("-C", str(tmp_path), "config", "--get", "gc.auto").stdout.strip() == "0"


def test_a_repo_given_by_dash_C_still_works_and_commits_with_the_fake_identity(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    r = git("-C", str(tmp_path), "commit", "-q", "--allow-empty", "-m", "m")
    assert r.returncode == 0, r.stderr
    assert git("-C", str(tmp_path), "log", "-1", "--format=%an <%ae>").stdout.strip() == "moshpit tests <tests@example.invalid>"


def test_ensure_identity_does_not_write_into_a_repo_that_only_encloses_the_path(tmp_path):
    from moshpit import template
    outer = tmp_path / "outer"
    subprocess.run(["git", "init", "-q", "-b", "main", str(outer)], check=True)
    sub = outer / "plain" / "dir"
    sub.mkdir(parents=True)
    before = (outer / ".git" / "config").read_bytes()
    assert template.ensure_identity(sub, "p") is False
    assert (outer / ".git" / "config").read_bytes() == before


def test_ensure_identity_still_writes_when_the_path_is_the_top_of_its_repo(tmp_path):
    from moshpit import template
    repo = tmp_path / "top"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    assert template.ensure_identity(repo, "p") is True
    assert git("-C", str(repo), "config", "--local", "--get", "user.name").stdout.strip() == "p-po"


def test_ensure_identity_adds_only_what_is_missing(tmp_path):
    from moshpit import template
    repo = tmp_path / "top"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    git("-C", str(repo), "config", "user.name", "someone")
    assert template.ensure_identity(repo, "p") is True
    assert git("-C", str(repo), "config", "--local", "--get-regexp", "^user").stdout.splitlines() == [
        "user.name someone", "user.email p-po@noreply.invalid"]
    assert template.ensure_identity(repo, "p") is False


def test_ensure_identity_keeps_an_identity_from_an_included_file(tmp_path):
    from moshpit import template
    repo, included = tmp_path / "top", tmp_path / "work.gitconfig"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    included.write_text("[user]\n\tname = someone\n")
    git("-C", str(repo), "config", "include.path", str(included))
    assert template.ensure_identity(repo, "p") is True
    included.unlink()  # an agent cannot read a file outside the project: its commits still have the same name
    assert git("-C", str(repo), "config", "--local", "--get-regexp", "^user").stdout.splitlines() == [
        "user.name someone", "user.email p-po@noreply.invalid"]


def test_ensure_identity_through_a_symlink_to_the_top_of_a_repo(tmp_path):
    from moshpit import template
    repo = tmp_path / "real"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    link = tmp_path / "link"
    link.symlink_to(repo)
    assert template.ensure_identity(link, "p") is True


def test_ensure_identity_returns_false_for_a_linked_worktree_and_leaves_the_common_config(tmp_path):
    from moshpit import template
    main = tmp_path / "main"
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True)
    git("-C", str(main), "commit", "-q", "--allow-empty", "-m", "m")
    wt = tmp_path / "wt"
    git("-C", str(main), "worktree", "add", "-q", "-b", "task", str(wt))
    before = (main / ".git" / "config").read_bytes()
    assert template.ensure_identity(wt, "p") is False
    assert (main / ".git" / "config").read_bytes() == before


def test_git_env_sees_the_fake_global_identity_and_writes_nowhere_real():
    from moshpit import privacy
    env = privacy.git_env()
    r = subprocess.run(["git", "config", "--global", "--get", "user.email"], capture_output=True, text=True, env=env)
    assert r.stdout.strip() == "tests@example.invalid"
    where = subprocess.run(["git", "config", "--global", "--show-origin", "--get", "user.email"],
                           capture_output=True, text=True, env=env).stdout
    origin = Path(where.split("\t")[0].removeprefix("file:"))
    assert origin.resolve().is_relative_to(Path(os.environ["GIT_CEILING_DIRECTORIES"]).resolve())
    assert not origin.resolve().is_relative_to(_real_home())


def _real_home() -> Path:
    import pwd
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def test_home_and_xdg_config_home_are_in_the_scratch_dir():
    scratch = Path(os.environ["GIT_CEILING_DIRECTORIES"]).resolve()
    assert Path(os.environ["HOME"]).resolve().is_relative_to(scratch)
    assert Path(os.environ["XDG_CONFIG_HOME"]).resolve().is_relative_to(scratch)


def test_git_ceiling_hides_a_repo_at_the_ceiling_from_a_subdirectory():
    import shutil
    ceiling = Path(os.environ["GIT_CEILING_DIRECTORIES"])
    (ceiling / "x").mkdir(exist_ok=True)
    subprocess.run(["git", "init", "-q", str(ceiling)], check=True)
    try:
        r = git("rev-parse", "--git-dir", cwd=ceiling / "x")
        assert r.returncode != 0, r.stdout
    finally:
        shutil.rmtree(ceiling / ".git", ignore_errors=True)


def test_guard_sees_a_push_remote_set_in_a_branch_section(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_bytes(b'[branch "a"]\n\tremote = origin\n')
    snap = git_isolation.snapshot(cfg)
    cfg.write_bytes(b'[branch "a"]\n\tremote = origin\n\tpushRemote = https://example.invalid/x.git\n')
    assert git_isolation.changed(cfg, snap)


def test_guard_ignores_description_and_rebase_in_branch_sections(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_bytes(b'[branch "a"]\n\tremote = origin\n')
    snap = git_isolation.snapshot(cfg)
    cfg.write_bytes(b'[branch "a"]\n\tremote = origin\n\trebase = true\n\tdescription = d\n\tmerge = refs/heads/a\n')
    assert git_isolation.changed(cfg, snap) is None


def test_guard_runs_on_the_xdist_controller_only():
    from types import SimpleNamespace
    assert git_isolation.is_worker(SimpleNamespace(workerinput={})) is True
    assert git_isolation.is_worker(SimpleNamespace()) is False


def test_guard_reports_a_changed_file(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_bytes(b"[core]\n\tbare = false\n")
    snap = git_isolation.snapshot(cfg)
    assert git_isolation.changed(cfg, snap) is None
    cfg.write_bytes(cfg.read_bytes() + b"[user]\n\tname = x\n")
    msg = git_isolation.changed(cfg, snap)
    assert msg and "changed" in msg and str(cfg) in msg


def test_guard_ignores_branch_tracking_added_by_other_sessions(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_bytes(b'[core]\n\tbare = false\n[branch "a"]\n\tremote = origin\n')
    snap = git_isolation.snapshot(cfg)
    cfg.write_bytes(cfg.read_bytes() + b'[branch "b"]\n\tremote = origin\n\tmerge = refs/heads/b\n')
    assert git_isolation.changed(cfg, snap) is None


def test_guard_still_sees_a_user_key_next_to_branch_sections(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_bytes(b'[core]\n\tbare = false\n[branch "a"]\n\tremote = origin\n')
    snap = git_isolation.snapshot(cfg)
    cfg.write_bytes(b'[core]\n\tbare = false\n[user]\n\tname = x\n[branch "a"]\n\tremote = origin\n')
    assert git_isolation.changed(cfg, snap)
    cfg.write_bytes(b'[core]\n\tbare = false\n[branch "a"]\n\tremote = origin\n[user]\n\temail = x@x\n')
    assert git_isolation.changed(cfg, snap)


def test_guard_reports_a_removed_file(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_bytes(b"[core]\n")
    snap = git_isolation.snapshot(cfg)
    cfg.unlink()
    assert git_isolation.changed(cfg, snap)


def test_a_session_that_writes_the_guarded_config_fails_loudly(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_bytes(b"[core]\n\tbare = false\n")
    t = tmp_path / "test_writer.py"
    t.write_text(f"def test_w():\n    open({str(cfg)!r}, 'ab').write(b'[user]\\n\\tname = x\\n')\n")
    env = {**os.environ, "MOSHPIT_GUARDED_GIT_CONFIG": str(cfg)}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "tests.git_isolation", "-p", "no:cacheprovider",
                        "--rootdir", str(tmp_path), str(t)], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode != 0, r.stdout
    assert "git config" in (r.stdout + r.stderr) and "changed" in (r.stdout + r.stderr)


def test_a_session_that_leaves_the_guarded_config_alone_passes(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_bytes(b"[core]\n\tbare = false\n")
    t = tmp_path / "test_ok.py"
    t.write_text("def test_ok():\n    pass\n")
    env = {**os.environ, "MOSHPIT_GUARDED_GIT_CONFIG": str(cfg)}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "tests.git_isolation", "-p", "no:cacheprovider",
                        "--rootdir", str(tmp_path), str(t)], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
