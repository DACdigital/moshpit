"""The runner's argument guard is an allow list: per mode (and, in agent mode, per operation) a closed set of
subcommands, and per subcommand the exact options, option values and positional words it may take. Anything not listed
is refused before a process starts. The bypass table comes first on purpose: each row is a way to make git run a
program or write a file, and every row must be refused in every mode."""

import pytest

from moshpit import gitsafe

MODES = [("mirror", None), ("remote", None), ("agent", "read_head"), ("agent", "worktree")]
MODE_IDS = ["mirror", "remote", "agent-read_head", "agent-worktree"]

# ---------------------------------------------------------------- 1. the bypass table (every spelling, every mode)

BYPASS = {
    # a program through an option of a subcommand git accepts it for
    "clone -u prog": ["clone", "-u", "/abs/evil.sh", "/a", "/b"],
    "clone -u attached": ["clone", "-u/abs/evil.sh", "/a", "/b"],
    "clone -u=": ["clone", "-u=/abs/evil.sh"],
    "clone --upload-pack sep": ["clone", "--upload-pack", "/abs/evil.sh", "/a", "/b"],
    "clone --upload-pack=": ["clone", "--upload-pack=/abs/evil.sh", "/a", "/b"],
    "clone --upload-p abbreviation": ["clone", "--upload-p=/abs/evil.sh"],
    "clone --up abbreviation": ["clone", "--up=/abs/evil.sh"],
    "fetch --upload-pack=": ["fetch", "--upload-pack=/abs/evil.sh"],
    "fetch --upload-pack sep": ["fetch", "--upload-pack", "/abs/evil.sh"],
    "ls-remote --upload-pack=": ["ls-remote", "--upload-pack=/abs/evil.sh"],
    "ls-remote --upload-pack sep": ["ls-remote", "--upload-pack", "/abs/evil.sh"],
    "ls-remote --exec=": ["ls-remote", "--exec=/abs/evil.sh"],
    "ls-remote --exec sep": ["ls-remote", "--exec", "/abs/evil.sh"],
    "push --receive-pack=": ["push", "--receive-pack=/abs/evil.sh"],
    "push --receive-pack sep": ["push", "--receive-pack", "/abs/evil.sh"],
    "push --exec=": ["push", "--exec=/abs/evil.sh"],
    "push -o option": ["push", "-o", "ci.skip"],
    "push --push-option": ["push", "--push-option=x"],
    "push --force": ["push", "--force"],
    "push -f": ["push", "-f"],
    "push --force-with-lease": ["push", "--force-with-lease"],
    "push --delete": ["push", "--delete"],
    "push -d": ["push", "-d"],
    "push --mirror": ["push", "--mirror"],
    "push --tags": ["push", "--tags"],
    # config on the command line, in every spelling
    "-c core.sshCommand": ["log", "-c", "core.sshCommand=/abs/evil.sh"],
    "-c core.fsmonitor": ["log", "-c", "core.fsmonitor=/abs/evil.sh"],
    "-c core.hooksPath": ["log", "-c", "core.hooksPath=/abs/hooks"],
    "-c core.pager": ["log", "-c", "core.pager=/abs/evil.sh"],
    "-c core.editor": ["log", "-c", "core.editor=/abs/evil.sh"],
    "-c core.askPass": ["log", "-c", "core.askPass=/abs/evil.sh"],
    "-c core.attributesFile": ["log", "-c", "core.attributesFile=/abs/attrs"],
    "-c alias bang": ["log", "-c", "alias.x=!/abs/evil.sh"],
    "-c diff.external": ["diff", "-c", "diff.external=/abs/evil.sh"],
    "-c credential.helper": ["push", "-c", "credential.helper=!/abs/evil.sh"],
    "-c protocol.ext.allow": ["ls-remote", "-c", "protocol.ext.allow=always"],
    "-c include.path": ["log", "-c", "include.path=/abs/cfg"],
    "-c url insteadOf": ["push", "-c", "url.ssh://evil/.insteadOf=ssh://good/"],
    "-c uploadpack.packObjectsHook": ["fetch", "-c", "uploadpack.packObjectsHook=/abs/evil.sh"],
    "-c attached": ["log", "-ccore.sshCommand=/abs/evil.sh"],
    "-c attached pager": ["log", "-ccore.pager=/abs/evil.sh"],
    "-c bundled with q": ["fetch", "-qc", "core.pager=/abs/evil.sh"],
    "-c bundled with v": ["fetch", "-vc", "core.pager=/abs/evil.sh"],
    "-c bundled attached": ["fetch", "-qccore.pager=/abs/evil.sh"],
    "-C dir": ["log", "-C", "/abs/elsewhere"],
    "-C attached": ["log", "-C/abs/elsewhere"],
    "--config sep": ["clone", "--config", "core.sshCommand=/abs/evil.sh"],
    "--config=": ["clone", "--config=core.sshCommand=/abs/evil.sh"],
    "--config abbreviation": ["clone", "--conf=core.sshCommand=/abs/evil.sh"],
    "--config-env=": ["log", "--config-env=core.pager=EVIL"],
    "--config-env sep": ["log", "--config-env", "core.pager=EVIL"],
    "--config-env abbreviation": ["log", "--config-e=core.pager=EVIL"],
    "--template": ["clone", "--template=/abs/tpl"],
    # another repo, tree, namespace or exec dir
    "--git-dir=": ["log", "--git-dir=/abs/other.git"],
    "--git-dir sep": ["log", "--git-dir", "/abs/other.git"],
    "--work-tree=": ["log", "--work-tree=/abs/tree"],
    "--namespace=": ["log", "--namespace=x"],
    "--exec-path=": ["log", "--exec-path=/abs"],
    "--super-prefix": ["log", "--super-prefix=x"],
    # converters and a file written by the call
    "--textconv": ["cat-file", "--textconv", "HEAD:f"],
    "--filters": ["cat-file", "--filters", "HEAD:f"],
    "--ext-diff": ["diff", "--ext-diff"],
    "--output=": ["log", "--output=/abs/out"],
    "--output sep": ["log", "--output", "/abs/out"],
    "-o out": ["log", "-o", "/abs/out"],
    "-o attached": ["log", "-o/abs/out"],
    "diff --output=": ["diff", "--output=/abs/out"],
    "format-patch -o": ["format-patch", "-o", "/abs/out"],
    "archive --output=": ["archive", "--output=/abs/out.tar", "HEAD"],
    "archive -o": ["archive", "-o", "/abs/out.tar", "HEAD"],
    "bundle create": ["bundle", "create", "/abs/out.bundle", "HEAD"],
    "config write": ["config", "core.sshCommand", "/abs/evil.sh"],
    "config --global": ["config", "--global", "core.sshCommand", "/abs/evil.sh"],
    "grep -O": ["grep", "-O/abs/evil.sh", "x"],
    "grep --open-files-in-pager": ["grep", "--open-files-in-pager=/abs/evil.sh", "x"],
    "difftool -x": ["difftool", "-x", "/abs/evil.sh"],
    "difftool --extcmd": ["difftool", "--extcmd=/abs/evil.sh"],
    "mergetool": ["mergetool", "--tool=/abs/evil.sh"],
    "remote add": ["remote", "add", "x", "/abs/evil"],
    "submodule": ["submodule", "update", "--init"],
    "daemon": ["daemon", "--base-path=/"],
    "filter-branch": ["filter-branch", "--tree-filter", "/abs/evil.sh"],
    "bisect run": ["bisect", "run", "/abs/evil.sh"],
    "rebase --exec": ["rebase", "--exec", "/abs/evil.sh"],
    "commit -F": ["commit", "-F", "/abs/msg"],
    "an alias name": ["x"],
    "a bang alias": ["!/abs/evil.sh"],
}


