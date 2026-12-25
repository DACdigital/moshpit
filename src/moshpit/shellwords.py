"""Split a Bash command into its simple commands, the way gate rules and guards should see it.

Gate patterns and the remote-git guard look at command words only: a heredoc body or a quoted commit message is
data, not a command. This is a first check; the sandbox is what really limits Bash.
"""

import re
import shlex
from dataclasses import dataclass, field

_HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_SEPARATORS = {";", "&", "&&", "|", "||", "|&", ";;", "\n", "(", ")"}
_WRAPPERS = {"env", "command", "exec", "nohup", "time", "sudo", "nice"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=")  # also `X+=` and `a[1]=`
# Words of the shell that may stand before a command word.
_KEYWORDS = {"!", "{", "if", "then", "elif", "else", "while", "until", "do", "coproc", "noglob", "nocorrect", "-"}
_REDIRECT_OPERATOR = re.compile(r"[<>&|]*[<>][<>&|]*")
_SHELLS = {"sh", "bash", "zsh", "dash"}
_NAME = re.compile(r"[A-Za-z0-9_./][A-Za-z0-9_./+-]*")  # a command word that is what it says
_DURATION = re.compile(r"[0-9]+(?:\.[0-9]+)?[smhd]?")
_RUNS_ITS_ARGUMENTS = {"eval", "builtin", "trap", "function", "alias", "source", ".", "coproc"}  # or defines a command
_PUNCTUATION = ";&|()<>\n"
# The operators inside one run of punctuation: redirections first, so `>&` and `>|` do not split a command.
_OPERATORS = re.compile(r"<<<|<<-?|&>>|&>|>>|>&|<&|>\||<>|[<>]|&&|\|\||\|&|;;|[;&|()\n]")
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


def _lex(text: str, *, comments: bool = True) -> list[str]:
    """The words and operators of `text`. shlex gives adjacent operators as one token (`;\\n`), so those are cut
    apart here. comments=False: `text` is known to hold none. Raises ValueError on an open quote."""
    lx = _LinearShlex(strip_comments(text) if comments else text, posix=True, punctuation_chars=_PUNCTUATION)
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
    """`X=1 env sudo git push` -> `git push`. timeout N is unwrapped too, and so are shell keywords and redirections
    in front of the command word."""
    i = 0
    while i < len(words):
        w = words[i]
        if _ASSIGN.match(w) or w in _WRAPPERS or w in _KEYWORDS or w.startswith("-") and i > 0 and words[i - 1] in _WRAPPERS:
            i += 1
        elif _REDIRECT_OPERATOR.fullmatch(w):
            i += 2  # with its file
        elif w.isdigit() and i + 1 < len(words) and _REDIRECT_OPERATOR.fullmatch(words[i + 1]):
            i += 1  # the number of the redirected descriptor
        elif w in ("timeout", "repeat") and i + 1 < len(words):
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


def _part_words(part: str) -> list[str]:
    """The words of a part that `read_strictly` cut: it holds no comment, separator or heredoc."""
    if (len(part) - len(part.rstrip("\\"))) % 2:
        part += " "  # the reader trims blanks, also one that was escaped
    return _lex(part, comments=False)


def command_strings(command: str, _depth: int = 0) -> list[str]:
    """Each simple command as text, as written and without leading wrappers, for pattern matching. The parts are those
    of `read_strictly`; for text it cannot read, those a loose split finds."""
    read = read_strictly(command)
    try:
        parsed = simple_commands(command) if read is None else [_part_words(p) for p in read.parts]
    except CommandTooLong:
        return []  # nothing to match: no rule covers a command that is not parsed
    out: list[str] = []
    for words in parsed:
        inner = _unwrap(words)
        for form in (words, inner):
            s = " ".join(form)
            if s and s not in out:
                out.append(s)
        if read is not None and _depth < 3 and len(inner) >= 3 and inner[0].rsplit("/", 1)[-1] in _SHELLS \
                and inner[1] == "-c":
            out.extend(s for s in command_strings(inner[2], _depth + 1) if s not in out)
    return out


# The reading below decides what an allow rule covers. It is an allow list of syntax, not a model of the shell: what it
# cannot place in the same way as bash and zsh for certain is not read at all, so no allow rule covers it. Deny and
# gate rules use `simple_commands` above, which reads anything.

# A redirection that writes no file: to /dev/null, or one descriptor onto another. The target must end there.
_QUIET = re.compile(r"(?:(?:&>>?|>>?)[ \t]*/dev/null|>&(?:[0-9]+|-))(?=[ \t\n;&|()<>]|$)")
_WRITE = re.compile(r"&>>?|>>|>\||>&|>")
_EXPANSION = re.compile(r"\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*(?![\[A-Za-z0-9_])|[0-9?$!#*@-])")
# The only input redirection read: `<` and a plain file word. zsh reads `<->` and `<1-9>` as a number pattern.
_INPUT = re.compile(r"<[ \t]*[A-Za-z0-9_./][A-Za-z0-9_./-]*(?=[ \t\n;&|)]|$)")
_SINGLE = re.compile(r"'[^']*'")  # a single-quoted string that ends
_PLAIN_DOLLAR = re.compile(r"\$(?=[ \t\n\"/]|$)")  # a `$` that starts nothing
_UNREADABLE = re.compile(r"\\\n|[\x00-\x08\x0b-\x1f\x7f]")  # a joined line, a control character


@dataclass
class _Reading:
    parts: list[str] = field(default_factory=list)  # each simple command as written, without quiet redirections
    writes: bool = False  # some redirection names a file to write


def read_strictly(command: str) -> _Reading | None:
    """The simple commands of `command`, or None when they cannot be told for certain. Known: words with quotes,
    escapes and plain `$NAME`, comments, `; && || | |& &`, newlines, subshells and redirections. Not read: a command
    or process substitution, a heredoc, `$'..'`, arithmetic, a `(` that does not start a command, a joined line."""
    n = len(command)
    if n > MAX_COMMAND or _UNREADABLE.search(command):
        return None
    out = _Reading()
    raw: list[str] = []  # the text of the current command
    word: int | None = None  # where the current word starts in `raw`
    target = closed = False  # a redirection waits for its file; a subshell has just closed
    depth, i = 0, 0

    def end() -> None:
        nonlocal word, closed
        if text := "".join(raw).strip(" \t"):
            out.parts.append(text)
        raw.clear()
        word, closed = None, False

    def put(text: str) -> bool:
        """`text` belongs to a word. False where no word may stand."""
        nonlocal word, target
        if closed and not target:
            return False
        if word is None:
            word = len(raw)
        target = False
        raw.append(text)
        return True

    while i < n:
        c, nxt = command[i], command[i + 1:i + 2]
        if c in " \t":
            word = None
            raw.append(c)
        elif c == "#" and word is None:
            i = n if (at := command.find("\n", i)) < 0 else at
            continue
        elif c in "<>" or c == "&" and nxt == ">":
            if target:
                return None
            if word is not None and "".join(raw[word:]).isdigit():
                del raw[word:]  # the number of the redirected descriptor, a word of its own
            word = None
            if m := _QUIET.match(command, i):
                raw.append(" ")
                i = m.end()
                continue
            if c == "<":
                if not (m := _INPUT.match(command, i)):
                    return None  # a heredoc, `<>`, `<&`, `<(`, a number pattern or a file name that is not plain
                raw.append(m.group(0))
                i = m.end()
                continue
            operator = _WRITE.match(command, i).group(0)  # type: ignore[union-attr]
            out.writes = True
            raw.append(operator)
            target = True
            i += len(operator)
            continue
        elif c in "\n;&|":
            if target:
                return None
            end()
            i += 2 if command[i:i + 2] in ("&&", "||", "|&") else 1
            continue
        elif c == "(":
            if target or closed or "".join(raw).strip(" \t") or nxt == "(":
                return None
            raw.clear()
            word, depth = None, depth + 1
        elif c == ")":
            if target or not depth:
                return None
            end()
            closed, depth = True, depth - 1
        elif c == "\\":
            if not nxt or not put(command[i:i + 2]):
                return None
            i += 2
            continue
        elif c == "'":
            if not (m := _SINGLE.match(command, i)) or not put(m.group(0)):
                return None
            i = m.end()
            continue
        elif c == '"':
            j = i + 1
            while j < n and command[j] != '"':
                if command[j] == "`":
                    return None
                if command[j] == "$":
                    m = _EXPANSION.match(command, j) or _PLAIN_DOLLAR.match(command, j)
                    if not m:
                        return None
                    j = m.end()
                else:
                    j += 2 if command[j] == "\\" else 1
            if j >= n or not put(command[i:j + 1]):
                return None
            i = j + 1
            continue
        elif c == "$":
            m = _EXPANSION.match(command, i)
            if not m and command[i + 1:i + 2] not in ('"', "'"):
                m = _PLAIN_DOLLAR.match(command, i)
            if not m or not put(m.group(0)):
                return None
            i = m.end()
            continue
        elif c == "`" or c.isspace() or not put(c):  # to the shell, only space, tab and newline part words
            return None
        i += 1
    if target or depth:
        return None
    end()
    return out


def is_compound(command: str) -> bool:
    """True unless `command` is certainly one simple command."""
    read = read_strictly(command)
    return read is None or len(read.parts) > 1


def is_cd(part: str) -> bool:
    words = re.split(r"[ \t\n]+", part.strip(" \t\n"))
    return words[0] == "cd" and len(words) <= 2


def covered_parts(command: str) -> list[str] | None:
    """The commands an allow rule must each match to cover `command`; a bare `cd` among others needs none. None when
    no rule may: the text cannot be read for certain, it holds nothing, or a compound command writes a file."""
    read = read_strictly(command)
    if read is None or len(read.parts) > 1 and read.writes:
        return None
    return [p for p in read.parts if not is_cd(p)] or read.parts or None


_LOOSE_CUT = re.compile(r"\$[({]|[`(){};&|\n]")


def loose_pieces(command: str) -> list[str]:
    """Every place a command could start in text that cannot be read: joined lines are put together, and the text is
    cut at each separator and opening of a substitution, also inside quotes, comments and heredoc bodies. It finds
    too much (a quoted word can look like a command), so only a deny rule reads it. It does not find a command in the
    string of a zsh glob qualifier, `*(e:cmd:)`: such text is at least `human` and never `auto` by a pattern."""
    if len(command) > MAX_COMMAND:
        return []
    return [p for piece in _LOOSE_CUT.split(command.replace("\\\n", "")) if (p := piece.strip())]


def certain_commands(command: str, _depth: int = 0) -> bool:
    """True when the command word of every part is known to name what runs, so that a rule can be matched against it.
    A positive list: whatever is not plainly a name is not certain."""
    read = read_strictly(command)
    return read is not None and all(_certain(_part_words(p), _depth) for p in read.parts)


def _certain(words: list[str], depth: int) -> bool:
    rest = _unwrap(words)
    dropped = words[:len(words) - len(rest)]
    if "coproc" in dropped or any(w in _WRAPPERS | {"timeout"} and after.startswith("-")
                                  for w, after in zip(dropped, dropped[1:] + rest[:1], strict=False)):
        return False  # it may name the job, or take the next word as the value of an option
    if any(w in ("timeout", "repeat") and not _DURATION.fullmatch(after) for w, after in zip(dropped, words[1:], strict=False)):
        return False  # the word taken as its number may be something else
    if any(_ASSIGN.match(w) and "[" in w.split("=", 1)[0] for w in dropped):
        return False  # zsh `functions[x]=...` defines a command
    if not rest:
        return True  # assignments and redirections only
    word = rest[0]
    if word in ("[", "[["):
        close = {"[": "]", "[[": "]]"}[word]
        return rest[-1] == close and rest.count(close) == 1  # zsh reads a command after the closing bracket
    name = word.rsplit("/", 1)[-1]
    if not _NAME.fullmatch(word) or name in _RUNS_ITS_ARGUMENTS | _WRAPPERS or "}" in rest[1:]:
        return False  # a lone `}`: zsh goes on after it
    if name in _SHELLS:
        if rest[1:] and rest[1] != "-c" and not _NAME.fullmatch(rest[1]) \
                or any(w.startswith(("-", "+")) and w != "-c" for w in rest[1:]):
            return False
        if len(rest) >= 3 and rest[1] == "-c":
            return depth < 3 and certain_commands(rest[2], depth + 1)
    return True
