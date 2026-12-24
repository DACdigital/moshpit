"""Split a Bash command into its simple commands, the way gate rules and guards should see it.

Gate patterns and the remote-git guard look at command words only: a heredoc body or a quoted commit message is
data, not a command. This is a first check; the sandbox is what really limits Bash.
"""

import re
import shlex
from collections.abc import Callable

_HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_SEPARATORS = {";", "&", "&&", "|", "||", "|&", ";;", "\n", "(", ")"}
_WRAPPERS = {"env", "command", "exec", "nohup", "time", "sudo", "nice"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELLS = {"sh", "bash", "zsh", "dash"}
_PUNCTUATION = ";&|()<>\n"
# The operators inside one run of punctuation: redirections first, so `>&` and `>|` do not split a command.
_OPERATORS = re.compile(r"<<<|<<-?|&>>|&>|>>|>&|<&|>\||<>|[<>]|&&|\|\||\|&|;;|[;&|()\n]")
# A redirection that writes no file: to /dev/null, or one descriptor onto another. The target must end there.
_QUIET = re.compile(r"(?:(?:&>>?|>>?)[ \t]*/dev/null|>&(?:[0-9]+|-))(?=[ \t\n;&|()<>]|$)")
# Text that starts a command inside another one, or quoting that the splitter reads differently from the shell.
_NESTED = ("`", "$(", "<(", ">(", "$'", '$"')
MAX_COMMAND = 8192  # characters; the read-only guard's limit too


INTERPRETERS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "python", "python3", "node", "perl", "ruby", "php",
                "eval", "exec", "xargs", "env", "sudo", "su", "npx", "uvx", "pipx", "deno", "bun", "source", "."}


def _heredoc_starts(line: str) -> list[tuple[bool, str, bool]]:
    """(dash, word, fed_to_shell) for each heredoc started on this line, outside quotes and comments."""
    try:
        lx = _LinearShlex(strip_comments(line), posix=False, punctuation_chars=";&|()<>")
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


class _Buf:
    """The token being read: appends go to a list, so a word of n characters costs n, not n squared."""

    __slots__ = ("parts",)

    def __init__(self, text: str = "") -> None:
        self.parts = [text] if text else []

    def __iadd__(self, text: str) -> "_Buf":
        self.parts.append(text)
        return self

    def __bool__(self) -> bool:
        return bool(self.parts)

    def __eq__(self, other: object) -> bool:
        return str(self) == other

    __hash__ = None  # type: ignore[assignment]

    def __str__(self) -> str:
        return "".join(self.parts)


class _LinearShlex(shlex.shlex):
    """shlex builds a token with `self.token += ch`: a string copy per character, quadratic on a long word (the
    standard library cannot grow an attribute in place). The token is a _Buf here; the result is the same."""

    @property  # type: ignore[override]
    def token(self) -> _Buf:
        return self._buf

    @token.setter
    def token(self, value: "str | _Buf") -> None:
        self._buf = value if isinstance(value, _Buf) else _Buf(value)

    def read_token(self) -> str | None:
        result = super().read_token()
        return None if result is None else str(result)


def _lex(text: str) -> list[str]:
    """The words and operators of `text`. shlex gives adjacent operators as one token (`;\\n`), so those are cut
    apart here. Raises ValueError on an open quote."""
    lx = _LinearShlex(strip_comments(text), posix=True, punctuation_chars=_PUNCTUATION)
    lx.commenters = ""
    lx.whitespace = " \t\r"
    lx.whitespace_split = True
    out: list[str] = []
    for t in lx:
        if t and all(c in _PUNCTUATION for c in t):
            out.extend(_OPERATORS.findall(t))
        else:
            out.append(t)
    return out


def _tokens(text: str) -> list[str]:
    try:
        return _lex(text)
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


class CommandTooLong(ValueError):
    """A command is past MAX_COMMAND: it is not parsed, and every caller must refuse it."""


def simple_commands(command: str, _depth: int = 0) -> list[list[str]]:
    """The simple commands of `command` as word lists, in order. `sh -c '...'` adds its inner commands.
    Raises CommandTooLong past MAX_COMMAND characters: no parse of an agent's text may run long on the event loop."""
    if len(command or "") > MAX_COMMAND:
        raise CommandTooLong(f"a command of {len(command)} characters is past the limit of {MAX_COMMAND}")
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
    try:
        parsed = simple_commands(command)
    except CommandTooLong:
        return []  # nothing to match: no rule covers a command that is not parsed
    for words in parsed:
        for form in (words, _unwrap(words)):
            s = " ".join(form)
            if s and s not in out:
                out.append(s)
    return out


def _parts(command: str) -> list[list[str]] | None:
    """`simple_commands`, or None when the split cannot be trusted: a command inside another one, an open quote, or
    a command past the limit."""
    if len(command) > MAX_COMMAND or any(x in command for x in _NESTED):
        return None
    try:
        _lex(strip_heredocs(command))
    except ValueError:
        return None
    return simple_commands(command)


def is_compound(command: str) -> bool:
    """True unless `command` is certainly one simple command."""
    parts = _parts(command)
    return parts is None or len(parts) > 1


def drop_quiet_redirects(command: str) -> str:
    """`command` without its comments and without the redirections outside quotes that write no file."""
    text = strip_comments(command)
    out: list[str] = []
    quote, i = "", 0
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'":
            out.append(text[i:i + 2])
            i += 2
            continue
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c in "&>" and (i == 0 or text[i - 1] not in "<>&|") and (m := _QUIET.match(text, i)):
            fd = len(out)
            while fd and out[fd - 1].isdigit():
                fd -= 1
            if fd == 0 or out[fd - 1] in (" ", "\t", "\n", ";", "&", "|", "(", ")"):
                del out[fd:]  # the number of the redirected descriptor, a word of its own
            out.append(" ")
            i = m.end()
            continue
        out.append(c)
        i += 1
    return "".join(out)


def every_part_matches(command: str, matches: Callable[[list[str]], bool]) -> bool:
    """True when `matches` holds for every simple command, except a bare `cd`. False when that cannot be said for
    certain: see `_parts`, and a redirection or a heredoc."""
    parts = None if ">" in command or "<<" in command else _parts(command)
    cmds = [w for w in parts or [] if not (w[0] == "cd" and len(w) <= 2)]
    return bool(cmds) and all(matches(w) for w in cmds)
