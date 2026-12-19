"""Plain read commands pass without a gate; anything that may write still goes to the gate."""

import os

import pytest

import tempfile
import time

from moshpit.workers import readonly as _ro
from moshpit.workers.readonly import html_to_text

_WORKDIR = tempfile.mkdtemp(prefix="moshpit-ro-")


def read_only_bash(command, workdir=_WORKDIR):
    return _ro.read_only_bash(command, workdir)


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
def test_slow_inputs_return_quickly_and_are_gated(cmd):
    t = time.perf_counter()
    assert not read_only_bash(cmd)
    assert time.perf_counter() - t < 0.1


def test_a_long_option_value_is_split_once_and_returns_quickly():
    t = time.perf_counter()
    read_only_bash("grep -e" + "a:," * 2728)  # one word: its verdict does not matter, its time does
    assert time.perf_counter() - t < 0.1


def test_word_and_component_caps_still_allow_normal_commands():
    assert read_only_bash("cat " + " ".join("f%d" % i for i in range(200)))
    assert read_only_bash("cat " + "a/" * 40 + "b")


def test_unknown_workdir_goes_to_the_gate():
    assert not _ro.read_only_bash("cat a", None)
    assert not _ro.read_only_bash("cat a", "")


def test_a_one_megabyte_command_is_gated_quickly():
    cmd = "echo " + "a" * 1_000_000
    t = time.perf_counter()
    assert not _ro.read_only_bash(cmd, _WORKDIR)
    assert time.perf_counter() - t < 0.1
    assert _ro.read_only_bash("echo " + "a" * 1000, _WORKDIR)  # a normal command still passes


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
    return "cat " + " ".join("A/%d=A/%d" % (i, i + 1) for i in range(reps - 1))


def test_a_symlink_tree_is_resolved_in_bounded_time(tmp_path):
    cmd = _symlink_tree(str(tmp_path))
    assert len(cmd) < 8192 and len(cmd.split()) < 256
    t = time.perf_counter()
    _ro.read_only_bash(cmd, str(tmp_path))  # the verdict may be either; the time may not
    assert time.perf_counter() - t < 0.1
    assert not _ro.read_only_bash(cmd, str(tmp_path))  # fail closed above 40 link expansions


def test_the_bounded_walk_still_resolves_normal_links(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_text("x")
    os.symlink("d", tmp_path / "ok")
    os.symlink("/", tmp_path / "out")
    assert _ro.read_only_bash("cat ok/f", str(tmp_path))
    assert not _ro.read_only_bash("cat out/etc/passwd", str(tmp_path))
    assert not _ro.read_only_bash("cat " + " ".join("f%d" % i for i in range(600)), str(tmp_path))


@pytest.mark.parametrize("cmd,classes", [
    ("${X:-cd} a", ["dollar", "brace"]), ("c{d,} a", ["brace"]), ("c\\d a", ["backslash"]), ("'c'd a", ["quote-join"]),
    ('c""d a', ["quote-join"]), ('"c"d a', ["quote-join"]), ("echo `id`", ["backtick"]),
    ("grep 'a b' f", []), ('git log -S "x y"', []), ("echo 'it''s'", ["quote-join"]),
    ("echo \"it's\"", []), ("git -C dir log", []),
    ("c? ..", ["glob"]), ("[c]d ..", ["glob"]), ("ls *.py", ["glob"]), ("c(d|x) ..", ["glob"]),
    ("eval c? ..", ["glob", "source"]), ("builtin c?", ["glob"]), ("echo a | . x", ["source"]),
    (". <(printf 'c%s ..' d)", ["source"]), ("source <(echo rehto/.. dc | rev)", ["source"]),
    ("printf 'c%s ..' d | . /dev/stdin", ["source"]), ("git log && eval x", ["source"]),
    ("builtin source x", ["source"]), ("command . x", ["source"]), ("ls; source x", ["source"]),
    ("trap 'c? ..' DEBUG", ["glob", "trap"]), ("trap 'eval c?' EXIT", ["glob", "source", "trap"]),
    ("trap \"so'u'rce <(printf 'c%s ..' d)\" DEBUG", ["source", "trap"]), ("bash -c \"e'v'al x\"", ["source"]),
    ("trap : DEBUG", ["trap"]), ("t'r'ap 'x' EXIT", ["quote-join", "trap"]), ("\"trap\" x EXIT", ["trap"]),
    ("ev\\al x", ["backslash", "source"]), ("bash -c 'ev'\"al\" x", ["quote-join", "source"]), ("echo trapdoor", []),
    ("bash -c 'c? ..'", ["glob"]),
    ("sh -c '. /dev/stdin'", ["source"]), ("env bash -c 'c? ..'", ["glob"]), ("command bash -c '[c]d ..'", ["glob"]),
    ("find . -exec sh -c '[c]d ..' ';'", ["glob"]), ("sh -c \"source x\"", ["source"]),
    ("find . -name '*.py'", ["glob"]), ('grep "a?" f', ["glob"]), ("grep -rn source src", []), ("grep . f", []),
    ("echo eval", []), ("cat x.sh | head", []), ("echo \"(a)\"", [])])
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
    ok = "cat " + " ".join("a%d=b%d=c%d" % (i, i, i) for i in range(127))  # 508 candidates
    assert len(ok.split()) <= _ro.MAX_WORDS and _ro.read_only_bash(ok, str(tmp_path))
    bad = "cat " + " ".join("a%d=b%d=c%d" % (i, i, i) for i in range(129))  # 516 candidates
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
