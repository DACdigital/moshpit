"""Nothing git prints reaches an audit row, a reason, an outcome or a bus event: only a category from a closed set,
an exit code and a short hash. A typed config key is allowed only with a value from a closed set."""

import json
import logging
import re

import pytest

from moshpit import audit
from moshpit.integrations import push
from tests.conftest import run_git
from tests.test_push import Bus, env  # noqa: F401  (fixture)
from tests.test_push_repo_identity import set_refstorage
from tests.test_push_repo_checks import URL, sx  # noqa: F401  (fixture)

SECRET = "FAKE-SECRET"
KEY = {"key": "~/.ssh/FAKE"}

# Keys that git itself parses with a type, and so prints the value of when it is wrong.
TYPED = ["core.ignorecase", "core.sharedrepository", "core.filemode", "core.autocrlf", "core.logallrefupdates",
         "core.symlinks", "core.eol", "core.bare", "core.precomposeunicode", "core.repositoryformatversion",
         "core.sparsecheckout", "extensions.refstorage", "extensions.worktreeconfig", "remote.origin.promisor",
         "remote.origin.partialclonefilter", "pull.rebase", "branch.main.rebase", "submodule.lib.active",
         "lfs.repositoryformatversion"]


def everything(env, *more):
    """All the text a person could read: the audit rows, every bus event and the returned outcomes."""
    return json.dumps([audit.list_events(env.conn, "p")[0], env.bus.events, more], default=str)


@pytest.mark.parametrize("key", ["core.ignorecase", "core.sharedrepository"])
def test_a_bad_value_on_the_main_push_is_refused_and_never_printed(env, key):
    env.configure()
    sha = env.commit()
    run_git(env.repo, "config", key, SECRET)
    out = env.run(sha)
    assert out["outcome"] == "refused" and "not allowed" in out["reason"], out
    gone = push.delete_remote_branch(env.conn, env.project, "task/T-1", actor_type="human", actor_id="m")
    assert gone["outcome"] == "refused"
    assert run_git(env.bare, "rev-parse", "main") != sha
    assert SECRET not in everything(env, out, gone) and SECRET.lower() not in everything(env, out, gone).lower()
    assert env.bus.events and env.bus.events[-1]["kind"] == "push"


@pytest.mark.parametrize("key", TYPED)
def test_every_typed_key_refuses_a_value_outside_its_closed_set(sx, key):
    run_git(sx.repo, "config", key, SECRET)
    problem = push._config_problem(sx.repo, push._env(KEY))
    # Git itself cannot read a config with a bad core.bare: that is the fixed "cannot be read", with no git output.
    assert problem and ("not allowed" in problem or "cannot be read" in problem), problem
    assert SECRET.lower() not in problem.lower(), problem


GOOD = [
    ("core.filemode", "true"), ("core.filemode", "FALSE"), ("core.filemode", "Yes"), ("core.filemode", "no"),
    ("core.filemode", "on"), ("core.filemode", "OFF"), ("core.filemode", "1"), ("core.filemode", "0"),
    ("core.filemode", "2"), ("core.bare", "false"), ("core.ignorecase", "true"), ("core.symlinks", "false"),
    ("core.autocrlf", "TRUE"), ("core.autocrlf", "false"), ("core.autocrlf", "input"),
    ("core.eol", "lf"), ("core.eol", "CRLF"), ("core.eol", "native"),
    ("core.sharedrepository", "false"), ("core.sharedrepository", "umask"), ("core.sharedrepository", "0"),
    ("extensions.refstorage", "files"), ("extensions.refstorage", "reftable"),
    ("core.repositoryformatversion", "0"), ("core.repositoryformatversion", "1"),
    ("core.logallrefupdates", "true"), ("core.logallrefupdates", "false"), ("core.logallrefupdates", "always"),
    ("remote.origin.partialclonefilter", "blob:none"), ("remote.origin.partialclonefilter", "tree:0"),
    ("remote.origin.partialclonefilter", "blob:limit=1m"), ("pull.rebase", "merges"), ("branch.main.rebase", "false"),
]


@pytest.mark.parametrize("key,value", GOOD, ids=[f"{k}={v}" for k, v in GOOD])
def test_each_value_of_a_closed_set_is_allowed(sx, key, value):
    if key == "extensions.refstorage":
        set_refstorage(sx.repo, value)
    else:
        run_git(sx.repo, "config", key, value)
    assert push._config_problem(sx.repo, push._env(KEY)) is None


