"""The shell parser has a size cap and a linear scan; its result is the one the old parser gave."""

import random
import re
import shlex
import time

import pytest

from moshpit import shellwords as sw
from moshpit.gates import engine
from moshpit.workers import claude, readonly

# --- the old parser, copied as it was: the reference for the parity test --------------------------------------------

_HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_SEPARATORS = {";", "&", "&&", "|", "||", "|&", ";;", "\n", "(", ")"}
_WRAPPERS = {"env", "command", "exec", "nohup", "time", "sudo", "nice"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELLS = {"sh", "bash", "zsh", "dash"}


def _old_heredoc_starts(line):
    try:
        lx = shlex.shlex(_old_strip_comments(line), posix=False, punctuation_chars=";&|()<>")
        lx.commenters = ""
        lx.whitespace_split = True
        toks = list(lx)
    except ValueError:
        return []
    out = []
    first = None
    for i, t in enumerate(toks):
        if t in (";", "&&", "||", "|", "&"):
            first = None
            continue
        if first is None and not _ASSIGN.match(t):
            first = t.rsplit("/", 1)[-1]
        if t.startswith("<<") and t != "<<<" and i + 1 < len(toks):
            word = toks[i + 1]
            dash = word.startswith("-")
            word = word.lstrip("-").strip("'\"")
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", word):
                out.append((dash or t == "<<-", word, first in sw.INTERPRETERS))
    return out


def _old_strip_heredocs(text):
    out = []
    lines = (text or "").split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for dash, word, script in _old_heredoc_starts(line):
            while i < len(lines) and (lines[i].strip() if dash else lines[i]) != word:
                if script:
                    out.append(lines[i])
                i += 1
            i += 1
    return "\n".join(out)


def _old_strip_comments(text):
    out, quote, i, n = [], None, 0, len(text or "")
    while i < n:
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif ch == quote:
                quote = None
        elif ch == "\\" and i + 1 < n:
            out.append(ch + text[i + 1])
            i += 1
        elif ch in "'\"":
            quote = ch
            out.append(ch)
        elif ch == "#" and (i == 0 or text[i - 1] in " \t\n;&|()"):
            while i < n and text[i] != "\n":
                i += 1
            continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _old_tokens(text):
    lx = shlex.shlex(_old_strip_comments(text), posix=True, punctuation_chars=";&|()<>\n")
    lx.commenters = ""
    lx.whitespace = " \t\r"
    lx.whitespace_split = True
    try:
        return list(lx)
    except ValueError:
        out = []
        for line in text.split("\n"):
            out.extend(line.split())
            out.append("\n")
        return out


def _old_unwrap(words):
    i = 0
    while i < len(words):
        w = words[i]
        if _ASSIGN.match(w) or w in _WRAPPERS or w.startswith("-") and i > 0 and words[i - 1] in _WRAPPERS:
            i += 1
        elif w == "timeout" and i + 1 < len(words):
            i += 2
        else:
            break
    return words[i:]


def old_simple_commands(command, _depth=0):
    out = []
    cur = []
    for t in _old_tokens(_old_strip_heredocs(command or "")) + [";"]:
        if t in _SEPARATORS:
            if cur:
                out.append(cur)
                inner = _old_unwrap(cur)
                if (_depth < 3 and len(inner) >= 3 and inner[0].rsplit("/", 1)[-1] in _SHELLS
                        and inner[1] == "-c"):
                    out.extend(old_simple_commands(inner[2], _depth + 1))
            cur = []
        else:
            cur.append(t)
    return out


# --- parity ---------------------------------------------------------------------------------------------------------

CORPUS = [
    "", " ", "ls", "ls -la /tmp", "cd a && git push origin; ls | wc -l", 'git commit -m "a && b"',
    "sh -c 'git pull'", "bash -c \"sh -c 'git fetch'\"", "cat > note.md <<EOF\nhello\nEOF\necho done",
    "bash <<EOF\nrm -rf /\nEOF", 'echo "<<EOF"\nrm -rf /tmp/x', "ls # <<EOF\nrm -rf /tmp/x", "cat <<-EOF\n\tx\n\tEOF\nls",
    "echo 'unbalanced", 'echo "unbalanced', "echo a\\ b", "echo a\\", "X=1 env sudo git push", "timeout 5 git fetch",
    "git log --oneline | head -5 &", "a;b&&c||d|&e", "(cd x; ls)", "echo $(date) `date`", "grep -rn 'a#b' src # note",
    "echo \"a \\\" b\" 'c d'", "find . -name '*.py' -exec rm {} \\;", "git -C 'a b' fetch\npytest -q\ngit pull",
    "cat a <<< b", "python3 -c 'import os; os.system(\"ls\")'", "echo a#b c", "x=1", "if true; then ls; fi",
    "echo ''", 'echo ""', "echo a''b", "echo \\\\", "echo \\'", "ls\n\n\nls", "ls \t\r a", "echo é ü 日本",
]


@pytest.mark.parametrize("cmd", CORPUS)
def test_the_parse_is_the_one_the_old_parser_gave(cmd):
    assert sw.simple_commands(cmd) == old_simple_commands(cmd)
    assert sw._tokens(cmd) == _old_tokens(cmd)


def test_the_parse_is_the_old_one_on_random_shell_text():
    rnd = random.Random(7)
    alphabet = ["a", "b", " ", "\\", "'", '"', "$", "(", ")", ";", "&", "|", "<", ">", "\n", "#", "-", "c", "d",
                "sh -c ", "<<EOF\n", "EOF\n", "git ", "env ", "\t", "`"]
    for _ in range(1500):
        cmd = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 40)))
        assert sw.simple_commands(cmd) == old_simple_commands(cmd), repr(cmd)
        assert sw.strip_heredocs(cmd) == _old_strip_heredocs(cmd), repr(cmd)


