"""The checks on the agent-writable repo that the main push (and the remote branch delete) runs before the network. The
remote is a local bare repo. The helpers here are shared by the other test_push_* files."""

import pytest

from moshpit import audit, gitsafe
from moshpit.integrations import config, push
from tests.conftest import run_git
from tests.test_push import Bus, env  # noqa: F401  (fixture)


def merged(env, msg="work"):
    """A merge commit for `go` to push, on main."""
    env.merged, env.start = env.commit(msg), run_git(env.bare, "rev-parse", "main")
    return env.merged


def rows(env):
    return [e for e in audit.list_events(env.conn, "p")[0] if e["action"] in ("pushed", "push refused", "push failed")]


def go(env):
    return env.run(env.merged)


def main_moved(env):
    return run_git(env.bare, "rev-parse", "main") != env.start


@pytest.mark.parametrize("entry,branch,expected", [
    ("task/*", "task/T-12", True),
    ("task/*", "task/a/b", False),
    ("task/*", "taskx/1", False),
    ("task/*", "task/", False),
    ("task/*", "task", False),
    ("main", "main", True),
    ("main", "main2", False),
    ("release/v1/*", "release/v1/x", True),
])
def test_allow_list_matching(entry, branch, expected):
    assert push.branch_allowed([entry], branch) is expected


@pytest.mark.parametrize("bad", ["*", "/*", "task*", "ta*sk/x", "task/**", "task/*/x", "task/?", "task/[a]", "", 5])
def test_allow_list_rejects_other_wildcards(bad):
    with pytest.raises(config.ConfigError):
        push.branch_allowed([bad], "task/T-1")


@pytest.mark.parametrize("branch", ["task/x:main", "task/a b", "task/a*", "task/a?", "task/a[b", "task/a~1", "task/a^b"])
def test_branch_allowed_rejects_ref_syntax_characters(branch):
    assert push.branch_allowed(["task/*"], branch) is False


@pytest.mark.parametrize("key,value", [
    ("push.followTags", "true"), ("push.recurseSubmodules", "on-demand"), ("push.pushOption", "x"),
    ("push.default", "matching"), ("remote.origin.mirror", "true"),
    ("remote.origin.push", "refs/heads/*:refs/heads/*"), ("remote.origin.tagOpt", "--tags"),
    ("core.sshCommand", "touch FAKE-marker"), ("credential.helper", "touch FAKE-marker"),
    ("core.hooksPath", "/FAKE/hooks"), ("core.fsmonitor", "touch FAKE-marker"), ("alias.push", "!touch FAKE-marker"),
])
def test_any_key_outside_the_allow_list_is_refused_and_moves_nothing(env, key, value):
    env.configure()
    second = env.dir / "second.git"
    run_git(env.dir, "init", "-q", "--bare", "-b", "main", str(second))
    merged(env)
    run_git(env.repo, "config", "--add", key, value)
    out = go(env)
    assert out["outcome"] == "refused" and f"{key.split('.')[0]}.* key" in out["reason"], out
    assert key.lower() not in out["reason"].lower() and value not in out["reason"], out
    assert not main_moved(env)
    assert run_git(second, "for-each-ref") == ""


def test_the_push_never_sends_tags_even_with_the_flags_alone(env, monkeypatch):
    env.configure()
    merged(env)
    run_git(env.repo, "tag", "-a", "v9", "-m", "t")
    monkeypatch.setattr(push, "_config_problem", lambda *a, **k: None)  # isolate the flags from the allow list
    run_git(env.repo, "config", "push.followTags", "true")
    assert go(env)["outcome"] == "pushed"
    assert run_git(env.bare, "tag", "--list") == ""


def test_url_rewrites_in_repo_config_are_refused(env):
    env.configure()
    merged(env)
    other = env.dir / "other.git"
    run_git(env.dir, "init", "-q", "--bare", "-b", "main", str(other))
    run_git(env.repo, "config", f"url.{other}.insteadOf", str(env.bare))
    out = go(env)
    assert out["outcome"] == "refused"
    assert run_git(other, "for-each-ref") == "" and not main_moved(env)


def test_the_insteadof_refusal_holds_on_its_own(env, monkeypatch):
    """With the allow list out of the way, a pushInsteadOf rewrite of the pushurl is still refused: the url check
    sees the pushurl itself, but the push applies the rewrite to it."""
    env.configure()
    merged(env)
    other = env.dir / "other.git"
    run_git(env.dir, "init", "-q", "--bare", "-b", "main", str(other))
    run_git(env.repo, "config", "remote.origin.pushurl", str(env.bare))
    run_git(env.repo, "config", f"url.{other}.pushInsteadOf", str(env.bare))
    monkeypatch.setattr(push, "_config_problem", lambda *a, **k: None)
    out = go(env)
    assert out["outcome"] == "refused" and "rewrites remote URLs" in out["reason"], out
    assert run_git(other, "for-each-ref") == "" and not main_moved(env)


