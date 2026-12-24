"""Round 2 of the runner: the host never reads an agent repo (no fetch, no file protocol for the mirror), no helper
program runs on agent bytes (format values are an allow list, the gpg programs are pinned), a refs slot belongs to the
subcommands that name a grammar for it, and every grammar has its near misses in one table. Each test names the way
in that it closes."""

import os
import subprocess
import threading
from pathlib import Path

import pytest

from moshpit import gitsafe, sandbox
from tests.test_gitsafe_runner import make_mirror

SHA = "a" * 40
URL = "ssh://git@fake.invalid/org/toy.git"
GIT_ENV = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


@pytest.fixture
def mirror(tmp_path):
    return make_mirror(tmp_path)


@pytest.fixture(autouse=True)
def _git_is_new_enough(monkeypatch):
    monkeypatch.setattr(gitsafe, "_version_ok", None, raising=False)
    monkeypatch.setattr(gitsafe, "_git_version_text", lambda: "git version 2.43.0", raising=False)


def _git(tmp_path, *args, cwd=None, input=None) -> str:
    env = {**GIT_ENV, "HOME": str(tmp_path)}
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, env=env, input=input,
                          capture_output=True, text=True, check=True).stdout.strip()


# ---------------------------------------------------------------- A. the host never reads an agent repo

FETCH_CALLS = [
    ["fetch", "--no-tags"],
    ["fetch"],
    ["fetch", "--no-tags", "--upload-pack=/abs/evil.sh"],
    ["fetch", "--no-tags", "-u"],
    ["pull"],
    ["clone"],
    ["remote", "add"],
    ["submodule", "update"],
]
FETCH_REFS = [[], ["file:///abs/work/clone", f"{SHA}:refs/moshpit/incoming/x"], ["/abs/work/clone", "main"]]


@pytest.mark.parametrize("args", FETCH_CALLS, ids=[" ".join(a) for a in FETCH_CALLS])
@pytest.mark.parametrize("protocols", [(), ("file",), ("ssh",), ("file", "ssh")])
@pytest.mark.parametrize("refs", FETCH_REFS, ids=["no-refs", "import-spec", "local-path"])
def test_a_fetch_or_any_other_way_to_read_a_repo_is_refused_in_mirror_mode(args, protocols, refs):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("mirror", args, refs=refs, protocols=protocols)


def test_the_mirror_allow_list_has_no_fetch_and_the_runner_takes_no_protocols():
    assert "fetch" not in gitsafe.allowed_subcommands("mirror")
    import inspect
    assert "protocols" not in inspect.signature(gitsafe.run_mirror).parameters
    assert not hasattr(gitsafe, "_refs_import")