BAD = [
    ("core.filemode", "maybe"), ("core.autocrlf", "lf"), ("core.eol", "cr"),
    ("core.sharedrepository", "0999"),
    ("core.sharedrepository", "UMASK"), ("core.sharedrepository", "Group"), ("pull.rebase", "MERGES"),
    ("branch.main.rebase", "I"), ("branch.main.rebase", "M"), ("remote.origin.partialclonefilter", "BLOB:NONE"),
    ("extensions.refstorage", "FILES"), ("extensions.refstorage", "Reftable"), ("core.filemode", "tru"),
    ("extensions.refstorage", "sql"), ("core.logallrefupdates", "never"),
    ("remote.origin.partialclonefilter", "blob:none;x"), ("remote.origin.partialclonefilter", "tree:x"),
    ("remote.origin.partialclonefilter", "combine:blob:none+tree:0"),
]


@pytest.mark.parametrize("key,value", BAD, ids=[f"{k}={v}" for k, v in BAD])
def test_a_value_outside_a_closed_set_is_refused(sx, key, value):
    run_git(sx.repo, "config", key, value)
    problem = push._config_problem(sx.repo, push._env(KEY))
    assert problem and value not in problem.rsplit(", id", 1)[0], problem
    if key == "extensions.refstorage":
        # git 2.45+ knows this key and refuses to read a config that holds a bad value, so the closed-set check
        # never sees it. The push is refused all the same, with a fixed category and nothing from git or the config.
        assert re.fullmatch(r"(the repo config cannot be read|.*not allowed.*)", problem), problem
        assert "fatal" not in problem and "warning" not in problem and str(sx.repo) not in problem, problem
    else:
        assert "not allowed" in problem, problem


def test_a_bool_probed_key_with_an_equals_sign_is_refused_because_git_dash_c_cannot_carry_it(sx):
    run_git(sx.repo, "config", "branch.a=b.rebase", "true")  # a valid value, but `git -c` cannot carry this key
    problem = push._config_problem(sx.repo, push._env(KEY))
    assert problem and "not allowed" in problem, problem


def test_a_typed_key_without_a_value_is_refused_when_git_needs_one(sx):
    run_git(sx.repo, "config", "core.eol", "lf")
    with open(sx.repo / ".git" / "config", "a") as f:
        f.write("[core]\n\tautocrlf\n")  # no "=": a boolean, true
    assert push._config_problem(sx.repo, push._env(KEY)) is None
    with open(sx.repo / ".git" / "config", "a") as f:
        f.write("[core]\n\teol\n")  # no value for a word key
    assert "not allowed" in push._config_problem(sx.repo, push._env(KEY))


# Git output that holds a secret: the redaction does not depend on the value check.
def failing_ssh(sx):
    ssh = sx.dir / "bin" / "ssh"
    ssh.write_text(f"#!/bin/sh\necho 'fatal: {SECRET} bad value for core.thing' >&2\nexit 7\n")
    ssh.chmod(0o755)


def hook_rejecting(bare):
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\necho 'remote: {SECRET} {SECRET.lower()}' >&2\nexit 1\n")
    hook.chmod(0o755)


def test_a_main_push_that_fails_with_secret_output_reports_a_category_an_exit_code_and_a_hash(env):
    env.configure()
    hook_rejecting(env.bare)
    out = env.run(env.commit())
    assert out["outcome"] == "failed" and re.fullmatch(r"push failed \(exit \d+, id [0-9a-f]{8}\)", out["output"]), out
    assert SECRET.lower() not in everything(env, out).lower()
    assert env.actions() == ["push failed"] and env.bus.events[-1]["outcome"] == "failed"


def test_a_main_push_over_a_failing_ssh_reports_only_a_category(sx):
    sx.configure(remote=URL, branches=["main"])
    failing_ssh(sx)
    out = sx.run(sx.commit())
    assert out["outcome"] == "failed" and re.fullmatch(r"push failed \(exit \d+, id [0-9a-f]{8}\)", out["output"]), out
    assert SECRET.lower() not in everything(sx, out).lower()


def test_a_branch_delete_that_fails_with_secret_output_reports_only_a_category(sx):
    failing_ssh(sx)
    gone = push.delete_remote_branch(sx.conn, sx.project, "task/T-1", actor_type="human", actor_id="m")
    assert gone["outcome"] == "failed" and re.fullmatch(r"delete failed \(exit \d+, id [0-9a-f]{8}\)", gone["output"]), gone
    assert SECRET.lower() not in everything(sx, gone).lower()


def test_an_exception_text_with_the_remote_is_not_reported(env, monkeypatch):
    env.configure()

    def boom(*a, **k):
        raise push.subprocess.TimeoutExpired(["git", "push", f"https://x:{SECRET}@h/r.git"], 1)
    monkeypatch.setattr(push, "_git", boom)
    main = env.run(env.commit())
    assert main["outcome"] == "failed" and "TimeoutExpired" in main["error"] and SECRET not in everything(env, main)