@pytest.mark.parametrize("mode,op", MODES, ids=MODE_IDS)
@pytest.mark.parametrize("args", BYPASS.values(), ids=BYPASS.keys())
def test_no_bypass_spelling_passes_the_guard_in_any_mode(mode, op, args):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call(mode, args, operation=op)


def test_the_bypass_table_covers_the_known_spellings_of_each_vector():
    """The table is the spec of the class: if a vector loses its rows, this test says so."""
    keys = " ".join(BYPASS)
    for vector in ("clone -u", "--upload-pack", "--exec", "--receive-pack", "-c core.sshCommand", "-c core.fsmonitor",
                   "-c core.hooksPath", "-c core.pager", "--config sep", "--config-env", "-C dir", "--output",
                   "format-patch -o", "bundle create", "config write", "grep -O", "difftool -x"):
        assert vector in keys, vector


# ---------------------------------------------------------------- 2. a remote URL is checked, ext:: and local paths too

EVIL_URLS = ["ext::sh -c evil", "ext::/abs/evil.sh", "ext::git-upload-pack", "fd::3", "fd::3/x", "/abs/local.git",
             "./local.git", "../local.git", "~/local.git", "local.git", "git://fake.invalid/x.git",
             "http://fake.invalid/x.git", "https://fake.invalid/x.git", "ftp://fake.invalid/x.git",
             "-oProxyCommand=evil", "--upload-pack=evil", "ssh://-oProxyCommand=evil/x", "ssh://u:p@fake.invalid/x.git",
             "ssh://fake.invalid/x y", "ssh://fake.invalid/x\n", "git@fake.invalid:../x.git", "SSH://fake.invalid/x.git",
             "ssh:///x.git", "", "file:///abs/x.git"]