def test_a_commit_that_an_agent_clone_reaches_through_alternates_never_enters_the_mirror(tmp_path, mirror):
    """The exfiltration: an agent clone's objects/info/alternates names another repo; a host upload-pack on the clone
    would serve that repo's commit. No host call may bring it in."""
    other = tmp_path / "other"
    _git(tmp_path, "init", "-q", "-b", "main", str(other))
    tree = _git(tmp_path, "mktree", cwd=other, input="")
    secret = _git(tmp_path, "commit-tree", tree, "-m", "secret of another repo", cwd=other)
    work = tmp_path / "work"
    _git(tmp_path, "init", "-q", "-b", "main", str(work))
    (work / ".git" / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (work / ".git" / "objects" / "info" / "alternates").write_text(f"{other}/.git/objects\n")
    _git(tmp_path, "update-ref", "refs/heads/main", secret, cwd=work)  # the clone "has" it, through alternates
    spec = f"{secret}:refs/moshpit/incoming/{secret[:12]}"
    for protocols in ((), ("file",)):
        for refs in ([f"file://{work}", spec], [str(work), spec]):
            try:
                gitsafe.run_mirror(mirror, "fetch", "--no-tags", refs=refs, protocols=protocols)  # type: ignore[call-arg]
            except (gitsafe.ArgRefused, TypeError):
                pass
    assert gitsafe.run_mirror(mirror, "cat-file", "-e", refs=[secret]).returncode != 0


LOCAL_REMOTES = ["file:///abs/x.git", "/abs/x.git", "./x.git", "x.git", "../x.git", "file:/abs/x.git", "ext::sh -c evil",
                 "fd::3"]


@pytest.mark.parametrize("remote", LOCAL_REMOTES)
@pytest.mark.parametrize("sub,tail", [("ls-remote", []), ("push", [f"{SHA}:refs/heads/task/a"])])
def test_a_file_url_or_a_local_path_is_refused_as_the_remote_in_remote_mode(remote, sub, tail):
    args = ["ls-remote", "--refs"] if sub == "ls-remote" else ["push"]
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("remote", args, refs=[remote, *tail])


@pytest.mark.parametrize("remote", [r for r in LOCAL_REMOTES if r != "file:///abs/x.git"])
def test_even_with_the_test_seam_only_a_file_url_is_a_remote(remote, monkeypatch):
    monkeypatch.setattr(gitsafe, "EXTRA_PROTOCOLS", ("file",))
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("remote", ["ls-remote", "--refs"], refs=[remote])


@pytest.mark.parametrize("remote", LOCAL_REMOTES)
@pytest.mark.parametrize("args", [["ls-remote", "--refs"], ["push"], ["fetch"], ["clone"]])
def test_a_file_url_or_a_local_path_is_refused_as_the_remote_in_mirror_mode(remote, args):
    for protocols in ((), ("file",)):
        with pytest.raises(gitsafe.ArgRefused):
            gitsafe.guard_call("mirror", args, refs=[remote, f"{SHA}:refs/heads/task/a"], protocols=protocols)


# ---------------------------------------------------------------- B. format values are an allow list; gpg is pinned

LOG_FORMATS_OK = ["%H", "%h %s", "%H%x00%an%x00%ae%x00%at", "%T %P", "%cn,%ce,%ct", "%d%D%n", "commit: %H", "a-b_c.d:e"]
LOG_FORMATS_REFUSED = [
    "%GG", "%GT", "%G?", "%GS", "%GK", "%GF", "%GP", "%G", "%(signature)", "%(trailers)", "%(describe)",
    "%(refname)", "%B", "%b", "%e", "%N", "%gd", "%C(red)", "%w(1)", "%<(5)", "%>(5)", "%x41", "%x0", "%%", "%H%",
    "%", "%a", "%c", "%x", "%x00%G?", "%H %GG", "%(contents)", "%(raw)", "%+H", "% H", "%-H", "%H\n", "%an\n",
    "%(objectname)",
    # Benign placeholders that are simply not listed: widening the list must fail a test here, not pass silently.
    "%ad", "%aD", "%ai", "%ar", "%as", "%cd", "%cD", "%ci", "%cr", "%gD", "%gn", "%ge", "%gs", "%f", "%t", "%p", "%m",
    "%ae%ad", "%H %ad", "%s%b",
]
REF_FORMATS_OK = ["%(refname)", "%(objectname) %(objecttype)", "%(refname) %(upstream)", "%(objectname),%(refname)",
                  "%(objecttype)"]
REF_FORMATS_REFUSED = [
    "%(signature)", "%(contents)", "%(refname:short)", "%(upstream:track)", "%(objectname", "%(refname", "%H", "%(HEAD)",
    "%(trailers)", "%(creator)", "%(refname)%", "%(refname)\n", "%(", "%()", "%(refname) %GG", "%(raw)", "%(body)",
    "%(subject)", "%(authorname)", "%(describe)", "%(if)", "%(then)", "%(align:5)", "%00", "%x00",
    # Benign fields that are simply not listed (see LOG_FORMATS_REFUSED).
    "%(contents:subject)", "%(contents:body)", "%(authordate)", "%(committerdate)", "%(taggerdate)", "%(authoremail)",
    "%(parent)", "%(tree)", "%(objectsize)", "%(symref)", "%(push)", "%(worktreepath)", "%(refname:short)x",
    "%(refname:lstrip=2)", "%(upstream:short)", "%(objectname) %(contents:subject)",
]


@pytest.mark.parametrize("sub", ["log", "show"])
@pytest.mark.parametrize("fmt", LOG_FORMATS_OK)
def test_a_listed_placeholder_and_plain_text_make_an_allowed_format(sub, fmt):
    gitsafe.guard_call("mirror", [sub, f"--format={fmt}"], refs=["main"])


@pytest.mark.parametrize("sub", ["log", "show"])
@pytest.mark.parametrize("fmt", LOG_FORMATS_REFUSED)
def test_a_format_with_anything_else_is_refused(sub, fmt):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("mirror", [sub, f"--format={fmt}"], refs=["main"])


@pytest.mark.parametrize("fmt", REF_FORMATS_OK)
def test_for_each_ref_allows_only_its_own_listed_placeholders(fmt):
    gitsafe.guard_call("mirror", ["for-each-ref", f"--format={fmt}"])


@pytest.mark.parametrize("fmt", REF_FORMATS_REFUSED)
def test_for_each_ref_refuses_the_rest(fmt):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("mirror", ["for-each-ref", f"--format={fmt}"])


def test_a_ref_placeholder_in_a_log_format_and_a_log_placeholder_in_a_ref_format_are_each_refused():
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("mirror", ["log", "--format=%(refname)"], refs=["main"])
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("mirror", ["for-each-ref", "--format=%H"])


def test_the_gpg_programs_are_pinned_to_bin_false_on_every_call():
    opts = gitsafe.fixed_options()
    pairs = [(opts[i], opts[i + 1]) for i in range(0, len(opts), 2)]
    for key in ("gpg.program", "gpg.ssh.program", "gpg.x509.program"):
        assert ("-c", f"{key}=/bin/false") in pairs
    argv = gitsafe._build("git", "mirror", ["log"], ["main"], [], ())
    for key in ("gpg.program", "gpg.ssh.program", "gpg.x509.program"):
        assert f"{key}=/bin/false" in argv


def test_a_gpg_on_the_parent_path_is_never_run_by_a_format_call(tmp_path, mirror, monkeypatch):
    marker = tmp_path / "gpg-ran"
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    for name in ("gpg", "gpg2", "gpgsm", "ssh-keygen"):
        prog = bin_dir / name
        prog.write_text(f"#!/bin/sh\necho ran >> '{marker}'\nexit 1\n")
        prog.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    for fmt in ("%GG", "%G?", "%GT", "%(signature)"):
        with pytest.raises(gitsafe.ArgRefused):
            gitsafe.run_mirror(mirror, "log", f"--format={fmt}", refs=["main"])
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.run_mirror(mirror, "for-each-ref", "--format=%(signature)")
    assert gitsafe.run_mirror(mirror, "log", "--format=%H %an", refs=["main"]).returncode == 0
    assert not marker.exists()


# ---------------------------------------------------------------- C. a refs slot belongs to a subcommand that names its grammar

REFS_TAKERS = {
    ("mirror", "rev-parse"), ("mirror", "cat-file"), ("mirror", "log"), ("mirror", "show"), ("mirror", "diff"),
    ("mirror", "diff-tree"), ("mirror", "commit-tree"), ("mirror", "merge-tree"), ("mirror", "for-each-ref"),
    ("remote", "ls-remote"), ("remote", "push"), ("remote", "fetch"),
}


SUB_ROWS = (
    [("mirror", n) for n in ("rev-parse", "cat-file", "log", "show", "diff", "diff-tree", "hash-object", "write-tree",
                             "mktree", "commit-tree", "update-ref", "merge-tree", "gc", "for-each-ref", "symbolic-ref",
                             "fsck", "rev-list", "merge-base")]
    + [("remote", "ls-remote"), ("remote", "push"), ("remote", "fetch"), ("agent:read_head", "rev-parse"), ("agent:worktree", "worktree"),
       ("agent:worktree", "branch"), ("agent:upload", "upload-pack")]
)


def _sub(mode: str, name: str):
    if mode.startswith("agent:"):
        return gitsafe._SUBS_AGENT[mode.split(":", 1)[1]][name]
    return {"mirror": gitsafe._SUBS_MIRROR, "remote": gitsafe._SUBS_REMOTE}[mode][name]


def test_the_table_above_lists_every_subcommand_of_every_mode():
    every = {("mirror", n) for n in gitsafe._SUBS_MIRROR} | {("remote", n) for n in gitsafe._SUBS_REMOTE}
    every |= {(f"agent:{op}", n) for op, t in gitsafe._SUBS_AGENT.items() for n in t}
    assert every == set(SUB_ROWS)


@pytest.mark.parametrize("mode,name", SUB_ROWS, ids=[f"{m} {n}" for m, n in SUB_ROWS])
def test_a_subcommand_takes_refs_only_when_it_names_a_grammar_for_them(mode, name):
    sub = _sub(mode, name)
    takes = (mode, name) in REFS_TAKERS or (mode == "agent:read_head" and name == "rev-parse")
    probe = {"ls-remote": [URL, "refs/heads/task/a"], "push": [URL, f"{SHA}:refs/heads/task/a"],
             "fetch": [URL, "refs/heads/main:refs/moshpit/forge/main"]}.get(name, ["main"])
    if takes:
        try:
            sub.refs(probe, ("ssh",) if mode == "remote" else ())
        except gitsafe.ArgRefused:
            pytest.fail("a subcommand that should take refs refused its own probe")
    else:
        with pytest.raises(gitsafe.ArgRefused):
            sub.refs(["main"], ())


def test_update_ref_takes_its_words_and_no_refs():
    gitsafe.guard_call("mirror", ["update-ref", "refs/moshpit/probe", SHA, SHA])
    gitsafe.guard_call("mirror", ["update-ref", "refs/heads/main", SHA])
    for refs in (["main"], ["refs/heads/main"], [SHA], ["refs/replace/" + SHA]):
        with pytest.raises(gitsafe.ArgRefused):
            gitsafe.guard_call("mirror", ["update-ref", "refs/moshpit/probe", SHA], refs=refs)


UPDATE_REF_REFUSED = [
    ["update-ref", f"refs/replace/{SHA}", SHA], ["update-ref", "refs/replace/x", SHA], ["update-ref", "FOO_HEAD", SHA],
    ["update-ref", "HEAD", SHA], ["update-ref", "ORIG_HEAD", SHA], ["update-ref", "refs/tags/v1", SHA],
    ["update-ref", "refs/notes/x", SHA], ["update-ref", "refs/remotes/o/x", SHA], ["update-ref", "refs/stash", SHA],
    ["update-ref", "refs/heads/a..b", SHA], ["update-ref", "refs/moshpit/../tags/x", SHA],
    ["update-ref", "-d", "refs/heads/x"], ["update-ref", "--stdin"],
    ["update-ref", "--no-deref", "refs/heads/x", SHA], ["update-ref", "-m", "x", "refs/heads/x", SHA],
    ["update-ref", "refs/heads/x", "HEAD"], ["update-ref", "refs/heads/x", SHA, SHA, SHA],
    ["update-ref", "refs/heads"], ["update-ref", "refs/heads/"],
]


@pytest.mark.parametrize("args", UPDATE_REF_REFUSED, ids=[" ".join(a) for a in UPDATE_REF_REFUSED])
def test_update_ref_writes_only_a_local_branch_or_a_moshpit_ref(args):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("mirror", args)


# ---------------------------------------------------------------- D. one table per grammar, with its near misses
# Each row is valid up to a tail: a regex that matched a prefix (instead of the whole token) would let it through.

NEAR_MISSES = {
    "rev-parse word": [("mirror", None, ["rev-parse", t], [], []) for t in ("HEADx", "HEAD\n", "xHEAD", "HEAD ", "head")],
    "symbolic-ref word": [("mirror", None, ["symbolic-ref", t], [], []) for t in ("HEADx", "HEAD\n", "HEAD2")],
    "update-ref words": [
        ("mirror", None, ["update-ref", "refs/heads/a\n", SHA], [], []),
        ("mirror", None, ["update-ref", "refs/heads/a x", SHA], [], []),
        ("mirror", None, ["update-ref", "refs/heads/a", SHA + "0"], [], []),
        ("mirror", None, ["update-ref", "refs/heads/a", SHA[:-1]], [], []),
        ("mirror", None, ["update-ref", "refs/heads/a", SHA + "\n"], [], []),
        ("mirror", None, ["update-ref", "refs/heads/a", SHA, SHA + "0"], [], []),
        ("mirror", None, ["update-ref", "refs/heads/a", "A" * 40], [], []),
    ],
    "commit-tree values": [
        ("mirror", None, ["commit-tree", "-p", SHA + "0", "-m", "x"], ["main"], []),
        ("mirror", None, ["commit-tree", "-p", SHA + "\n", "-m", "x"], ["main"], []),
        ("mirror", None, ["commit-tree", "-m", "-x"], ["main"], []),
        ("mirror", None, ["commit-tree", "-m", "a" * 201], ["main"], []),
        ("mirror", None, ["commit-tree", "-m", "a\nb"], ["main"], []),
    ],
    "numbers": [("mirror", None, ["log", *a], [], []) for a in (
        ["-n", "12345"], ["-n", "1a"], ["-n", "1\n"], ["-n", ""], ["--max-count=12345"], ["--max-count=12a"],
        ["--max-count=1\n"], ["--max-count="])],
    "gc prune": [("mirror", None, ["gc", f"--prune={v}"], [], []) for v in (
        "nowx", "now\n", "1.days.agox", "1000.days.ago", "1.weeks.ago", "x1.days.ago", "all", "never")],
    "ref names": [("mirror", None, ["rev-parse", "--verify"], [r], []) for r in (
        "main\n", "main ", "main^{commit}x", "main^{tree}\n", "a//b", "-main", "main^{blob}", "a/../b", ".main", "main.",
        "a..b", "a b", "")],
    "log range": [("mirror", None, ["log"], r, []) for r in (
        [f"{SHA}..{SHA}\n"], [f"{SHA}..{SHA}0"], [f"{SHA}...{SHA}"], [f"{SHA}.."], [f"..{SHA}"], [f"^{SHA}"], ["main..task"],
        [f"{SHA}..--all"], [f"{SHA}..{SHA}", "main"], [f"{SHA}..{SHA}", f"{SHA}..{SHA}"])],
    "push spec": [("remote", None, ["push"], [URL, s], []) for s in (
        f"{SHA}:refs/heads/task/a b", f"{SHA}:refs/heads/task/a\n", f"{SHA}x:refs/heads/task/a",
        f"{SHA}:refs/heads/task/a/b", f"+{SHA}:refs/heads/task/a", f"{SHA}:refs/heads/task/a:x", f"{SHA}:refs/heads/main",
        "refs/heads/task/a:refs/heads/task/a\n", f"{SHA}:", ":refs/heads/task/a", f"{SHA}:refs/heads/task/a ",
        f"{SHA}:refs/heads/task/.a", f"{SHA}:refs/heads/task/a.", f"{SHA[:-1]}:refs/heads/task/a")],
    "ls-remote patterns": [("remote", None, ["ls-remote", "--refs"], [URL, p], []) for p in (
        "refs/heads/task/*x", "refs/heads/task/a*", "refs/heads/task/\n", "refs/heads/task/a\n", "refs/heads/*",
        "refs/heads/task/a/b", "refs/heads/task/*/", "refs/tags/*")],
    "ls-remote main": [("remote", None, ["ls-remote", "--refs"], [URL, *r], []) for r in (
        ["refs/heads/main\n"], ["refs/heads/main*"], ["refs/heads/"], ["refs/heads/-x"], ["refs/heads/a..b"], ["main"],
        ["refs/tags/main"], ["refs/heads/main", "refs/heads/dev"], ["refs/heads/task/a", "refs/heads/main"])],
    "remote urls": [("remote", None, ["ls-remote", "--refs"], [u], []) for u in (
        "ssh://git@host/x.git\n", "ssh://git@host/x.git junk", "ssh://git@host/x.git;", "git@host:x.git\n",
        "git@host:x.git;", "git@host:x.git x", "ssh://git@host:99999999/x.git", "ssh://-oProxy@host/x.git",
        "ssh://host/../x.git", "git@host:../x.git", "-oProxyCommand=x@h:y", "ssh://git@host/", "ssh://git@/x.git")],
    "worktree add": [("agent", "worktree", ["worktree", "add", "-b", b, p, r], [], []) for b, p, r in (
        ("task/a\n", "/abs/wt", "main"), ("task/a", "/abs/wt\n", "main"), ("task/a", "/abs/wt", "main\n"),
        ("task/a x", "/abs/wt", "main"), ("task/a/b", "/abs/wt", "main"), ("task/a", "/abs/wt ", "main"),
        ("task/a", "abs/wt", "main"), ("task/a", "/abs/wt", "-main"), ("main", "/abs/wt", "main"))],
    "worktree remove": [("agent", "worktree", ["worktree", "remove", p], [], []) for p in (
        "/abs/wt\n", "/abs/wt ", "abs/wt", "/abs/wt/", "-f", "/")],
    "branch delete": [("agent", "worktree", ["branch", "-D", b], [], []) for b in (
        "task/a\n", "task/a ", "task/a/b", "main", "task/", "task/-a", "-D")],
}
NEAR_ROWS = [(g, row) for g, rows in NEAR_MISSES.items() for row in rows]


@pytest.mark.parametrize("group,row", NEAR_ROWS, ids=[f"{g}:{i}" for i, (g, _) in enumerate(NEAR_ROWS)])
def test_a_token_that_is_valid_only_up_to_a_tail_is_refused(group, row):
    mode, op, args, refs, paths = row
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call(mode, args, refs=refs, paths=paths, operation=op)


NEAR_CONTROLS = [  # each group's valid form: the near misses above are one character away from these
    ("mirror", None, ["rev-parse", "HEAD"], [], []),
    ("mirror", None, ["symbolic-ref", "HEAD"], [], []),
    ("mirror", None, ["update-ref", "refs/heads/a", SHA, SHA], [], []),
    ("mirror", None, ["commit-tree", "-p", SHA, "-m", "x"], ["main"], []),
    ("mirror", None, ["log", "-n", "1234", "--max-count=12"], [], []),
    ("mirror", None, ["gc", "--prune=now"], [], []),
    ("mirror", None, ["gc", "--prune=1.days.ago"], [], []),
    ("mirror", None, ["rev-parse", "--verify"], ["main^{commit}"], []),
    ("remote", None, ["push"], [URL, f"{SHA}:refs/heads/task/a"], []),
    ("remote", None, ["push"], [URL, "refs/heads/task/a:refs/heads/task/a"], []),
    ("remote", None, ["ls-remote", "--refs"], [URL, "refs/heads/task/*", "refs/heads/task/a"], []),
    ("remote", None, ["ls-remote", "--refs"], ["git@host:org/x.git"], []),
    ("agent", "worktree", ["worktree", "add", "-b", "task/a", "/abs/wt", "main"], [], []),
    ("agent", "worktree", ["worktree", "remove", "/abs/wt"], [], []),
    ("agent", "worktree", ["branch", "-D", "task/a"], [], []),
]


@pytest.mark.parametrize("row", NEAR_CONTROLS, ids=[" ".join(r[2]) for r in NEAR_CONTROLS])
def test_the_valid_form_of_each_grammar_is_allowed(row):
    mode, op, args, refs, paths = row
    gitsafe.guard_call(mode, args, refs=refs, paths=paths, operation=op)


def test_a_token_over_the_size_cap_is_refused_whatever_its_shape():
    gitsafe.guard_call("mirror", ["rev-parse", "--verify"], refs=["a" * gitsafe._MAX_TOKEN])
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("mirror", ["rev-parse", "--verify"], refs=["a" * (gitsafe._MAX_TOKEN + 1)])
    gitsafe.guard_call("mirror", ["log"], refs=["main"], paths=["a" * gitsafe._MAX_TOKEN])
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("mirror", ["log"], refs=["main"], paths=["a" * (gitsafe._MAX_TOKEN + 1)])
    ok = "/" + "a" * (gitsafe._MAX_TOKEN - 1)
    gitsafe.guard_call("agent", ["worktree", "remove", ok], operation="worktree")
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("agent", ["worktree", "remove", ok + "a"], operation="worktree")
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("mirror", ["rev-parse", "--verify"], refs=["main"], paths=["a" * 5000])


DOTDOT = ["a/../b", "..", "../a", "a/..", "a/./b/../c", "./a", "a/", "/a", "a//b", "a/b/", "", ".", "-a", "a/-b/.."]


@pytest.mark.parametrize("path", DOTDOT)
def test_a_path_with_a_dot_segment_or_an_odd_shape_is_refused(path):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("mirror", ["log"], refs=["main"], paths=[path])


@pytest.mark.parametrize("path", ["a/b", ".claude/x", "a/.b", "a/b.c", "a_b/c-d", "+x", ".gitignore"])
def test_a_plain_relative_path_is_allowed(path):
    gitsafe.guard_call("mirror", ["log"], refs=["main"], paths=[path])


@pytest.mark.parametrize("path", ["/a/../b", "/..", "/a/..", "/a/./b", "/a//b", "/a/b/..", "//a", "/a/..b/.."])
def test_a_worktree_path_with_a_dot_segment_is_refused(path):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("agent", ["worktree", "remove", path], operation="worktree")
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("agent", ["worktree", "add", "-b", "task/a", path, "main"], operation="worktree")


@pytest.mark.parametrize("url", ["file:///a/../b", "file:///..", "file:///a/./b", "file:///a//b", "file:///a/b/.."])
def test_a_file_url_with_a_dot_segment_is_refused_even_with_the_seam(url, monkeypatch):
    monkeypatch.setattr(gitsafe, "EXTRA_PROTOCOLS", ("file",))
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("remote", ["ls-remote", "--refs"], refs=[url])
    gitsafe.guard_call("remote", ["ls-remote", "--refs"], refs=["file:///a/b.git"])


# packed-refs must be a regular file: a FIFO opens without blocking and would be read forever by a naive check

def test_a_packed_refs_that_is_a_fifo_is_refused_and_never_read(mirror):
    os.mkfifo(mirror / "packed-refs")
    with pytest.raises(gitsafe.MirrorRefused, match="regular file"):
        gitsafe.check_mirror(mirror)


# a process that crosses the output cap and exits before the reader runs is still over the cap

def test_a_process_that_crosses_the_cap_and_exits_before_the_reader_runs_is_flagged(tmp_path, monkeypatch):
    release = threading.Event()
    real_capture, real_kill = sandbox._Capture, sandbox._kill_group

    class LateCapture(real_capture):
        def run(self):
            release.wait(10)  # the child is long gone before anything reads its pipe
            super().run()

    def kill_then_release(pid):
        release.set()
        real_kill(pid)

    monkeypatch.setattr(sandbox, "_Capture", LateCapture)
    monkeypatch.setattr(sandbox, "_kill_group", kill_then_release)
    r = sandbox.run_host_group(["/bin/sh", "-c", "head -c 5000 /dev/zero"], cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
                               timeout=30, max_output=100)
    assert r.limit == "output" and r.returncode is None


# ---------------------------------------------------------------- E. a caller-named scratch dir is private

@pytest.mark.parametrize("mode", [0o755, 0o750, 0o705, 0o770, 0o777, 0o701])
def test_a_scratch_dir_that_others_can_enter_is_refused(mirror, tmp_path, mode):
    sc = tmp_path / "sc"
    sc.mkdir()
    sc.chmod(mode)
    with pytest.raises(gitsafe.ScratchRefused):
        gitsafe.run_mirror(mirror, "rev-parse", "--is-bare-repository", scratch=sc)


def test_a_private_scratch_dir_is_allowed(mirror, tmp_path):
    sc = tmp_path / "sc"
    sc.mkdir(mode=0o700)
    sc.chmod(0o700)
    assert gitsafe.run_mirror(mirror, "rev-parse", "--is-bare-repository", scratch=sc).returncode == 0
    assert Path(sc).exists()
