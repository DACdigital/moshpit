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


def strip_heredocs(text: str) -> str:
    """Drop heredoc bodies; keep the line that starts them."""
    out: list[str] = []
    lines = (text or "").split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        ends = [(m.group(1) == "-", m.group(3)) for m in _HEREDOC.finditer(line)]
        i += 1
        for dash, word in ends:
            while i < len(lines) and (lines[i].strip() if dash else lines[i]) != word:
                i += 1
            i += 1  # the closing word
    return "\n".join(out)


def _tokens(text: str) -> list[str]:
    lx = shlex.shlex(text, posix=True, punctuation_chars=";&|()<>\n")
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
