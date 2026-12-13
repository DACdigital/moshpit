"""Plain read commands pass without a gate; anything that may write still goes to the gate."""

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
