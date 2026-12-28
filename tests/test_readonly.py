"""Plain read commands pass without a gate; anything that may write still goes to the gate."""

import os

import pytest

from moshpit.workers import readonly as _ro
from moshpit.workers.readonly import html_to_text

_WD = {"path": ""}


def _work(fn, *args):
    """(result, steps): the characters and path components the guard looked at while `fn` ran. Counted work does not
    depend on the speed of the machine, so a bound on it cannot flake."""
    _ro.WORK[0] = 0
    result = fn(*args)
    return result, _ro.WORK[0]


@pytest.fixture(autouse=True)
def _workdir(tmp_path):
    """An empty workdir for each test (no directory is made when the module is imported)."""
    _WD["path"] = str(tmp_path)


def read_only_bash(command, workdir=None):
    return _ro.read_only_bash(command, workdir or _WD["path"])


READS = [
    "cat specs/R-1.md",
    "cat .moshpit/specs/R-1.md .moshpit/specs/R-2.md | head -20 && ls design/v2 && cat design/v2/screens.yaml",
    "ls -la && head -50 roadmap.yaml | grep -n item",
    "find . -name '*.md' -type f",
    "grep -rn TODO src | sort | uniq -c",
    "git log --oneline -20",
    "git diff main -- src/app.py",
    "wc -l src/a.py src/b.py",
]
WRITES = [
    "",
    "rm -rf build",
    "cat a > b",
    "echo x >> notes.md",
    "cat $(ls)",
    "cat `ls`",
    "find . -name '*.tmp' -delete",
    "find . -exec rm {} \\;",
    "sort -o out.txt in.txt",
    "git push origin main",
    "git commit -m x",
    "git log --output=x.txt",
    "FOO=1 cat a",
    "/usr/bin/cat a",
    "python3 -c 'print(1)'",
    "sed -i s/a/b/ f",
    "cat a & rm b",
    "curl http://127.0.0.1:8795/v1/health",
    "for f in a; do rm $f; done",
    "cat 'unclosed",
    "diff <(cat a) b",
]


ONE_WORD = [
    "sh", "bash", "zsh", "dash", "python", "python3", "node", "perl", "ruby", "php", "env", "curl", "wget", "nc",
    "ssh", "scp", "vim", "vi", "nano", "emacs", "pip", "npm", "uv", "make", "cargo", "rm", "mv", "cp", "touch",
    "mkdir", "chmod", "kill", "sudo", "tee", "dd", "xargs", "exec", "nohup", "time", "command", "builtin", "eval",
    "source", ".", "alias", "export", "set", "unset", "read", "trap", "wait", "sleep", "yes", "if", "while",
    "case", "select", "{", "}", "(", ")", "!", "[[", "function", "script", "./script", "../script", "/bin/sh",
    "/usr/bin/env", "~/run", "cats", "ca", "CAT", "Cat", "ls.", "git", "git-shell", "gitt", "ls\r", "x=1",
    "FOO=1 sh", "do rm", "then sh", "done sh", "fi sh",
]
BYPASSES = [
    "cat a; sh", "cat a && sh", "cat a || sh", "cat a | sh", "cat a | xargs rm", "cat a\nsh", "cat a\n\nrm b",
    "cat a \\\nrm b", "cat a;\\\nrm b", "cat a; FOO=1 sh", "cat a | env sh", "cat a | nohup sh", "cat a && time sh",
    "cat a && command rm b", "echo $(sh)", "echo `sh`", "echo \"$(sh)\"", "cat <(sh)", "cat a >b", "cat a 2>b",
    "cat a &>b", "cat a >&2", "cat <b", "cat <<EOF", "cat a |& sh", "cat a & sh", "cat a ;; sh", "cat a;(sh)",
    "cat a; { sh; }", "for f in a; do sh; done", "for f in a; do cat; done; sh", "for f in $(sh); do cat; done",
    "if cat a; then sh; fi", "while cat a; do sh; done", "cd x && sh", "echo a; /bin/sh", "echo a; ./script",
    # a '#' is not a comment to the checker, so the text after it is still checked
    "echo a#b; rm x", "echo a#b\nrm x", "cat a # note\nrm b", "cat a #x\nsh", "echo a #; rm b", "echo a\\#b; rm x",
    "echo '#'; rm x", 'echo "#"; rm x',
]
OPTION_WRITES = [
    "rg --pre sh x", "rg --pre=sh x", "rg -n --pre ./filter x .", "rg --hostname-bin sh x",
    "rg --hostname-bin=sh x", "sort -ox in", "sort -rox in", "sort a -ox", "sort -o x a", "sort --o=x a",
    "sort --ou x a", "sort --output=x a", "sort --compress-program=sh a", "sort --compress-program sh a",
    "sort --compr=sh a", "uniq in out", "uniq -c in out", "tree -o x", "tree -ao x", "tree --output x",
    "tree --output=x", "file -C", "file --compile", "git diff --ext-diff", "git log -p --ext-diff",
    "git show --ext-diff x", "git diff --textconv", "git diff --output=x", "git diff --output x",
    "git -c core.pager=sh log", "git -c diff.external=sh diff --ext-diff", "git --exec-path=x log",
    "find . -fprintf x y", "find . -execdir rm {} +", "find . -ok rm {} \\;", "find . -okdir rm {} \\;",
    "find . -fls x", "find . -fprint0 x",
]
STILL_READS = [
    "sort -r a", "sort -n -k2 a", "sort -t o a", "sort -u a", "uniq a", "uniq -c a",
    "uniq", "tree -a", "tree -L 2", "file a", "file -b a", "rg x src", "rg -n -i x src", "git diff --stat",
    "git log -p", "git show HEAD", "find . -name x -print", "head -n5 a", "head -n 5 a", "head -20 a", "tail -c 100 a", "sort -k1,2 a", "sort -t, -k2 a",
    "cut -d, -f1 a", "cut -d: -f1,3 a", "grep -A3 x a", "grep -e x -e y a", "grep --include='*.py' x .",
    "grep -rn --exclude-dir=.git x .", "egrep -i x a", "fgrep -w x a", "rg --glob '*.py' x", "rg -tpy x",
    "ls -lah --color=never", "echo --- && echo -n x", "echo ---", "stat -c %s a", "diff -u a b", "tr -d x",
    "git log --oneline --graph --all", "git log -n 5 --author=x", "git diff --stat -w main", "git log -20",
    "git show HEAD --name-only", "git status --porcelain -b", "git ls-files -o --exclude-standard",
    "git blame -L 1,5 a", "git rev-parse --show-toplevel", "git diff -U5 a", "find . -maxdepth 2 -type d -print0",
    "find . -name a -o -name b -not -path x",
]
UNLISTED_OPTIONS = [
    "cat --made-up a", "cat -Z a", "ls --zzz", "ls -j", "head --made-up a", "tail -F a", "wc -x a",
    "grep --exclude-from=x y .", "grep --made-up x", "egrep --made-up x", "fgrep -Y x", "rg --made-up x",
    "rg -z x", "rg --search-zip x", "rg --pre-glob '*.x' x", "sort --made-up a", "sort -T x a", "sort -S1 a",
    "uniq --made-up a", "diff -l a b", "diff --paginate a b", "diff --to-file=x a", "stat --made-up a",
    "file -z a", "file --uncompress a", "tree -R", "tree --made-up", "basename --made-up a", "dirname -q a",
    "nl --made-up a", "cut --made-up a", "tr -q a b", "find . -newermt x", "find . -printf x", "find . -quit",
    "find . --made-up", "git log --made-up", "git log --paginate", "git -p log", "git --paginate log",
    "git --git-dir=x log", "git -C x log", "git log -Q", "git show --made-up", "git diff --no-index a b",
    "git status --made-up", "git ls-files --made-up", "git blame --made-up a", "git rev-parse --made-up",
]