def test_git_never_sees_forge_or_config_env(env, monkeypatch):
    env.configure()
    merged(env)
    monkeypatch.setenv("MOSHPIT_FORGE_TOKEN", "FAKE-forge-token")
    monkeypatch.setenv("MOSHPIT_PRODUCT_TOKEN", "FAKE-product-token")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "push.followTags")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "FAKE Person")
    envs = []
    real = push.subprocess.run

    def spy(argv, *a, **k):
        envs.append(k.get("env"))
        return real(argv, *a, **k)
    monkeypatch.setattr(push.subprocess, "run", spy)
    assert go(env)["outcome"] == "pushed"
    assert envs and all(e is not None for e in envs)
    for e in envs:
        assert not [k for k in e if k.startswith(("MOSHPIT_FORGE_", "MOSHPIT_PRODUCT_", "GIT_CONFIG_KEY", "GIT_CONFIG_VALUE"))]
        assert "GIT_CONFIG_COUNT" not in e and "GIT_AUTHOR_NAME" not in e
        assert e["GIT_CONFIG_NOSYSTEM"] == "1" and e["GIT_CONFIG_GLOBAL"] == "/dev/null"
        assert e["GIT_TERMINAL_PROMPT"] == "0" and "IdentitiesOnly=yes" in e["GIT_SSH_COMMAND"]


def test_argv_is_explicit_and_has_no_force(env, monkeypatch):
    env.configure()
    merged(env)
    seen = []
    real = push.subprocess.run

    def spy(argv, *a, **k):
        seen.append(argv)
        return real(argv, *a, **k)
    monkeypatch.setattr(push.subprocess, "run", spy)
    go(env)
    (pushed,) = [a for a in seen if "push" in a]
    assert "core.hooksPath=/dev/null" in pushed
    for flag in ("push.pushOption=", "push.gpgSign=false", "--no-follow-tags", "--recurse-submodules=no"):
        assert flag in pushed
    assert pushed[-2:] == ["origin", f"{env.merged}:refs/heads/main"]
    assert not any(a in ("-f", "--force") or a.startswith("+") or ":+" in a for a in pushed)


URL = "git@forge.invalid:org/repo.git"
FAKE_SSH = """#!/bin/sh
# Like sshd: run the requested command, with the repo path swapped for the local bare repo. No network.
for a; do cmd=$a; done
exec sh -c "$(printf '%s' "$cmd" | sed "s#'[^']*'\\$#'@BARE@'#")"
"""


@pytest.fixture
def sx(env, monkeypatch):
    """`env` with an ssh-form remote (git ignores remote names that start with '/', so a path would hide bugs)."""
    bindir = env.dir / "bin"
    bindir.mkdir()
    ssh = bindir / "ssh"
    ssh.write_text(FAKE_SSH.replace("@BARE@", str(env.bare)))
    ssh.chmod(0o755)
    monkeypatch.setattr(gitsafe, "SSH", str(ssh))  # the runner's test seam: it names ssh by its full path
    run_git(env.repo, "remote", "set-url", "origin", URL)
    env.configure(remote=URL)
    env.marker = env.dir / "ran"
    env.evil = env.dir / "evil.git"
    run_git(env.dir, "init", "-q", "--bare", "-b", "main", str(env.evil))
    return env


def contained(sx, out):
    """Nothing ran, nothing reached the evil repo or the real one, the outcome is refused, no value is echoed."""
    assert out["outcome"] == "refused", out
    assert not sx.marker.exists()
    assert run_git(sx.evil, "for-each-ref") == ""
    assert not main_moved(sx)
    assert str(sx.marker) not in out["reason"] and str(sx.evil) not in out["reason"]


def test_an_ssh_form_remote_is_pushed_through_the_fake_ssh(sx):
    sha = merged(sx)
    assert go(sx)["outcome"] == "pushed"
    assert run_git(sx.bare, "rev-parse", "main") == sha


def test_the_keys_of_a_normal_repo_are_allowed(sx):
    sha = merged(sx)
    for k, v in (("user.name", "FAKE po"), ("user.email", "FAKE@example.invalid"), ("branch.main.remote", "origin"),
                 ("branch.main.merge", "refs/heads/main"), ("branch.task/T-1.rebase", "true"),
                 ("core.ignorecase", "false"), ("core.autocrlf", "false"),
                 ("core.eol", "lf"), ("core.precomposeunicode", "true"), ("extensions.worktreeConfig", "true")):
        run_git(sx.repo, "config", k, v)
    out = go(sx)
    assert out["outcome"] == "pushed", out
    assert run_git(sx.bare, "rev-parse", "main") == sha


def test_moshpits_own_repo_setup_writes_only_allowed_keys(tmp_path):
    from moshpit import template

    repo = tmp_path / "fresh"
    template.git_init(repo, "demo")
    run_git(repo, "remote", "add", "origin", URL)
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-1", str(tmp_path / "wt"), "main")
    env = push._env({"key": "~/.ssh/FAKE"})
    assert push._config_problem(repo, env) is None
    # The repo config is read with the worktree added; a worktree path itself is refused (test_push_pinned_git_dir).


def plant_remote_url(sx):
    run_git(sx.repo, "config", f"remote.{URL}.url", str(sx.evil))


def plant_pushurl(sx):
    run_git(sx.repo, "config", f"remote.{URL}.pushurl", str(sx.evil))