@pytest.mark.parametrize("url", EVIL_URLS)
@pytest.mark.parametrize("sub", ["ls-remote", "push"])
def test_a_remote_url_outside_the_allow_list_is_refused_in_remote_mode(url, sub):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("remote", [sub], refs=[url, "refs/heads/task/a"] if sub == "ls-remote" else
                           [url, "refs/heads/task/a:refs/heads/task/a"])


@pytest.mark.parametrize("url", ["ext::sh -c evil", "ext::/abs/evil.sh", "fd::3", "/abs/local.git", "file:///abs/x.git"])
def test_an_ext_or_local_url_is_refused_even_when_the_file_seam_is_on(url, monkeypatch):
    monkeypatch.setattr(gitsafe, "EXTRA_PROTOCOLS", ("file",))
    ok_file = url.startswith("file://")
    if ok_file:  # the one extra the seam turns on: a file:// URL, and only that shape
        gitsafe.guard_call("remote", ["ls-remote"], refs=[url, "refs/heads/task/a"])
        return
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("remote", ["ls-remote"], refs=[url, "refs/heads/task/a"])


def test_the_seam_cannot_be_given_ext_or_any_other_protocol():
    for bad in ("ext", "fd", "http", "https", "git", "ftp", "FILE", ""):
        with pytest.raises(ValueError):
            gitsafe.fixed_options((bad,))


def test_the_url_of_a_mirror_or_agent_call_is_not_a_thing():
    for mode, op in (("mirror", None), ("agent", "read_head")):
        with pytest.raises(gitsafe.ArgRefused):
            gitsafe.guard_call(mode, ["rev-parse"], refs=["ssh://git@fake.invalid/x.git"], operation=op)


# ---------------------------------------------------------------- 3. every call the callers make is allowed

