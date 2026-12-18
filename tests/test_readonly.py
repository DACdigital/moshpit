"""Plain read commands pass without a gate; anything that may write still goes to the gate."""

import os

import pytest

from moshpit.workers.readonly import html_to_text, read_only_bash

READS = [
    "cat specs/R-1.md",
    'cd .moshpit/specs && for f in R-1 R-2 R-3; do echo "=== $f"; cat $f.md; done; ls ../design/v2; cat ../design/v2/screens.yaml',
    "ls -la && head -50 roadmap.yaml | grep -n item",
    "find . -name '*.md' -type f",
    "grep -rn TODO src | sort | uniq -c",
    "git log --oneline -20",
    "git diff main -- src/app.py",
    "wc -l src/*.py",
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
    "echo a#b", "cat a # note", "sort -r a", "sort -n -k2 a", "sort -t o a", "sort -u a", "uniq a", "uniq -c a",
    "uniq", "tree -a", "tree -L 2", "file a", "file -b a", "rg x src", "rg -n -i x src", "git diff --stat",
    "git log -p", "git show HEAD", "find . -name x -print", "do cat a", "then ls",
    "done", "fi", "head -n5 a", "head -n 5 a", "head -20 a", "tail -c 100 a", "sort -k1,2 a", "sort -t, -k2 a",
    "cut -d, -f1 a", "cut -d: -f1,3 a", "grep -A3 x a", "grep -e x -e y a", "grep --include=*.py x .",
    "grep -rn --exclude-dir=.git x .", "egrep -i x a", "fgrep -w x a", "rg --glob '*.py' x", "rg -tpy x",
    "ls -lah --color=never", "echo --- ; echo -n x", "echo ---", "stat -c %s a", "diff -u a b", "tr -d x",
    "git log --oneline --graph --all", "git log -n 5 --author=x", "git diff --stat -w main", "git log -20",
    "git show HEAD --name-only", "git status --porcelain -b", "git ls-files -o --exclude-standard",
    "git blame -L 1,5 a", "git rev-parse --show-toplevel", "git diff -U5 a", "find . -maxdepth 2 -type d -print0",
    "find . ( -name a -o -name b ) -not -path x",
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