# Round 2: bypasses from the review of the first round. Every one must go to the gate.
REVIEW_BYPASSES = [
    # 1: $'...' quoting
    "echo $'\\'' ; touch PWNED ; #'",
    # 2: brace expansion makes an option
    "sort {-o,PWNED} in.txt", "find in.txt {-exec,touch,PWNED} \\;", "find victim.txt {-delete,-print}",
    # 3: parameter expansion makes an option
    "sort ${a:--o} PWNED in.txt", "for x in -o; do sort $x PWNED in.txt; done", "rg $x foo", "find . $x",
    # 4: parameter expansion runs commands
    "echo ${x:=\\$\\(touch\\ PWNED\\)} ${x@P}", "echo ${x:=a[\\$\\(touch\\ PWNED\\)]} ${a[x]}",
    # 5: for assigns exported variables
    "for PATH in .; do cat a; done", "for HOME in .; do git status; done",
    # 6: uniq output file
    "echo hi | uniq - PWNED", "uniq -- -in PWNED", "uniq a b", "uniq a -", "uniq - -",
    # 7: tree value letter does not end the word
    "tree -Lo 1 PWNED", "tree -L1o PWNED", "tree -Po x PWNED",
    # 8: glob turns a file name into an option
    "rg foo *", "sort *", "find *", "git log *", "tree *", "cat ?", "cat [a]", "cat a*",
    # 9 and 10 are below (paths); more characters bash would interpret
    "echo ~", "cat ~/x", "echo $HOME", "echo ${HOME}", "echo \"$HOME\"", "echo \"`id`\"", "echo \"\\x\"",
    "echo 'a\\b'", "echo a!b", "echo #x", "echo a ;", "echo a;echo b", "echo a\rb", "echo a\x00b", "echo é",
    "echo a\nb", "cat a || cat b", "cat a |& cat", "cat a && && cat", "cat a &&", "&& cat a", "| cat a",
    "cat a &&& cat b", "echo (a)", "echo a<b", "echo $'a'", "echo $\"a\"", "echo {a,b}", "echo \"a\"'",
]
KEYWORD_COMMANDS = [
    "for", "while", "until", "if", "case", "select", "function", "do", "done", "then", "time cat a", "coproc cat",
    "eval cat a", "exec cat a", "source x", ". x", "export A=1", "declare A=1", "typeset A=1", "local A=1",
    "readonly A=1", "set -e", "alias cat=rm", "command cat a", "builtin cat a", "trap x EXIT", "A=1", "A=1 cat a",
    "cat a | time cat", "cat a && eval x", "PATH=x cat a",
]
OPTION_FORMS = [
    "sort -rob", "sort -ro x", "sort -bo x", "tree -ao x", "cat -Ao", "sort --rev a", "grep --max=1 x a",
    "git log --onel", "git log --max-c=1", "rg --glo x", "cat --show a", "ls --recurs", "grep --ignore x",
    "cat -nofile", "wc -lofile a", "sort --made-up=1 a",
]
REFUSED_EVERYDAY = [  # common reads that the character allow list sends to the gate
    "wc -l src/*.py", "git diff HEAD~1", "grep -n TODO src/*.py", "echo a#b", "cat a # note", "echo x ; echo y",
    'cd specs && for f in R-1 R-2; do cat $f.md; done', "grep 'a$' f", "find . ( -name a -o -name b )",
    "do cat a", "then ls", "done", "fi", "grep --include=*.py x .", "cat a || cat b",
]
OUTSIDE_PATHS = [
    "cat /etc/hostname", "cd / && ls", "cat /proc/self/environ", "ls /", "ls ..", "cat ../x", "cat a/../../x",
    "cat a/..", "cd ..", "cd a/../b", "cd /tmp", "cd", "cd -", "cd ~", "cd a b", "cd -P a", "head -n 1 /etc/passwd",
    "find / -name x", "find .. -name x", "grep -f /etc/passwd x", "grep -f../x y .", "grep -f/etc/passwd y .",
    "grep --file=/etc/passwd y .", "grep --file=../x y .", "git show HEAD:../x", "git log -- ../x",
    "git log -- /etc", "diff a /etc/passwd", "stat /", "tree /", "tree ..", "rg x /", "rg x ..", "ls -d ~",
    "echo ..", "ls --hide=/x", "cat '/etc/hostname'", "cat \"../x\"", "cat '~'", "cat ./..", "ls ./../x",
    "file /etc/passwd", "git diff --no-index /etc/a b", "wc -l /dev/zero", "ls /*", "git ls-files ../x",
]
BASH_STILL_READS = [
    "cat specs/R-1.md", "cat 'a b'", "echo \"two words\"", "echo 'a;b|c'", "grep 'a.*b' src",
    "find . -name '*.md' -type f", "echo a\"b\"c", "ls -la | head -5", "git diff HEAD", "git show HEAD:a.py",
    "git log --since=2.weeks", "cat a.md b.md", "sort -n a | uniq -c", "uniq a", "uniq -c a", "uniq -f 1",
    "echo ''", "echo a%b", "echo a@b+c,d:e", "cat src/x/y.py", "cat ./x",
    "head -n 5 a && tail -n 5 a", "tree -L 2", "tree -a -L 2 -I x", "cat a..b", "cat ..a", "cat a.. ",
]


@pytest.mark.parametrize("cmd", REVIEW_BYPASSES + KEYWORD_COMMANDS + OPTION_FORMS + OUTSIDE_PATHS + REFUSED_EVERYDAY)
def test_round_two_bypasses_and_outside_paths_go_to_the_gate(cmd):
    assert not read_only_bash(cmd)


@pytest.mark.parametrize("cmd", BASH_STILL_READS)
def test_everyday_reads_inside_the_workdir_still_pass(cmd):
    assert read_only_bash(cmd)