def test_a_delete_exception_text_with_the_remote_is_not_reported(sx, monkeypatch):
    def boom(*a, **k):
        raise push.subprocess.TimeoutExpired(["git", "push", f"https://x:{SECRET}@h/r.git"], 1)
    monkeypatch.setattr(push, "_git", boom)
    gone = push.delete_remote_branch(sx.conn, sx.project, "task/T-1", actor_type="human", actor_id="m")
    assert gone["outcome"] == "failed" and "TimeoutExpired" in gone["error"], gone
    assert SECRET not in everything(sx, gone)
    assert [r for r in audit.list_events(sx.conn, "p")[0] if r["action"] == "remote branch delete failed"]


def test_the_raw_output_goes_only_to_the_debug_log(env, caplog):
    env.configure()
    hook_rejecting(env.bare)
    with caplog.at_level(logging.DEBUG, logger="moshpit.integrations.push"):
        out = env.run(env.commit())
    assert SECRET.lower() not in everything(env, out).lower()
    assert SECRET.lower() in caplog.text.lower()


# The section of a refused key is named only from a closed set.
SECTIONS = ["core", "remote", "url", "http", "credential", "include", "includeif", "submodule", "push", "protocol", "gc",
            "maintenance", "alias", "gpg", "transfer", "ssh", "branch", "user", "extensions"]


@pytest.mark.parametrize("section", SECTIONS)
def test_a_section_of_the_closed_set_is_named(section):
    assert push._key_label(f"{section}.x.y").startswith(f"{section}.* key, id ")


@pytest.mark.parametrize("key", ["fakesecretxyz.k", 'ghpFAKESECRET0123456789.x.k', "FAKESECRETXYZ.sub.k", "x.k"])
def test_any_other_section_is_named_other(key):
    label = push._key_label(key)
    assert label.startswith("other.* key, id ") and "fakesecret" not in label.lower() and "ghp" not in label


def test_a_planted_section_is_not_in_the_reason_the_audit_or_the_bus(sx):
    sha = sx.commit("main work")
    run_git(sx.repo, "config", "fakesecretxyz.token", "v")
    sx.configure(remote=URL, branches=["main", "task/*"])
    main = sx.run(sha)
    gone = push.delete_remote_branch(sx.conn, sx.project, "task/T-1", actor_type="human", actor_id="m")
    assert main["outcome"] == "refused" and "other.* key" in main["reason"], main
    assert gone["outcome"] == "refused"
    assert "fakesecret" not in everything(sx, main, gone).lower()
    assert sx.bus.events


@pytest.mark.parametrize("gate", ["open", "closed"])
@pytest.mark.parametrize("over,outcome", [({}, "pushed"), ({"branches": ["task/*"]}, "refused"), ({"remote": []}, "refused")],
                         ids=["pushed", "not allowed", "no remote"])
def test_a_main_push_whose_audit_row_cannot_be_written_keeps_its_outcome(env, monkeypatch, caplog, gate, over, outcome):  # noqa: F811
    """The merge is done, so the push must not fail the request, and the error's own text stays out of the report."""
    env.configure(**over)
    if gate == "closed":
        monkeypatch.setattr(push, "mirror_source", lambda project: None)
        outcome = "refused"

    def boom(*a, **k):
        env.conn.execute("UPDATE project SET name = 'half written'")
        raise OSError(f"disk full {SECRET}")
    monkeypatch.setattr(push.audit, "record", boom)
    sha = env.commit()
    out = env.run(sha)
    assert out["outcome"] == outcome and out["audit_error"] == "OSError"
    assert (run_git(env.bare, "rev-parse", "main") == sha) is (outcome == "pushed")
    assert SECRET not in everything(env, out) + caplog.text and not env.conn.in_transaction
    assert [e["outcome"] for e in env.bus.events if e["kind"] == "push"] == [outcome]


@pytest.mark.parametrize("gate,branch,outcome", [("open", "task/T-1", "deleted"), ("open", "main", "refused"),
                                                 ("closed", "task/T-1", "refused")])
def test_a_remote_delete_whose_audit_row_cannot_be_written_keeps_its_outcome(env, monkeypatch, caplog, gate, branch, outcome):  # noqa: F811
    env.configure()
    run_git(env.repo, "branch", "task/T-1")
    run_git(env.repo, "push", "-q", "origin", "task/T-1")
    if gate == "closed":
        monkeypatch.setattr(push, "mirror_source", lambda project: None)

    def boom(*a, **k):
        env.conn.execute("UPDATE project SET name = 'half written'")
        raise OSError(f"disk full {SECRET}")
    monkeypatch.setattr(push.audit, "record", boom)
    out = push.delete_remote_branch(env.conn, env.project, branch, actor_type="human", actor_id="m")
    assert out["outcome"] == outcome and out["audit_error"] == "OSError"
    assert ("task/T-1" not in run_git(env.bare, "branch", "--list", "task/T-1")) is (outcome == "deleted")
    assert SECRET not in everything(env, out) + caplog.text and not env.conn.in_transaction