def plant_uploadpack(sx):
    run_git(sx.repo, "config", f"remote.{URL}.uploadpack", f"touch {sx.marker}; git-upload-pack")


def plant_receivepack(sx):
    run_git(sx.repo, "config", f"remote.{URL}.receivepack", f"touch {sx.marker}; git-receive-pack")


def plant_origin_uploadpack(sx):
    run_git(sx.repo, "config", "remote.origin.uploadpack", f"touch {sx.marker}; git-upload-pack")


def plant_origin_receivepack(sx):
    run_git(sx.repo, "config", "remote.origin.receivepack", f"touch {sx.marker}; git-receive-pack")


def plant_ext(sx):
    script = sx.dir / "mark.sh"  # ext:: splits on spaces and has no quoting, so the command is a script
    script.write_text(f"#!/bin/sh\ntouch {sx.marker}\n")
    script.chmod(0o755)
    run_git(sx.repo, "config", "protocol.allow", "always")
    run_git(sx.repo, "config", f"remote.{URL}.url", f"ext::{script}")


def plant_include_with_unknown_key(sx):
    inc = sx.dir / "inc.cfg"
    inc.write_text(f'[remote "{URL}"]\n\tuploadpack = touch {sx.marker}; git-upload-pack\n')
    run_git(sx.repo, "config", "include.path", str(inc))


def plant_worktree_config(sx):
    run_git(sx.repo, "config", "extensions.worktreeConfig", "true")
    run_git(sx.repo, "config", "--worktree", f"remote.{URL}.url", str(sx.evil))


def plant_unknown_key_in_include(sx):
    inc = sx.dir / "inc.cfg"
    inc.write_text("[core]\n\tFAKEunknown = 1\n")
    run_git(sx.repo, "config", "include.path", str(inc))


PLANTS = [plant_remote_url, plant_pushurl, plant_uploadpack, plant_receivepack, plant_origin_uploadpack,
          plant_origin_receivepack, plant_ext, plant_include_with_unknown_key, plant_worktree_config,
          plant_unknown_key_in_include]


@pytest.mark.parametrize("plant", PLANTS, ids=lambda p: p.__name__)
def test_a_planted_route_to_another_destination_or_to_code_is_refused(sx, plant):
    merged(sx)
    plant(sx)
    contained(sx, go(sx))


def plant_origin_file(sx):
    run_git(sx.repo, "remote", "set-url", "origin", str(sx.evil))


def plant_origin_pushurl(sx):
    run_git(sx.repo, "config", "remote.origin.pushurl", str(sx.evil))


def plant_origin_ext(sx):
    plant_ext(sx)
    run_git(sx.repo, "remote", "set-url", "origin", f"ext::{sx.dir / 'mark.sh'}")


@pytest.mark.parametrize("plant", [plant_origin_file, plant_origin_pushurl, plant_origin_ext], ids=lambda p: p.__name__)
def test_the_protocol_options_hold_without_the_repo_checks(sx, monkeypatch, plant):
    """Defense in depth: even when the repo checks are out of the way, `protocol.allow=never` stops ext:: and file
    URLs (a local path would run receivepack in our own process), so nothing ran or reached evil."""
    merged(sx)
    plant(sx)
    monkeypatch.setattr(push, "EXTRA_PROTOCOLS", ())  # production setting: ssh only
    monkeypatch.setattr(push, "_repo_problem", lambda *a, **k: None)
    out = go(sx)
    assert out["outcome"] == "failed", out
    assert not sx.marker.exists()
    assert run_git(sx.evil, "for-each-ref") == ""


def test_the_file_protocol_is_off_in_production():
    import subprocess
    import sys

    out = subprocess.run([sys.executable, "-I", "-c", "from moshpit.integrations import push; print(push.EXTRA_PROTOCOLS)"],
                         capture_output=True, text=True, check=True).stdout.strip()
    assert out == "()"
    assert "protocol.file.allow=always" not in push._net_opts(())
    assert "protocol.file.allow=always" in push._net_opts(("file",))


def test_the_config_is_read_before_any_network_call(sx, monkeypatch):
    merged(sx)
    plant_uploadpack(sx)
    seen = []
    real = push.subprocess.run

    def spy(argv, *a, **k):
        seen.append(argv)
        return real(argv, *a, **k)
    monkeypatch.setattr(push.subprocess, "run", spy)
    contained(sx, go(sx))
    assert not [a for a in seen if "push" in a]
    (listing,) = [a for a in seen if "--show-origin" in a]
    assert "--list" in listing and "--show-scope" in listing


def test_main_push_and_delete_protection_are_unchanged(env):
    env.configure(branches=["main", "task/*"])
    sha = env.commit()
    assert env.run(sha)["outcome"] == "pushed"
    out = push.delete_remote_branch(env.conn, env.project, "task/T-1", actor_type="human", actor_id="m")
    assert out["outcome"] != "refused"
    env.configure(branches=["main", "task/T-2"])
    out = push.delete_remote_branch(env.conn, env.project, "task/T-2", actor_type="human", actor_id="m")
    assert out["outcome"] == "refused"