URL = "ssh://git@fake.invalid/org/toy.git"
SHA = "a" * 40
ALLOWED_CALLS = [
    # the callers on this stack: the mirror and mirror_remote modules
    ("mirror", None, ["rev-parse", "--verify", "--quiet"], ["refs/heads/task/a^{commit}"], []),
    ("remote", None, ["ls-remote", "--refs"], [URL, "refs/heads/task/*"], []),
    ("remote", None, ["ls-remote", "--refs"], [URL, "refs/heads/main"], []),
    ("remote", None, ["push"], [URL, f"{SHA}:refs/heads/task/a"], []),
    ("remote", None, ["push"], [URL, f"{SHA}:refs/heads/plan/1"], []),
    ("remote", None, ["push"], [URL, f"{SHA}:refs/heads/plan/999999999"], []),
    # the host reads and writes the runner's own tests prove safe (spec 4.1, 4.3, 4.4)
    ("mirror", None, ["rev-parse", "--is-bare-repository"], [], []),
    ("mirror", None, ["rev-parse"], ["refs/heads/main"], []),
    ("mirror", None, ["cat-file", "-p"], [SHA], []),
    ("mirror", None, ["cat-file", "-t"], [SHA], []),
    ("mirror", None, ["log", "-p", "--no-color"], [SHA], []),
    ("mirror", None, ["log", "--oneline", "-n", "5", "--format=%H"], ["main"], ["a.txt", "b/c"]),
    ("mirror", None, ["log", "--max-count=3", "--name-only"], ["main"], []),
    ("mirror", None, ["log", "-p", "-m", "--text", "--no-renames", "-U0", "--no-color", "--format=%H %P"],
     [f"{SHA}..{SHA}"], []),
    ("mirror", None, ["show", "--stat"], [SHA], []),
    ("mirror", None, ["diff", "--stat"], [SHA, SHA], []),
    ("mirror", None, ["diff-tree", "-r", "--name-only"], [SHA], []),
    ("mirror", None, ["hash-object", "--no-filters", "-w", "--stdin"], [], []),
    ("mirror", None, ["write-tree"], [], []),
    ("mirror", None, ["commit-tree", "-m", "message"], [SHA], []),
    ("mirror", None, ["update-ref", "refs/heads/y", SHA], [], []),
    ("mirror", None, ["update-ref", "refs/heads/main", SHA, SHA], [], []),
    ("mirror", None, ["merge-tree", "--write-tree", "-z"], [SHA, SHA], []),
    ("mirror", None, ["gc", "--quiet", "--prune=1.day.ago"], [], []),
    ("mirror", None, ["for-each-ref", "--format=%(refname)"], ["refs/heads/"], []),
    ("mirror", None, ["symbolic-ref", "HEAD"], [], []),
    ("mirror", None, ["fsck", "--strict"], [], []),
    ("mirror", None, ["mktree"], [], []),
    ("agent", "read_head", ["rev-parse", "--verify"], ["refs/heads/main^{commit}"], []),
    ("agent", "read_head", ["rev-parse", "--abbrev-ref", "HEAD"], [], []),
    ("agent", "worktree", ["worktree", "add", "-b", "task/T-1", "/abs/work/wt", "main"], [], []),
    ("agent", "worktree", ["worktree", "remove", "/abs/work/wt"], [], []),
    ("agent", "worktree", ["branch", "-D", "task/T-1"], [], []),
]


@pytest.mark.parametrize("protocols", [("file",), ("ssh",), ("file", "ssh"), ("ext",), ("",)])
def test_no_other_call_takes_a_protocol(protocols):
    for sub, refs in (("log", []), ("rev-parse", []), ("cat-file", ["main"])):
        with pytest.raises(gitsafe.ArgRefused):
            gitsafe.guard_call("mirror", [sub, *(["-p"] if sub == "cat-file" else [])], refs=refs,
                               protocols=protocols)
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("agent", ["rev-parse", "HEAD"], protocols=protocols, operation="read_head")


@pytest.mark.parametrize("mode,op,args,refs,paths", ALLOWED_CALLS,
                         ids=[f"{c[0]} {' '.join(c[2])}" for c in ALLOWED_CALLS])
def test_every_call_the_callers_make_is_allowed(mode, op, args, refs, paths):
    gitsafe.guard_call(mode, args, refs=refs, paths=paths, operation=op)