# --- the cap and the time -------------------------------------------------------------------------------------------

CAP = 8192  # a literal, so a test run against a build without the cap builds no huge input


AT_CAP = {
    "backslashes": "\\" * CAP,
    "escaped-space": "a\\ " * (CAP // 3),
    "nested-quotes": "'\"" * (CAP // 2),
    "dollar-paren": "$(" * (CAP // 2),
    "one-word": "a" * CAP,
}


def test_the_cap_is_the_one_the_read_only_guard_has():
    assert sw.MAX_COMMAND == readonly.MAX_COMMAND == CAP


@pytest.mark.parametrize("kind", AT_CAP)
def test_a_command_at_the_cap_parses_in_well_under_the_time_of_a_request(kind):
    cmd = AT_CAP[kind][:CAP]
    t = time.perf_counter()
    sw.simple_commands(cmd)
    assert time.perf_counter() - t < 0.2  # about 50 ms measured; kept generous for a slow CI machine


@pytest.mark.parametrize("text", ["a" * 1_000_000, "\\" * 1_000_000])
def test_the_scan_of_one_megabyte_is_not_quadratic(text):
    # below the cap the cost is small either way, so this checks the scan itself: the old one took 3 s to 15 s
    t = time.perf_counter()
    sw._tokens(text)
    sw.strip_heredocs(text)
    assert time.perf_counter() - t < 3.0


def test_a_command_over_the_cap_is_refused_by_the_parser():
    with pytest.raises(sw.CommandTooLong):
        sw.simple_commands("a" * (CAP + 1))
    sw.simple_commands("a" * CAP)


# Each caller of the parser, past the cap: it refuses, it never allows.

BIG = "git status " + "a" * CAP


def test_the_remote_git_guard_treats_a_command_past_the_cap_as_a_hit():
    assert claude.bash_uses_remote(BIG) is True
    assert claude.bash_uses_remote("echo " + "\\" * 1_000_000) is True


def test_command_strings_past_the_cap_is_empty_so_no_rule_covers_it():
    assert sw.command_strings(BIG) == []


def test_a_cover_never_covers_a_command_past_the_cap():
    assert engine.match_every_command("Bash(git status*)", f"Bash({BIG})") is False
    assert engine.match_every_command("Bash(git status*)", "Bash(git status)") is True


def test_an_allow_rule_does_not_match_a_command_past_the_cap_by_its_parts():
    assert engine.match_action("Bash(git status*)", f"Bash({BIG[:20]}; {BIG})") is False
    assert engine.match_action("Bash(git status*)", "Bash(cd x && git status)") is True


def test_a_deny_rule_still_matches_a_command_past_the_cap_by_its_whole_text():
    assert engine.match_action("Bash(git push*)", f"Bash(git push {'a' * CAP})", whole_text=True)


def test_the_cap_counts_what_the_agent_sent_not_the_text_after_home_expansion(tmp_path):
    cmd = "ls " + "~/x " * 700  # 2803 characters sent; each ~/ grows to the home path
    assert len(cmd) < CAP
    assert claude.bash_reads_denied(cmd, ("/etc/shadow",), str(tmp_path)) is None


@pytest.mark.parametrize("tail", ["/etc/sh''adow", "/etc/sha\\dow", '/etc/"shadow"'])
def test_a_quoted_denied_path_is_still_denied_after_many_home_words_grow_the_text_past_the_cap(
        tmp_path, monkeypatch, tail):
    monkeypatch.setenv("HOME", "/home/marek")
    cmd = "cat " + "~/x " * 2000 + tail
    assert len(cmd) < CAP < len(cmd.replace("~/", "/home/marek/"))
    assert claude.bash_reads_denied(cmd, ("/etc/shadow",), str(tmp_path)) == "/etc/shadow"


def test_a_quoted_home_path_is_still_denied_after_many_home_words_grow_the_text_past_the_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/marek")
    cmd = "ls " + "~/x " * 1900 + 'cat "$HOME/../../etc/shadow"'
    assert len(cmd) < CAP < len(cmd.replace("~/", "/home/marek/"))
    assert claude.bash_reads_denied(cmd, ("/etc/shadow",), str(tmp_path)) == "/etc/shadow"


def test_a_shell_view_past_the_cap_is_a_refusal_never_an_empty_view(tmp_path):
    big = "cat " + "a" * CAP
    assert readonly.resolved_denied("cat x", ("/etc/shadow",), str(tmp_path), shell_text=big) == readonly.TOO_MANY_PATHS


def test_a_raw_command_over_the_cap_is_refused_with_the_cap_message(tmp_path):
    cmd = "echo " + "a" * CAP
    assert len(cmd) > CAP
    assert claude.bash_reads_denied(cmd, ("/etc/shadow",), str(tmp_path)) == (
        "Command is longer than 8192 characters (the limit). Write the script to a file and run the file.")


def test_the_read_only_guards_refuse_a_command_past_the_cap(tmp_path):
    big = "cat " + "a" * CAP
    assert readonly.read_only_bash(big, str(tmp_path)) is False
    assert readonly.listed_only(big, readonly.READ_COMMANDS, ["Bash"], str(tmp_path)) is False
    assert readonly.rule_allows(["Bash"], big, str(tmp_path)) is False
    assert readonly._simple_commands(big) is None
    assert readonly.resolved_denied(big, ("/etc",), str(tmp_path))
