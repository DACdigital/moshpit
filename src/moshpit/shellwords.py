"""Split a Bash command into its simple commands, the way gate rules and guards should see it.

Gate patterns and the remote-git guard look at command words only: a heredoc body or a quoted commit message is
data, not a command (L-30, L-72). This is a first check; the sandbox is what really limits Bash.
"""

import re
import shlex

_HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_SEPARATORS = {";", "&", "&&", "|", "||", "|&", ";;", "\n", "(", ")"}
_WRAPPERS = {"env", "command", "exec", "nohup", "time", "sudo", "nice"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELLS = {"sh", "bash", "zsh", "dash"}


INTERPRETERS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "python", "python3", "node", "perl", "ruby", "php",
                "eval", "exec", "xargs", "env", "sudo", "su", "npx", "uvx", "pipx", "deno", "bun", "source", "."}


def _heredoc_starts(line: str) -> list[tuple[bool, str, bool]]:
    """(dash, word, fed_to_shell) for each heredoc started on this line, outside quotes and comments."""
    try:
        lx = shlex.shlex(strip_comments(line), posix=False, punctuation_chars=";&|()<>")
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
                out.append((dash or t == "<<-", word, first in INTERPRETERS))
    return out


def strip_heredocs(text: str) -> str:
    """Drop heredoc bodies; keep the line that starts them. A body fed to a shell or an interpreter
    (`bash <<EOF`) is a script, so it stays as commands."""
    out: list[str] = []
    lines = (text or "").split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for dash, word, script in _heredoc_starts(line):
            while i < len(lines) and (lines[i].strip() if dash else lines[i]) != word:
                if script:
                    out.append(lines[i])
                i += 1
            i += 1  # the closing word
    return "\n".join(out)


def strip_comments(text: str) -> str:
    """Drop `# ...` comments outside quotes, keeping the newline that ends them (shlex would eat it and join
    two commands into one)."""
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


def _tokens(text: str) -> list[str]:
    lx = shlex.shlex(strip_comments(text), posix=True, punctuation_chars=";&|()<>\n")
    lx.commenters = ""
    lx.whitespace = " \t\r"
    lx.whitespace_split = True
    try:
        return list(lx)
    except ValueError:  # unbalanced quotes: fall back to plain words per line
        out: list[str] = []
        for line in text.split("\n"):
            out.extend(line.split())
            out.append("\n")
        return out


def _unwrap(words: list[str]) -> list[str]:
    """`X=1 env sudo git push` -> `git push`. timeout N is unwrapped too."""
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


def simple_commands(command: str, _depth: int = 0) -> list[list[str]]:
    """The simple commands of `command` as word lists, in order. `sh -c '...'` adds its inner commands."""
    out: list[list[str]] = []
    cur: list[str] = []
    for t in _tokens(strip_heredocs(command or "")) + [";"]:
        if t in _SEPARATORS:
            if cur:
                out.append(cur)
                inner = _unwrap(cur)
                if (_depth < 3 and len(inner) >= 3 and inner[0].rsplit("/", 1)[-1] in _SHELLS
                        and inner[1] == "-c"):
                    out.extend(simple_commands(inner[2], _depth + 1))
            cur = []
        else:
            cur.append(t)
    return out


def command_strings(command: str) -> list[str]:
    """Each simple command as text, as written and without leading wrappers, for pattern matching."""
    out: list[str] = []
    for words in simple_commands(command):
        for form in (words, _unwrap(words)):
            s = " ".join(form)
            if s and s not in out:
                out.append(s)
    return out