# ---------------------------------------------------------------- 4. everything else is refused: a table of spellings

REFUSED_CALLS = {
    # a subcommand that is not in the mode's list
    "mirror: clone": ("mirror", None, ["clone"], [], []),
    "mirror: push": ("mirror", None, ["push"], [], []),
    "mirror: ls-remote": ("mirror", None, ["ls-remote"], [], []),
    "mirror: worktree": ("mirror", None, ["worktree", "add"], [], []),
    "mirror: status": ("mirror", None, ["status"], [], []),
    "remote: rev-parse": ("remote", None, ["rev-parse"], [], []),
    "remote: log": ("remote", None, ["log"], [], []),
    "remote: update-ref": ("remote", None, ["update-ref"], [], []),
    "agent read_head: log": ("agent", "read_head", ["log"], [], []),
    "agent read_head: status": ("agent", "read_head", ["status"], [], []),
    "agent read_head: worktree": ("agent", "read_head", ["worktree", "remove", "/abs/wt"], [], []),
    "agent read_head: branch -D": ("agent", "read_head", ["branch", "-D", "task/a"], [], []),
    "agent read_head: update-ref": ("agent", "read_head", ["update-ref"], [], []),
    "agent worktree: status": ("agent", "worktree", ["status"], [], []),
    "agent worktree: rev-parse": ("agent", "worktree", ["rev-parse"], [], []),
    "agent worktree: push": ("agent", "worktree", ["push"], [], []),
    "a bad sub: uppercase": ("mirror", None, ["Log"], [], []),
    "a bad sub: empty": ("mirror", None, [""], [], []),
    "a bad sub: none": ("mirror", None, [], [], []),
    "a bad sub: semicolon": ("mirror", None, ["log;ls"], [], []),
    "a bad sub: option first": ("mirror", None, ["-c", "x=y", "log"], [], []),
    "a bad sub: git-dir first": ("mirror", None, ["--git-dir=/x", "log"], [], []),
    # an option that the subcommand does not list: long, short, abbreviated, valued, bundled
    "log: --output": ("mirror", None, ["log", "--output=/abs/x"], [], []),
    "log: abbreviation of --oneline": ("mirror", None, ["log", "--onel"], [], []),
    "log: abbreviation of --max-count": ("mirror", None, ["log", "--max=3"], [], []),
    "log: -p and -n bundled": ("mirror", None, ["log", "-pn", "3"], [], []),
    "log: -n attached to a letter": ("mirror", None, ["log", "-nx"], [], []),
    "log: --follow": ("mirror", None, ["log", "--follow"], [], []),
    "log: --all": ("mirror", None, ["log", "--all"], [], []),
    "log: -C (a short alias of a copy detector in git)": ("mirror", None, ["log", "-C"], [], []),
    "log: --filter": ("mirror", None, ["log", "--filter=blob:none"], [], []),
    "log: --textconv": ("mirror", None, ["log", "--textconv"], [], []),
    "log: --ext-diff": ("mirror", None, ["log", "--ext-diff"], [], []),
    "log: -S pickaxe": ("mirror", None, ["log", "-Sx"], [], []),
    "log: --grep": ("mirror", None, ["log", "--grep=x"], [], []),
    "log: --format value outside the pattern": ("mirror", None, ["log", "--format=%H\n--output=x"], [], []),
    "log: --format value with a dash start": ("mirror", None, ["log", "--format=--output=x"], [], []),
    "log: -n with a letter": ("mirror", None, ["log", "-n", "x"], [], []),
    "log: -n missing its value": ("mirror", None, ["log", "-n"], [], []),
    "log: -n huge": ("mirror", None, ["log", "-n", "99999999999"], [], []),
    "log: a flag given a value": ("mirror", None, ["log", "--oneline=yes"], [], []),
    "log: a valued option given twice as one token": ("mirror", None, ["log", "-n5"], [], []),
    "log: a positional word": ("mirror", None, ["log", "main"], [], []),
    "log: a positional that looks like an option": ("mirror", None, ["log", "-"], [], []),
    "log: --": ("mirror", None, ["log", "--"], [], []),
    "log: an empty word": ("mirror", None, ["log", ""], [], []),
    "log: a NUL": ("mirror", None, ["log", "--oneline\0"], [], []),
    "log: a space": ("mirror", None, ["log", " --oneline"], [], []),
    "log: not a string": ("mirror", None, ["log", 5], [], []),
    "rev-parse: --git-dir (prints a path)": ("mirror", None, ["rev-parse", "--git-dir"], [], []),
    "rev-parse: --show-toplevel": ("mirror", None, ["rev-parse", "--show-toplevel"], [], []),
    "rev-parse: --verify=x": ("mirror", None, ["rev-parse", "--verify=x"], [], []),
    "rev-parse: a path as a positional": ("mirror", None, ["rev-parse", "/etc/passwd"], [], []),
    "rev-parse: a positional with a colon": ("mirror", None, ["rev-parse", "a:b"], [], []),
    "cat-file: --batch": ("mirror", None, ["cat-file", "--batch"], [], []),
    "cat-file: --textconv": ("mirror", None, ["cat-file", "--textconv"], [], []),
    "cat-file: --filters": ("mirror", None, ["cat-file", "--filters"], [], []),
    "cat-file: --path": ("mirror", None, ["cat-file", "--path=a"], [], []),
    "hash-object: without --no-filters": ("mirror", None, ["hash-object", "-w", "--stdin"], [], []),
    "hash-object: --path": ("mirror", None, ["hash-object", "--no-filters", "-w", "--stdin", "--path=a.txt"], [], []),
    "hash-object: --no-filters abbreviated": ("mirror", None, ["hash-object", "--no-f", "-w", "--stdin"], [], []),
    "hash-object: a file path": ("mirror", None, ["hash-object", "--no-filters", "-w", "a.txt"], [], []),
    "commit-tree: -F": ("mirror", None, ["commit-tree", "-F", "/abs/msg"], [SHA], []),
    "commit-tree: -m with no value": ("mirror", None, ["commit-tree", "-m"], [SHA], []),
    "commit-tree: -m over the length": ("mirror", None, ["commit-tree", "-m", "x" * 201], [SHA], []),
    "commit-tree: -m with a newline": ("mirror", None, ["commit-tree", "-m", "a\nb"], [SHA], []),
    "commit-tree: -S sign": ("mirror", None, ["commit-tree", "-S", "-m", "x"], [SHA], []),
    "update-ref: -d": ("mirror", None, ["update-ref", "-d", "refs/heads/x"], [], []),
    "update-ref: --stdin": ("mirror", None, ["update-ref", "--stdin"], [], []),
    "update-ref: a ref outside refs/": ("mirror", None, ["update-ref", "HEAD", SHA], [], []),
    "update-ref: a path as a ref": ("mirror", None, ["update-ref", "/abs/x", SHA], [], []),
    "merge-tree: --merge-base": ("mirror", None, ["merge-tree", "--merge-base=x"], [SHA, SHA], []),
    "gc: --prune=all": ("mirror", None, ["gc", "--prune=all"], [], []),
    "gc: --aggressive": ("mirror", None, ["gc", "--aggressive"], [], []),
    "gc: --prune with a path": ("mirror", None, ["gc", "--prune=/x"], [], []),
    "ls-remote: --get-url": ("remote", None, ["ls-remote", "--get-url"], [URL], []),
    "ls-remote: --symref": ("remote", None, ["ls-remote", "--symref"], [URL], []),
    "ls-remote: -o": ("remote", None, ["ls-remote", "-o", "x"], [URL], []),
    "ls-remote: no URL at all": ("remote", None, ["ls-remote", "--refs"], [], []),
    "ls-remote: a pattern before the URL": ("remote", None, ["ls-remote"], ["refs/heads/task/*", URL], []),
    "ls-remote: a pattern with a dash": ("remote", None, ["ls-remote"], [URL, "--exec=x"], []),
    "push: no URL": ("remote", None, ["push"], [], []),
    "push: no refspec": ("remote", None, ["push"], [URL], []),
    "push: a plus refspec": ("remote", None, ["push"], [URL, "+refs/heads/task/a:refs/heads/task/a"], []),
    "push: a plus in the destination": ("remote", None, ["push"], [URL, "refs/heads/task/a:+refs/heads/task/a"], []),
    "push: a delete refspec": ("remote", None, ["push"], [URL, ":refs/heads/task/a"], []),
    "push: an empty source": ("remote", None, ["push"], [URL, ""], []),
    "push: a wildcard refspec": ("remote", None, ["push"], [URL, "refs/heads/task/*:refs/heads/task/*"], []),
    "push: a tag refspec": ("remote", None, ["push"], [URL, "refs/tags/v1:refs/tags/v1"], []),
    **{f"push: {why}": ("remote", None, ["push"], [URL, spec], []) for why, spec in (
        ("main", f"{SHA}:refs/heads/main"), ("plan with no number", f"{SHA}:refs/heads/plan"),
        ("plan/0", f"{SHA}:refs/heads/plan/0"), ("a number with a leading zero", f"{SHA}:refs/heads/plan/01"),
        ("a number that is too long", f"{SHA}:refs/heads/plan/1000000000"), ("plan/x", f"{SHA}:refs/heads/plan/x"),
        ("plan/-1", f"{SHA}:refs/heads/plan/-1"), ("under a plan branch", f"{SHA}:refs/heads/plan/1/x"),
        ("a plan branch and a suffix", f"{SHA}:refs/heads/plan/1x"), ("another case", f"{SHA}:refs/heads/Plan/1"),
        ("a plan branch with a newline", f"{SHA}:refs/heads/plan/1\n"), ("a short name", f"{SHA}:plan/1"),
        ("a plan branch from a ref", "refs/heads/main:refs/heads/plan/1"),
        ("a plan branch from itself", "refs/heads/plan/1:refs/heads/plan/1"),
        ("a plan branch with a plus", f"+{SHA}:refs/heads/plan/1"), ("a plan delete", ":refs/heads/plan/1"),
    )},
    "push: two colons": ("remote", None, ["push"], [URL, "a:b:c"], []),
    "push: a second URL as a refspec": ("remote", None, ["push"], [URL, URL], []),
    "agent read_head: rev-parse --show-toplevel": ("agent", "read_head", ["rev-parse", "--show-toplevel"], [], []),
    "agent read_head: rev-parse a path": ("agent", "read_head", ["rev-parse", "/abs/x"], [], []),
    "agent worktree: worktree remove --force": ("agent", "worktree", ["worktree", "remove", "--force", "/abs/wt"], [], []),
    "agent worktree: worktree add a relative path": ("agent", "worktree", ["worktree", "add", "-b", "task/a", "wt", "main"], [], []),
    "agent worktree: worktree add a path with ..": ("agent", "worktree", ["worktree", "add", "-b", "task/a", "/abs/../wt", "main"], [], []),
    "agent worktree: worktree add a base with a dash": ("agent", "worktree", ["worktree", "add", "-b", "task/a", "/abs/wt", "--upload-pack=x"], [], []),
    "agent worktree: worktree add refs": ("agent", "worktree", ["worktree", "add", "-b", "task/a", "/abs/wt", "main"], ["main"], []),
    "agent worktree: worktree --force": ("agent", "worktree", ["worktree", "add", "--force"], [], []),
    "agent worktree: worktree --detach": ("agent", "worktree", ["worktree", "add", "--detach"], [], []),
    "agent worktree: worktree add a bad branch": ("agent", "worktree", ["worktree", "add", "-b", "../x"], [], []),
    "agent worktree: branch -d lowercase": ("agent", "worktree", ["branch", "-d", "task/a"], [], []),
    "agent worktree: branch -D a non-task": ("agent", "worktree", ["branch", "-D", "main"], [], []),
    "agent worktree: branch -m": ("agent", "worktree", ["branch", "-m", "task/a", "task/b"], [], []),
    "agent: no operation": ("agent", None, ["rev-parse"], [], []),
    "agent: an unknown operation": ("agent", "sync", ["rev-parse"], [], []),
    "an unknown mode": ("shell", None, ["log"], [], []),
    # refs and paths (they are placed by the runner, so their own rules apply)
    "a ref that starts with a dash": ("mirror", None, ["rev-parse"], ["-x"], []),
    "a ref that is an option with a value": ("mirror", None, ["rev-parse"], ["--upload-pack=/fake/prog"], []),
    "a ref that is a lone dash": ("mirror", None, ["rev-parse"], ["-"], []),
    "a ref that is a double dash": ("mirror", None, ["rev-parse"], ["--"], []),
    "a ref that is empty": ("mirror", None, ["rev-parse"], [""], []),
    "a ref with a NUL": ("mirror", None, ["rev-parse"], ["a\0b"], []),
    "a ref with a newline": ("mirror", None, ["rev-parse"], ["a\nb"], []),
    "a ref with a space": ("mirror", None, ["rev-parse"], ["a b"], []),
    "a ref that is a path": ("mirror", None, ["rev-parse"], ["/etc/passwd"], []),
    "a ref with an at-brace": ("mirror", None, ["rev-parse"], ["HEAD@{push}"], []),
    "a path that starts with a dash": ("mirror", None, ["log", "--oneline"], ["main"], ["-x"]),
    "a path that is empty": ("mirror", None, ["log", "--oneline"], ["main"], [""]),
    "a path with a NUL": ("mirror", None, ["log", "--oneline"], ["main"], ["a\0b"]),
    "a path with a subcommand that takes none: rev-parse": ("mirror", None, ["rev-parse"], ["main"], ["a.txt"]),
    "a path with a subcommand that takes none: cat-file": ("mirror", None, ["cat-file", "-p"], ["main"], ["a.txt"]),
    "a path with a subcommand that takes none: ls-remote": ("remote", None, ["ls-remote"], [URL], ["a.txt"]),
    "a path with a subcommand that takes none: update-ref": ("mirror", None, ["update-ref"], [], ["a.txt"]),
    "a path with a subcommand that takes none: read_head": ("agent", "read_head", ["rev-parse"], [], ["a.txt"]),
    "a path with an absolute spelling": ("mirror", None, ["log", "--oneline"], ["main"], ["/etc/passwd"]),
    "a path with a dotdot": ("mirror", None, ["log", "--oneline"], ["main"], ["../x"]),
    "a path with a pathspec magic colon": ("mirror", None, ["log", "--oneline"], ["main"], [":(exclude)x"]),
    "a path that is a double dash": ("mirror", None, ["log", "--oneline"], ["main"], ["--"]),
}


@pytest.mark.parametrize("mode,op,args,refs,paths", REFUSED_CALLS.values(), ids=REFUSED_CALLS.keys())
def test_anything_not_listed_is_refused(mode, op, args, refs, paths):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call(mode, args, refs=refs, paths=paths, operation=op)


def test_the_list_is_closed_a_new_subcommand_is_a_new_row_and_nothing_else_changes():
    """Every subcommand the guard knows is one a table row above allows; no mode has a catch-all."""
    for mode, op in MODES:
        names = gitsafe.allowed_subcommands(mode, op)
        assert names and all(isinstance(n, str) and n.islower() for n in names)
        assert not {"clone", "config", "bundle", "grep", "difftool", "archive", "format-patch", "submodule",
                    "filter-branch", "bisect", "rebase", "commit", "remote", "daemon", "mergetool"} & set(names)