@pytest.fixture
def tree(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x").write_text("secret\n")
    wd = tmp_path / "wd"
    (wd / "real").mkdir(parents=True)
    (wd / "real" / "y").write_text("y\n")
    (wd / "link").symlink_to(outside, target_is_directory=True)
    (wd / "inner").symlink_to(wd / "real", target_is_directory=True)
    return str(wd)


@pytest.mark.parametrize("cmd", [
    "cat link/x", "cd link && cat x", "ls && cd link && cat x", "ls link", "cat ./link/x", "cd link", "grep -R foo .",
    "grep --dereference-recursive foo .", "grep -rR foo .", "rg -L foo", "rg --follow foo", "find -L .",
    "find . -L", "find -H .", "find . -follow", "tree -l", "tree -al", "ls -L", "ls -LR", "ls --dereference",
    "diff -r a b", "cat =ls", "echo =ls", "ls =cat", "cd real && cd ../link && cat x", "cd link | cat x",
    "cat x | cd link", "grep -f link/x y .", "git show HEAD:link/x",
])
def test_symlink_escapes_following_flags_and_zsh_equals_go_to_the_gate(tree, cmd):
    assert not _ro.read_only_bash(cmd, tree)


@pytest.mark.parametrize("cmd", [
    "cat inner/y", "cat real/y", "ls -la", "grep -r foo .", "rg foo", "find . -name y",
    "tree -a", "ls -R", "echo a=b", "git log --oneline",
])
def test_a_symlink_that_stays_inside_the_worktree_is_still_allowed(tree, cmd):
    assert _ro.read_only_bash(cmd, tree)


def test_diff_on_directories_with_an_inner_symlink_goes_to_the_gate(tree):
    wd = os.path.join(tree, "..")
    outside = os.path.join(wd, "outside")
    for d in ("d1", "d2"):
        os.mkdir(os.path.join(tree, d))
    os.symlink(os.path.join(outside, "x"), os.path.join(tree, "d1", "x"))
    open(os.path.join(tree, "d2", "x"), "w").write("y\n")
    assert not _ro.read_only_bash("diff d1 d2", tree)
    assert not _ro.read_only_bash("diff d1 real", tree)
    assert not _ro.read_only_bash("diff -u . d2", tree)
    assert _ro.read_only_bash("diff real/y d2/x", tree)


@pytest.mark.parametrize("cmd", ["cd a", "cd real && cat y", "cd real && ls", "ls && cd real", "cd ./x", "cd .moshpit/specs"])
def test_every_cd_goes_to_the_gate(tree, cmd):
    assert not _ro.read_only_bash(cmd, tree)


def test_file_f_goes_to_the_gate():
    assert not read_only_bash("file -f x")
    assert not read_only_bash("file -bf x")
    assert read_only_bash("file -b x")


@pytest.mark.parametrize("cmd", [
    "cd " + "a/" * 2040 + " && cat " + "b " * 2040,
    "cd a" + " && cd a" * 1023,
    "cat " + "a/" * 2000,
    "cat " + "a " * 300,
    "cat " + "a/" * 65,
])
def test_slow_inputs_do_bounded_work_and_are_gated(cmd):
    ok, steps = _work(read_only_bash, cmd)
    assert not ok
    assert steps <= len(cmd) + _ro.MAX_STEPS + 1  # one pass over the text, plus the path-component budget


def test_a_long_option_value_is_split_once():
    cmd = "grep -e" + "a:," * 2728
    _, steps = _work(read_only_bash, cmd)  # one word: its verdict does not matter, its work does
    assert steps <= len(cmd) + _ro.MAX_STEPS + 1


def test_word_and_component_caps_still_allow_normal_commands():
    assert read_only_bash("cat " + " ".join(f"f{i}" for i in range(200)))
    assert read_only_bash("cat " + "a/" * 40 + "b")


def test_unknown_workdir_goes_to_the_gate():
    assert not _ro.read_only_bash("cat a", None)
    assert not _ro.read_only_bash("cat a", "")


def test_a_one_megabyte_command_is_gated_before_any_work():
    cmd = "echo " + "a" * 1_000_000
    ok, steps = _work(_ro.read_only_bash, cmd, _WD["path"])
    assert not ok
    assert steps == 0  # the length cap answers before a character is read
    assert _ro.read_only_bash("echo " + "a" * 1000, _WD["path"])  # a normal command still passes


def test_the_guard_fails_closed_on_any_exception(monkeypatch):
    import moshpit.workers.readonly as ro

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(ro, "_segment_ok", boom)
    assert ro.read_only_bash("cat a") is False
    assert ro.read_only_bash(None) is False  # type: ignore[arg-type]


def test_nothing_the_guard_accepts_creates_or_removes_a_file(tmp_path):
    """Run every accepted input through bash in a scratch directory: the files stay as they were."""
    import subprocess

    (tmp_path / "specs").mkdir()
    for n in ("a", "b", "in.txt", "victim.txt", "specs/R-1.md", "-o", "--pre=sh"):
        (tmp_path / n).write_text("x\n")
    before = sorted(p.name for p in tmp_path.rglob("*"))
    accepted = [c for c in READS + STILL_READS + BASH_STILL_READS if read_only_bash(c)]
    assert accepted
    for cmd in accepted:
        subprocess.run(["bash", "-c", cmd], cwd=tmp_path, capture_output=True, timeout=20,
                       env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
        assert sorted(p.name for p in tmp_path.rglob("*")) == before, cmd


@pytest.mark.parametrize("cmd", STILL_READS)
def test_reads_next_to_the_tightened_rules_still_pass(cmd):
    assert read_only_bash(cmd)


@pytest.mark.parametrize("cmd", ONE_WORD)
def test_a_single_word_that_is_not_listed_goes_to_the_gate(cmd):
    assert not read_only_bash(cmd)


@pytest.mark.parametrize("cmd", BYPASSES)
def test_chaining_substitution_redirection_and_comments_do_not_hide_a_write(cmd):
    assert not read_only_bash(cmd)


@pytest.mark.parametrize("cmd", UNLISTED_OPTIONS)
def test_an_option_that_is_not_on_the_commands_list_goes_to_the_gate(cmd):
    assert not read_only_bash(cmd)


@pytest.mark.parametrize("cmd", OPTION_WRITES)
def test_options_that_write_or_run_a_program_go_to_the_gate(cmd):
    assert not read_only_bash(cmd)


@pytest.mark.parametrize("cmd", READS)
def test_plain_reads_pass(cmd):
    assert read_only_bash(cmd)


@pytest.mark.parametrize("cmd", WRITES)
def test_anything_else_goes_to_the_gate(cmd):
    assert not read_only_bash(cmd)


def test_html_to_text_keeps_visible_text_only():
    html = ("<html><head><title>x</title><style>.a{}</style></head><body><h2>Gates</h2><script>bad()</script>"
            "<ul><li>Scope sign-off</li><li>Merge &amp; release</li></ul><img alt='chain ok'/>"
            "<input placeholder='Reason'><table><tr><td>A. Owner</td><td>3 h</td></tr></table></body></html>")
    out = html_to_text(html)
    assert out.splitlines()[0] == "## Gates"
    assert "- Scope sign-off" in out and "- Merge & release" in out
    assert "[alt: chain ok]" in out and "[placeholder: Reason]" in out and "| A. Owner | 3 h" in out
    assert "bad()" not in out and ".a{}" not in out and "x" not in out.split()


def test_html_text_tool_stays_in_the_workdir(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from moshpit.runs.manager import _Tools

    wd = tmp_path / "wd"
    (wd / "design").mkdir(parents=True)
    (wd / "design" / "a.html").write_text("<p>Hello</p>")
    (wd / "notes.md").write_text("x")
    (tmp_path / "other.html").write_text("<p>secret</p>")
    tools = _Tools(None, SimpleNamespace(spec=SimpleNamespace(workdir=str(wd))))
    assert asyncio.run(tools.html_text("design/a.html")) == "Hello"
    for bad, err in (("../other.html", PermissionError), (str(tmp_path / "other.html"), PermissionError),
                     ("notes.md", ValueError), ("design/b.html", FileNotFoundError)):
        with pytest.raises(err):
            asyncio.run(tools.html_text(bad))


def test_html_text_tool_replaces_bad_bytes_and_reports_an_unreadable_file_without_the_path(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from moshpit.runs.manager import _Tools
    from moshpit.safe_read import ReadError

    wd = tmp_path / "wd"
    wd.mkdir()
    (wd / "a.html").write_bytes(b"<p>caf\xe9 ok</p>")  # Latin-1, not UTF-8
    (wd / "dir.html").mkdir()
    tools = _Tools(None, SimpleNamespace(spec=SimpleNamespace(workdir=str(wd))))
    assert asyncio.run(tools.html_text("a.html")) == "caf\ufffd ok"
    (wd / "dir.html").rmdir()
    (wd / "locked.html").write_text("<p>x</p>")
    (wd / "locked.html").chmod(0)
    try:
        if os.access(wd / "locked.html", os.R_OK):
            return  # running as root: nothing is unreadable
        with pytest.raises(ReadError) as e:
            asyncio.run(tools.html_text("locked.html"))
        assert str(e.value).startswith("locked.html cannot be read: PermissionError") and str(wd) not in str(e.value)
    finally:
        (wd / "locked.html").chmod(0o644)


def _symlink_tree(root, n=2040, reps=20):
    os.symlink(".", os.path.join(root, "B"))
    os.symlink("B/" * n, os.path.join(root, "A"))
    return "cat " + " ".join(f"A/{i}=A/{i + 1}" for i in range(reps - 1))


def test_a_symlink_tree_is_resolved_with_bounded_work(tmp_path):
    cmd = _symlink_tree(str(tmp_path))
    assert len(cmd) < 8192 and len(cmd.split()) < 256
    _, steps = _work(_ro.read_only_bash, cmd, str(tmp_path))  # the verdict may be either; the work may not
    assert steps <= len(cmd) + _ro.MAX_STEPS + 1
    assert not _ro.read_only_bash(cmd, str(tmp_path))  # fail closed above 40 link expansions


def test_the_bounded_walk_still_resolves_normal_links(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_text("x")
    os.symlink("d", tmp_path / "ok")
    os.symlink("/", tmp_path / "out")
    assert _ro.read_only_bash("cat ok/f", str(tmp_path))
    assert not _ro.read_only_bash("cat out/etc/passwd", str(tmp_path))
    assert not _ro.read_only_bash("cat " + " ".join(f"f{i}" for i in range(600)), str(tmp_path))


@pytest.mark.parametrize("cmd,classes", [
    ("${X:-cd} a", ["dollar", "brace"]), ("c{d,} a", ["brace"]), ("c\\d a", ["backslash"]), ("'c'd a", ["quote-join"]),
    ('c""d a', ["quote-join"]), ('"c"d a', ["quote-join"]), ("echo `id`", ["backtick"]),
    ("grep 'a b' f", []), ('git log -S "x y"', []), ("echo 'it''s'", ["quote-join"]),
    ("echo \"it's\"", []), ("git -C dir log", []),
    ("c? ..", ["glob"]), ("[c]d ..", ["glob"]), ("ls *.py", ["glob"]), ("c(d|x) ..", ["glob"]),
    ("eval c? ..", ["glob"]), ("builtin c?", ["glob"]), ("t'r'ap 'x' EXIT", ["quote-join"]),
    ("ev\\al x", ["backslash"]), ("bash -c 'ev'\"al\" x", ["quote-join"]), ("echo trapdoor", []),
    # quoted text is plain now: eval, source and trap are denied as unlisted command words (`listed_only`)
    ("trap 'c? ..' DEBUG", []), ("bash -c 'c? ..'", []), ("git log && eval x", []), (". <(printf 'c%s ..' d)", []),
    ("find . -name '*.py'", []), ('grep "a?" f', []), ("grep -rn source src", []), ("grep . f", []),
    ("echo eval", []), ("cat x.sh | head", []), ("echo \"(a)\"", []), ("grep -E 'a{2}' f", [])])
def test_build_classes(cmd, classes):
    assert _ro.build_classes(cmd) == classes


def test_a_quoted_glob_is_still_accepted_and_an_unquoted_one_is_not(tmp_path):
    assert _ro.read_only_bash("find . -name '*.py'", str(tmp_path))
    assert not _ro.read_only_bash("ls *.py", str(tmp_path))


def test_the_accepted_commands_are_unchanged_by_the_quoted_build_rules(tmp_path):
    for cmd in ("find . -name '*.py'", "grep -rn 'foo bar' src", "rg 'a[.]b' src", "git diff", "git log -p",
                "grep -rn trap src", "rg -g '*.py' foo"):
        assert _ro.read_only_bash(cmd, str(tmp_path)), cmd


def test_command_shape_caps_the_first_word():
    assert _ro.command_shape("a" * 100 + " x", [])["first_word"] == "a" * 32
    assert _ro.command_shape("a" * 32 + " x", [])["first_word"] == "a" * 32


def test_command_shape_keeps_no_text():
    assert _ro.command_shape("git log $SECRET /etc/x", ["dollar"]) == {"first_word": "git", "classes": ["dollar"], "length": 22}
    assert _ro.command_shape("TOKEN=abc ls", [])["first_word"] == "?" and _ro.command_shape("${X} a", [])["first_word"] == "?"


def test_more_than_max_paths_candidates_within_the_word_limit_is_gated(tmp_path):
    ok = "cat " + " ".join(f"a{i}=b{i}=c{i}" for i in range(127))  # 508 candidates
    assert len(ok.split()) <= _ro.MAX_WORDS and _ro.read_only_bash(ok, str(tmp_path))
    bad = "cat " + " ".join(f"a{i}=b{i}=c{i}" for i in range(129))  # 516 candidates
    assert len(bad.split()) <= _ro.MAX_WORDS and not _ro.read_only_bash(bad, str(tmp_path))


def _link_chain(root, n):
    for i in range(n):
        os.symlink(f"l{i + 1}" if i < n - 1 else ".", os.path.join(root, f"l{i}"))


def test_a_chain_of_more_than_max_links_is_gated_and_forty_is_not(tmp_path):
    _link_chain(str(tmp_path), 41)
    assert not _ro.read_only_bash("cat l0", str(tmp_path))
    assert _ro.read_only_bash("cat l1", str(tmp_path))  # 40 expansions


def test_a_link_loop_is_gated(tmp_path):
    os.symlink("b", tmp_path / "a")
    os.symlink("a", tmp_path / "b")
    assert not _ro.read_only_bash("cat a", str(tmp_path))


def test_a_path_over_max_steps_components_with_few_links_is_gated(tmp_path):
    os.symlink("./" * 2000 + "B", tmp_path / "A")
    os.symlink("./" * 2000 + "C", tmp_path / "B")
    os.symlink("./" * 2000 + ".", tmp_path / "C")  # 3 links, about 6000 components
    assert not _ro.read_only_bash("cat A", str(tmp_path))
    os.symlink("./" * 1000 + ".", tmp_path / "D")  # about 1000 components: fine
    assert _ro.read_only_bash("cat D", str(tmp_path))


# Forms that reached the human gate in earlier review rounds. A read-only role may ask only when every command word
# of every part is a listed program, so each one is denied.
LEAKED = [
    # builtins that run text: mapfile/readarray callbacks, history replay, aliases of the operator's shell
    "mapfile -c 1 -C eval a < <(printf ';c%s ..' d)", "readarray -c 1 -C eval a < <(printf ';c%s ..' d)",
    "cat x; mapfile -c 1 -C eval a < <(printf ';c%s ..' d)", "set -o history; history -s 'xd ..'; fc -s x=c",
    "history -s 'xd ..'", "fc -s x=c", "print -s 'xd ..'; print -s y; r x=c xd", "r x=c xd", "fc -e : -1",
    "-", "1", "2 x", "cat a && -", "cat a | 1",
    # trap in every spelling
    "trap 'cd ..' DEBUG", "trap : DEBUG", "t'r'ap 'x' EXIT", "\"trap\" x EXIT", "'trap' x EXIT", "tr\\ap x EXIT",
    "builtin trap x EXIT", "cat a; trap x EXIT", "cat a && command trap x DEBUG",
    # source and eval, quoted, split and in any part
    "'eval' x", "\"source\" x", "e'v'al x", "so\"u\"rce x", "ev\\al x", "'.' x", ". x", "source x", "builtin source x",
    "command . x", "cat a | . /dev/stdin", "cat a && eval x", "bash -c \"e'v'al x\"", "sh -c 'source x'",
    # globs and words built at run time
    "c? ..", "[c]d ..", "c* ..", "ca? x", "c(d|x) ..", "cat a; c? ..", "${X:-cd} a", "c{d,} a", "$'\\x63d' a",
    "`echo c`d a", "$(echo c)d a", "X=c; ${X}d a", "$X a", "=cat a",
    # every compound form
    "cd ..", "(cd a)", "{ cd a; }", "cat a; { eval x; }", "cat $(eval x)", "cat `eval x`", "cat <(eval x)",
    "diff <(cat a) >(eval x)", "(eval x)", "cat a || eval x", "cat a & eval x", "cat a\neval x", "cat a |& eval x",
    "! cat a", "if cat a; then eval x; fi", "for x in a; do cat x; done", "while cat a; do ls; done",
    "time cat a", "X=1 cat a", "cat a #x\neval x", "cat <<EOF\nx\nEOF", "cat \"$(eval x)\"", "cat \"`eval x`\"",
    "f() { cat a; }", "function f { cat a; }", "case a in a) eval x;; esac", "[[ -n a ]]", "[ -n a ]",
    # programs that run their arguments, and builtins
    "env cat a", "xargs cat", "nice cat a", "timeout 1 cat a", "sudo cat a", "sh -c 'cat a'", "bash x", "zsh -c x",
    "python -c x", "python3 x", "uv run pytest", "pytest -q", "echo a | sh", "printf x", "exec cat a", "export X=1",
    "alias x=y", "declare x", "noglob cat a", "nocorrect cat a", "jq . a | sh", "builtin cat a", "command cat a",
    # git: config and exec-path, aliases
    "git -c core.pager=sh log", "git -ccore.pager=sh log", "git --exec-path=. log", "git --exec-path",
    "git --config-env=core.pager=X log", "git x", "git lg", "git '!sh'", "git -C dir -c a=b log", "git --bogus log",
    "git", "git -C", "git --no-pager -c a=b diff", "cat a | git -c a=b log", "git config core.pager sh",
    "git grep -Osh x", "git grep --open-files-in-pager=sh x", "git bisect run sh", "git rebase --exec sh",
    "git fetch --upload-pack=sh", "git help -w log",
    # git: another repo's config runs a program (diff.external), abbreviated and combined options, subcommands that
    # are not on the read list, options that run or write
    "git --git-dir=sub --work-tree=. diff", "git -C sub show --ext-diff", "git -C dir log", "git -C sub status",
    "git --git-dir sub log", "git --work-tree=. log", "git --namespace=x log", "git grep --open=./x c",
    "git grep --o=./x c", "git grep --open-files=./x c", "git grep -iO./x c", "git grep -nOx c", "git grep -O x c",
    "git log --ext-diff", "git log --ext", "git show --textconv x", "git cat-file --textconv HEAD:x",
    "git cat-file --filters HEAD:x", "git diff --output=../x", "git diff --outp=../x", "git log --output=x",
    "git difftool -y -x ./script HEAD~1", "git mergetool", "git config core.pager sh", "git archive HEAD",
    "git format-patch -1", "git diff --no-index a b", "git log --onelin",
    "git diff --stat --ignore-all", "git --no-pager -C sub log", "git -P -C sub log", "git blame --contents x a",
    "git reflog", "git remote -v", "git stash list", "git branch -D x", "git tag -d x", "git notes list",
    "git bisect log", "git worktree list", "git submodule status", "git fsck", "git gc", "git var -l",
    # find: actions that run, write or delete
    *[f"find . -name x {a} y" for a in ("-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0",
                                         "-fprintf", "-fls")],
    "find . '-exec' cat '{}' ';'", "cat a | find . -delete", "find . -delete#", "find . -name x -delete#",
    "find . -printf x", "find . -ls", "find . -newermt x", "find . -files0-from x", "find . -D x", "find . -L",
    "find . -follow", "find . -quit", "find . -execdi x", "find . -fprint2 x",
    # a glob character of the operator's shell (EXTENDED_GLOB): `x#`, `^x`, `x~y`
    "find . -delet#", "find . ^x", "find . -name x~y", "cat a#", "ls ^a", "ls a~b", "git log HEAD~1",
    # tail follows a file until the call times out
    "tail -f a", "tail -F a", "tail --follow a", "tail --follow=name a", "tail -fn 5 a", "tail -n 5 -f a",
    "tail --retry a", "tail -s 1 a",
    # rg and sort: options that run a program
    "rg --hostname-bin=./x foo", "rg --hostname-bin ./x foo", "rg --hostname-b=./x foo", "rg --hostname=./x foo",
    "rg --pr=cat x", "rg -z x", "rg --search-zip x", "rg --follow x", "rg -L x", "rg --no-config x",
    "rg --pre cat x", "rg --pre=cat x", "rg --pre-glob '*' x", "rg --pre-glob='*' x", "cat a | rg --pre cat x",
    "sort --compress-program=sh a", "sort --compress-prog=sh a", "sort --compress-program sh a",
    # paths to programs
    "./cat a", "/usr/local/bin/cat a", "/tmp/cat a", "bin/cat a", "/usr/bin/sh x", "/usr/bin/../bin/cat a",
    "~/bin/cat a", "/bin/eval x", "/usr/bin/git -c a=b log", "/usr/bin/find . -exec x ;", "cat a | ./x",
    # options of every listed program are on its list, and output files are never named
    "sort -o out a", "sort --output=out a", "sort -oout a", "uniq a b", "uniq -c a out", "tree -o out", "tree -oout",
    "file -C -m x", "file -C", "jq -n env", "jq . a", "cat --bogus a", "cat -Z a", "ls --bogus", "ls -P a",
    "head -x a", "wc --files0-from=x", "wc -z a", "grep --exclude-from=x p a", "grep --bogus p a",
    "diff --to-file=x a", "diff --bogus a b", "cut --bogus a", "tr --bogus a b", "stat --printf=x a",
    "tree --bogus", "tree -R", "file --bogus a", "head --bogus a",
    # a part with a redirection and no word: zsh runs READNULLCMD, or the redirect empties a file
    "cat a; <x", "cat a && > src/x.py", "cat a; >x", "cat a | <x", "<x", "> x", "cat a; 2> x", "cat a\n<x",
    "(<x)", "cat a || >> x",
]
ASKABLE = ["find . -name '*.py'", "grep -rn 'foo bar' src", "rg 'a[.]b' src", "git diff", "git log -p",
           "rg -g '*.py' foo", "cat a | grep b", "git --no-pager log -p", "cat a > out",
           "git diff --stat 'HEAD~1'", "git diff --cached -w", "git diff -U5 a", "git log --oneline -5 --author=x",
           "git log -n 5 --since=2.weeks", "git log --pretty=format:'%h %s' -S x", "git show --stat HEAD",
           "git status --short -b", "git status --porcelain=v2", "git blame -L 1,5 -w a", "git grep -n -i foo",
           "git grep -iw -e foo -e bar", "git grep -C3 foo", "git ls-files -o --exclude-standard", "git ls-tree -r HEAD",
           "git rev-parse --show-toplevel", "git rev-parse --abbrev-ref HEAD", "git cat-file -p HEAD:x",
           "git shortlog -sn", "git describe --tags", "git rev-list --count HEAD", "git for-each-ref --format='%(refname)'",
           "git show-ref --tags", "git merge-base --is-ancestor a b", "git name-rev --name-only HEAD",
           "rg -n -i foo src", "rg --type py -l foo", "rg --files-with-matches --max-count 1 foo", "tail -n 5 a",
           "tail -5 a", "find . -type f -mtime -3 -size +1M", "find . '(' -name a -o -name b ')' -print",
           "find . -not -path './x/*' -name '*.md'", "find src -maxdepth 2 -mindepth 1 -type d",
           "grep -rn x src 2>/dev/null | head -5", "find . -name '*.py' -print0", "(cat a)", "cat a; ls",
           "git log --oneline | head", "/usr/bin/cat a", "/bin/ls -la", "/usr/bin/git log",
           "cat a && sort b | uniq -c", "tree -L 2", "diff a b", "stat a", "file a", "wc -l a", "cut -d: -f1 a",
           "tr a b < x", "tail -n 5 a", "git show HEAD:x", "rg --type py foo", "find . -newer a -print"]


@pytest.mark.parametrize("cmd", LEAKED)
def test_a_command_word_that_is_not_a_listed_program_is_never_askable(cmd):
    assert not _ro.listed_only(cmd, _ro.DEFAULT_PROGRAMS), cmd


@pytest.mark.parametrize("cmd", ASKABLE)
def test_plain_reads_of_listed_programs_stay_askable(cmd):
    assert _ro.listed_only(cmd, _ro.DEFAULT_PROGRAMS), cmd


def test_the_default_list_has_no_builtin_and_no_program_that_runs_its_arguments():
    assert _ro.DEFAULT_PROGRAMS == {"cat", "ls", "head", "tail", "wc", "grep", "rg", "find", "git", "diff", "sort",
                                    "uniq", "cut", "tr", "file", "stat", "tree"}
    assert "jq" not in _ro.DEFAULT_PROGRAMS
    assert not _ro.DEFAULT_PROGRAMS & (_ro.SHELL_WORDS | _ro.NEVER_PROGRAMS)
    assert {"eval", "source", ".", "trap", "mapfile", "readarray", "fc", "r", "history", "print", "echo", "set",
            "export", "alias", "builtin", "command", "exec", "function", "if", "for", "while"} <= _ro.SHELL_WORDS
    assert {"xargs", "env", "nice", "timeout", "sudo", "sh", "bash", "zsh", "python", "uv", "pytest"} <= \
        _ro.NEVER_PROGRAMS


def test_an_added_program_is_askable_and_other_names_are_not():
    assert not _ro.listed_only("nl a", _ro.DEFAULT_PROGRAMS)
    assert _ro.listed_only("nl a | head", _ro.DEFAULT_PROGRAMS | {"nl"})
    assert not _ro.listed_only("/usr/bin/nl a", _ro.DEFAULT_PROGRAMS)


def test_a_role_rule_covers_one_simple_command_and_nothing_compound():
    rules = ["Read", "Bash(uv run*)", "Bash(git diff*)"]
    wd = _WD["path"]
    assert _ro.listed_only("uv run pytest -q", _ro.DEFAULT_PROGRAMS, rules, wd)
    assert _ro.listed_only("uv run pytest -q tests/a.py", _ro.DEFAULT_PROGRAMS, rules, wd)
    for cmd in ("uv run pytest -q 2>&1 | tail -5", "uv run pytest; mapfile -c 1 -C eval a < <(printf x)",
                "uv run pytest && eval x", "cat a && uv run pytest", "uv run pytest > out", "uv run pytest /etc/x",
                "uv run pytest ../x"):
        assert not _ro.listed_only(cmd, _ro.DEFAULT_PROGRAMS, rules, wd), cmd
    assert not _ro.listed_only("uv run pytest", _ro.DEFAULT_PROGRAMS, ["Read"], wd)
    assert not _ro.listed_only("uv run pytest", _ro.DEFAULT_PROGRAMS, rules)  # no workdir: no rule


def test_the_walk_fails_closed_on_any_exception(monkeypatch):
    monkeypatch.setattr(_ro, "_simple_commands", lambda c: 1 / 0)
    assert not _ro.listed_only("cat a", _ro.DEFAULT_PROGRAMS)


def test_build_classes_keep_quoted_text_plain_and_drop_the_name_rules():
    for cmd in ("find . -name '*.py'", "rg 'a[.]b' src", "rg -g '*.py' foo", "grep -E 'a{2}' f", "grep '(x)' f",
                "man trap", "grep eval f"):
        assert _ro.build_classes(cmd) == [], cmd
    for cmd, classes in (("ls *.py", ["glob"]), ("cat a{b,c}", ["brace"]), ("c(d|x) ..", ["glob"]),
                         ("echo `id`", ["backtick"]), ("cat $X", ["dollar"]), ("c\\d", ["backslash"]),
                         ("'c'd", ["quote-join"])):
        assert _ro.build_classes(cmd) == classes, cmd


def _write(tmp_path, text):
    (tmp_path / _ro.PROGRAMS_FILE).write_text(text)


def test_a_missing_programs_file_means_the_default_list(tmp_path):
    assert _ro.load_programs(tmp_path) == (_ro.DEFAULT_PROGRAMS, None)
    assert _ro.load_programs(None) == (_ro.DEFAULT_PROGRAMS, None)


def test_a_programs_file_adds_its_names(tmp_path):
    _write(tmp_path, '{"added": ["nl", "basename"]}')
    assert _ro.load_programs(tmp_path) == (_ro.DEFAULT_PROGRAMS | {"nl", "basename"}, None)


@pytest.mark.parametrize("text", ["{", "[]", '{"added": "nl"}', '{"added": [1]}', '{"added": ["nl", "bash"]}',
                                  '{"added": ["eval"]}', '{"added": ["a/b"]}', '{"added": ["c*"]}',
                                  '{"added": ["a b"]}', "\xff", '{"added": ["nl"], "x": 1}'])
def test_a_bad_programs_file_means_the_built_in_defaults_and_a_problem(tmp_path, text):
    (tmp_path / _ro.PROGRAMS_FILE).write_bytes(text.encode("latin-1"))
    programs, problem = _ro.load_programs(tmp_path)
    assert programs == _ro.DEFAULT_PROGRAMS and problem


def test_a_symlinked_programs_file_is_refused(tmp_path):
    (tmp_path / "real.json").write_text('{"added": ["nl"]}')
    (tmp_path / _ro.PROGRAMS_FILE).symlink_to(tmp_path / "real.json")
    programs, problem = _ro.load_programs(tmp_path)
    assert programs == _ro.DEFAULT_PROGRAMS and problem


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_an_unreadable_programs_file_is_refused(tmp_path):
    _write(tmp_path, '{"added": ["nl"]}')
    (tmp_path / _ro.PROGRAMS_FILE).chmod(0)
    try:
        programs, problem = _ro.load_programs(tmp_path)
    finally:
        (tmp_path / _ro.PROGRAMS_FILE).chmod(0o600)
    assert programs == _ro.DEFAULT_PROGRAMS and problem


def test_program_refusal_refuses_bad_names():
    assert not hasattr(_ro, "add_program")  # only a human edits the file, until the API can tell a human session
    for bad in ("", "a/b", "/usr/bin/nl", "a b", "c*", "c?", "[c]", "eval", "source", ".", "trap", "mapfile", "fc",
                "sh", "bash", "zsh", "python", "env", "xargs", "sudo", "timeout", "nice", "uv", "pytest", "-x",
                "x" * 65, "a\nb", "é"):
        assert _ro.program_refusal(bad), bad


# Options: an allow list per git subcommand, for rg and for find. Anything not listed is refused, so abbreviations,
# combined short options and glued values are checked as the option they are.
REVIEWER_RULES = ["Read", "Grep", "Glob", "Bash(git diff*)", "Bash(git log*)", "Bash(git show*)"]


def _ask(cmd, rules=None):
    return _ro.listed_only(cmd, _ro.DEFAULT_PROGRAMS, rules, _WD["path"])


@pytest.mark.parametrize("cmd", [
    "git log --cached", "git status --stat", "git diff --porcelain", "git blame --stat a", "git rev-parse --oneline",
    "git ls-files --stat", "git show --cached", "git grep --stat x", "git shortlog --stat", "git describe --stat"])
def test_each_git_subcommand_has_its_own_option_list(cmd):
    assert not _ask(cmd), cmd
    sub = cmd.split()[1]
    assert _ask(f"git {sub}"), sub  # the subcommand itself stays askable


@pytest.mark.parametrize("cmd", ["git log --onelin", "git log --oneli=x", "rg --ignore-cas foo", "rg --max-coun 1 foo",
                                 "git diff --sta", "git grep --line-n x", "git log --prett=x", "find . -nam x"])
def test_an_abbreviated_long_option_is_refused(cmd):
    assert not _ask(cmd), cmd


@pytest.mark.parametrize("cmd,ok", [
    ("git grep -iO./x c", False), ("git grep -in c", True), ("git grep -ni c", True), ("git grep -inO c", False),
    ("git grep -Oi c", False), ("git log -pw", True), ("git log -pQ", False), ("git log -pn5", True),
    ("rg -iz foo", False), ("rg -in foo", True), ("git diff -wb", True), ("git diff -wO./x", False)])
def test_combined_short_options_are_split_and_each_letter_is_checked(cmd, ok):
    assert _ask(cmd) is ok, cmd


@pytest.mark.parametrize("cmd,ok", [
    ("git log --pretty=oneline", True), ("git log --max-count=3", True), ("git log --bogus=1", False),
    ("git log --output=x", False), ("git diff --stat=40", True), ("git diff --output=x", False),
    ("rg --max-count=1 foo", True), ("rg --hostname-bin=x foo", False), ("rg --pre=x foo", False),
    ("git grep -e=x", True)])
def test_a_value_glued_with_an_equals_sign_is_checked_as_that_option(cmd, ok):
    assert _ask(cmd) is ok, cmd


def test_find_allows_tests_only_and_never_an_action():
    assert _ask("find . -name '*.py' -type f -mtime -3 -size +1k -print")
    assert _ask("find . '(' -name a -o -name b ')' -not -path x")
    for action in ("-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls", "-ls",
                   "-printf", "-quit", "-files0-from", "-L", "-H", "-D", "-newermt", "-follow", "-made-up"):
        assert not _ask(f"find . -name x {action} y"), action
        assert not _ask(f"find . {action} y"), action


# The word that follows an option is its value, not an option: `--glob -x` is not an option -x, and an operand is
# an operand. Tail may not follow a file.
def test_tail_may_not_follow():
    assert _ask("tail -n 5 a") and _ask("tail -5 a") and _ask("cat a | tail -c 10")
    for bad in ("tail -f a", "tail -F a", "tail --follow a", "tail --follow=descriptor a", "tail -fn1 a"):
        assert not _ask(bad), bad


# Rule patterns of a role. A pattern matches only up to a word boundary, and a part that a rule matches still has
# to pass the argument rules of its program.
def test_a_rule_pattern_matches_only_up_to_a_word_boundary():
    assert _ro.rule_pattern_match("git diff*", "git diff") and _ro.rule_pattern_match("git diff*", "git diff --stat")
    assert _ro.rule_pattern_match("git diff*", "git diff\t--stat")
    assert not _ro.rule_pattern_match("git diff*", "git difftool -y -x ./script HEAD~1")
    assert not _ro.rule_pattern_match("git diff*", "git diffstat")
    assert _ro.rule_pattern_match("git diff *", "git diff x") and not _ro.rule_pattern_match("git diff *", "git diff")
    assert _ro.rule_pattern_match("pytest", "pytest") and not _ro.rule_pattern_match("pytest", "pytest -q")


def test_a_rule_that_stops_at_a_word_boundary_decides_a_listed_only_verdict():
    assert _ask("foo x", ["Bash(foo*)"]) and _ask("foo", ["Bash(foo*)"])
    assert not _ask("foobar x", ["Bash(foo*)"])
    assert not _ask("foo x", ["Read"])


def test_the_argument_rules_apply_to_a_part_a_rule_matches_too():
    # `git diff*` matches these, but the guard's own list refuses the option, so no rule may let them through
    for cmd in ("git diff --output=../x", "git diff --ext-diff", "git log --output=x", "git show --textconv x"):
        assert not _ask(cmd, REVIEWER_RULES), cmd
        assert not _ask(cmd + " | head", REVIEWER_RULES), cmd
    assert not _ask("git -C sub diff", ["Bash(git*)"]) and not _ask("find . -delete", ["Bash(find*)"])
    assert not _ask("rg --pre=x foo", ["Bash(rg*)"]) and not _ask("tail -f a", ["Bash(tail*)"])
    assert _ask("git diff --stat | head", REVIEWER_RULES)
    assert _ask("git log -p", REVIEWER_RULES)


def test_the_reviewer_rules_deny_difftool_and_diff_output():
    for cmd in ("git difftool -y -x ./script HEAD~1", "git difftool -x ./script", "git diff --output=../x",
                "git diff --output ../x", "git log -p --output=../x"):
        assert not _ask(cmd, REVIEWER_RULES), cmd


# A linear parser with a hard input cap.
def test_a_command_over_the_cap_is_denied_before_any_walk():
    assert _ask("cat " + "a" * (_ro.MAX_COMMAND - 4))
    assert not _ask("cat " + "a" * (_ro.MAX_COMMAND - 3))  # 8193 characters
    assert len("cat " + "a" * (_ro.MAX_COMMAND - 3)) == 8193
    assert not _ask("cat a " * 2000, REVIEWER_RULES + ["Bash"])  # a bare Bash rule does not lift the cap


@pytest.mark.parametrize("cmd", ["cat " + "a" * 100_000, "cat '" + "a" * 100_000 + "'", "cat \"" + "a" * 100_000 + "\"",
                                 "cat $(" * 20_000, "cat " + "\\a" * 50_000, "cat " + "(" * 100_000,
                                 "cat " + "a " * 50_000, "cat " + "`a" * 50_000])
def test_a_100_kb_command_is_refused_before_any_work(cmd):
    _ro.WORK[0] = 0
    assert not _ask(cmd)
    assert not _ask(cmd, REVIEWER_RULES + ["Bash"])
    assert _ro.WORK[0] == 0


@pytest.mark.parametrize("make", [
    lambda n: "cat " + "a" * n,
    lambda n: "cat '" + "a" * n + "'",
    lambda n: "cat \"" + "a" * n + "\"",
    lambda n: "cat " + "\\a" * (n // 2),
    lambda n: "cat $(" * (n // 5) + "x",
], ids=["plain", "single-quoted", "double-quoted", "backslashes", "nested-substitution"])
def test_the_walk_itself_is_linear(make):
    """Every scan loop in this module must add to WORK, or the linear-work tests cannot see it."""
    # both sizes stay under MAX_COMMAND: a longer command is refused before any walk
    _, small = _work(_ro._simple_commands, make(3_000))  # the verdict may be either; the work may not
    _, double = _work(_ro._simple_commands, make(6_000))
    assert small > 1000  # the counter is really counting
    assert double <= 2 * small + 16  # a walk that rescans grows by 4x when the input doubles


# An unquoted `#`, `^` or `~` inside a word is a glob when the shell has EXTENDED_GLOB.
@pytest.mark.parametrize("cmd,classes", [
    ("find . -delete#", ["glob"]), ("cat a#", ["glob"]), ("ls ^a", ["glob"]), ("ls a~b", ["glob"]),
    ("git log HEAD~1", ["glob"]), ("ls a#b c", ["glob"]),
    ("git log 'HEAD~1'", []), ("grep '^a#b' f", []), ("ls ~/x", []), ("cat a # b", []), ("find . -name 'a~b'", [])])
def test_an_unquoted_extended_glob_character_inside_a_word_is_a_glob(cmd, classes):
    assert _ro.build_classes(cmd) == classes, cmd


@pytest.mark.parametrize("cmd", ["find . -delete#", "cat a#", "ls ^a", "ls a~b", "cat a ^b", "git log HEAD~1"])
def test_the_walk_places_no_word_with_an_extended_glob_character(cmd):
    assert _ro._simple_commands(cmd) is None, cmd


def test_a_quoted_extended_glob_character_is_plain_text_in_the_walk():
    assert _ro._simple_commands("grep '^a#b~c' f") == [["grep", "^a#b~c", "f"]]


# The programs file: its size and its kind.
def test_a_programs_file_over_64_kib_is_refused(tmp_path):
    (tmp_path / _ro.PROGRAMS_FILE).write_text('{"added": ["nl"]}' + " " * _ro.MAX_PROGRAMS_FILE)
    assert _ro.load_programs(tmp_path) == (_ro.DEFAULT_PROGRAMS, "file too big")
    (tmp_path / _ro.PROGRAMS_FILE).write_text('{"added": ["nl"]}' + " " * (_ro.MAX_PROGRAMS_FILE - 20))
    assert _ro.load_programs(tmp_path) == (_ro.DEFAULT_PROGRAMS | {"nl"}, None)


def test_a_programs_file_that_is_not_a_regular_file_is_refused(tmp_path):
    os.mkfifo(tmp_path / _ro.PROGRAMS_FILE)
    assert _ro.load_programs(tmp_path) == (_ro.DEFAULT_PROGRAMS, "not a regular file")


# The never-list: compared after lowercasing and stripping a trailing version, and it includes the shell escapes.
ESCAPES = ["less", "more", "most", "vim", "vi", "view", "vimdiff", "rview", "nano", "emacs", "ed", "ex", "awk", "gawk",
           "mawk", "nawk", "sed", "perl", "ruby", "node", "python", "tclsh", "wish", "expect", "ssh", "scp", "man", "tar",
           "zip", "unzip", "git-shell", "nsenter", "systemd-run", "bwrap", "osascript", "pwsh", "rbash", "Rscript"]
SPELLINGS = ["python3.12", "python3", "perl5.36", "PYTHON", "SH", "Bash", "Python3.12", "tclsh8.6", "wish8.6", "RUBY3.2",
             "Rscript", "VIM", "Node22", "Awk", "GAWK5", "Less"]


@pytest.mark.parametrize("name", ESCAPES + SPELLINGS)
def test_a_shell_escape_or_interpreter_is_never_listed_in_any_spelling(name, tmp_path):
    assert _ro.program_refusal(name), name
    (tmp_path / _ro.PROGRAMS_FILE).write_text(f'{{"added": ["{name}"]}}')
    programs, problem = _ro.load_programs(tmp_path)
    assert programs == _ro.DEFAULT_PROGRAMS and problem, name
    assert not _ro.listed_only(f"{name} x", _ro.DEFAULT_PROGRAMS | {name}), name


@pytest.mark.parametrize("name", ["nl", "basename", "jq2", "cut", "uniq", "column", "xxd", "realpath"])
def test_ordinary_names_are_still_listable(name):
    assert _ro.program_refusal(name) is None, name


def test_the_normal_form_strips_case_and_a_trailing_version():
    assert _ro.normal_program("Python3.12") == "python" and _ro.normal_program("SH") == "sh"
    assert _ro.normal_program("tclsh86") == "tclsh" and _ro.normal_program("a.b") == "a.b"


@pytest.mark.parametrize("cmd", [
    f"{start} -- --made-up" for start in (
        "cat", "ls -I", "head -n", "tail -c", "wc", "grep -e", "rg -e", "sort -k", "uniq -f", "diff -U", "stat -c",
        "file -m", "tree -I", "basename -s", "dirname", "nl -v", "cut -f", "tr", "git log -n", "git diff -S")
] + ["rg --regexp -- --made-up x", "cat a && grep -e -- -Y x"])
def test_every_option_is_checked_wherever_it_stands(cmd):
    assert not read_only_bash(cmd), cmd
    assert not _ro.rule_allows(["Bash"], cmd, _WD["path"]), cmd


@pytest.mark.parametrize("cmd", [
    "git diff main -- src/app.py", "git log -p -- src", "grep -rn -- foo src", "grep -e -- src", "rg -n -- foo",
    "cat -- a", "uniq -- a", "uniq -c -- a", "ls -- -l"])
def test_plain_words_after_a_double_dash_stay_a_read(cmd):
    assert read_only_bash(cmd), cmd


def test_the_operand_limit_holds_around_a_double_dash():
    for cmd in ("uniq -- -- out", "uniq a -- --", "uniq -c -- -- out", "uniq -- -c out"):
        assert not read_only_bash(cmd), cmd
        assert not _ro.listed_only(cmd, _ro.DEFAULT_PROGRAMS), cmd
        assert not _ro.rule_allows(["Bash"], cmd, _WD["path"]), cmd
