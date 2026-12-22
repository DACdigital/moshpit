#!/usr/bin/env python3
"""PreToolUse hook: a best-effort tripwire against file edits made through the shell.

The worker brief (docs/worker-brief-template.md, section 1) says to change files with the Edit and Write tools.
This hook catches the usual ways a worker breaks that rule. It is NOT a security boundary: a determined bypass
exists, and the brief says so. It loads for every session that reads this repo's settings (lead, reviewers, the
product's own workers), so it must never block a read.

How it judges a Bash command:
- Heredoc bodies are cut out first. Then the text is split into simple commands (on ; && || | & newlines, ( ),
  $(...) and backticks; the inside of a substitution is judged too) and each is tokenised with quote removal.
  Only command words, their own options and arguments, and redirects are judged. Quoted text that belongs to
  another program (grep "sed -i", a commit message) is never judged.
- A command that cannot be parsed is denied (fail closed), and so is any bad payload or internal error.
- Denied: sed/perl/ruby -i, awk -i inplace, ed, ex, vim -c, patch, git apply/checkout --/restore, find -delete;
  tee/cp/mv/install/ln/truncate/rm/touch/mkdir/rmdir/unlink and dd of= when a path is inside the repo or not
  provably outside it; interpreter one-liners and stdin scripts (python, node, perl, ruby, awk) that call a file
  write or delete API; redirects into the repo or to a target that cannot be resolved; a computed program name,
  eval, and a pipe into a shell.
- Not covered: sed w commands, other interpreters, git reset/clean, curl -o, and any program the hook does not know.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

_REASON = ("blocked by the repo's best-effort tripwire against file edits through the shell (worker brief, "
           "section 1, docs/worker-brief-template.md): use the Edit tool for existing files and the Write tool "
           "for new files; a heredoc into cat, e.g. git commit -m, stays allowed")
_MAX_DEPTH = 8
_MAX_EXPANSIONS = 64


class Deny(Exception):
    """Raised with a short label (never a path) when a command is refused."""


# --- tokeniser ------------------------------------------------------------------------------------------------
# A word is a list of (kind, value): "c" a literal char (quoted or plain), "s" an unquoted special char
# ({ } , * ? [ ] ~), "v" a variable name (a substitution is the variable "__SUB__", which never resolves).

Part = tuple[str, str]


@dataclass
class Word:
    parts: list[Part]

    @property
    def text(self) -> str:
        return "".join(("$" + v) if k == "v" else v for k, v in self.parts)

    @property
    def dynamic(self) -> bool:
        return any(k == "v" for k, _ in self.parts)

    def starts_with(self, prefix: str) -> bool:
        head = self.parts[: len(prefix)]
        return len(head) == len(prefix) and all(k in ("c", "s") for k, _ in head) and \
            "".join(v for _, v in head) == prefix


@dataclass
class Redirect:
    op: str
    target: Word


@dataclass
class Command:
    words: list[Word] = field(default_factory=list)
    redirects: list[Redirect] = field(default_factory=list)
    subs: list[str] = field(default_factory=list)
    piped_in: bool = False
    group: str = ""  # "(" or ")": a subshell boundary, no words


_HEREDOC = re.compile(r"""(?<!<)<<(?!<)(-?)[ \t]*(?:'([^'\n]+)'|"([^"\n]+)"|\\?([A-Za-z_]\w*))""")
_REDIRECT_OPS = ("&>>", "<<<", "&>", ">>", ">|", ">&", "<>", "<<", "<&", ">", "<")
_SEPARATORS = ("&&", "||", "|&", ";;", ";", "|", "&")
_VAR = re.compile(r"[A-Za-z_]\w*|[0-9@*#?!$-]")


def _next_heredoc_line(text: str, i: int) -> tuple[int, list[re.Match[str]]]:
    """The newline that ends the next command line with `<<WORD` operators, and those operators.

    Only an operator the shell would see counts: not one in quotes or in a comment. `$(` starts unquoted text again,
    also inside double quotes.
    """
    open_: list[str] = []  # '"' and '(' contexts, innermost last
    ops: list[re.Match[str]] = []
    n = len(text)
    while i < n:
        ch = text[i]
        quoted = bool(open_) and open_[-1] == '"'
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            if quoted:
                open_.pop()
            else:
                open_.append('"')
        elif text.startswith("$(", i):
            open_.append("(")
            i += 1
        elif not quoted:
            if ch == "'":
                j = text.find("'", i + 1)
                i = n if j == -1 else j
            elif ch == "#" and (i == 0 or text[i - 1] in " \t\n;&|()"):
                j = text.find("\n", i)
                i = n if j == -1 else j
                continue
            elif ch == "(":
                open_.append("(")
            elif ch == ")" and open_:
                open_.pop()
            elif text.startswith("<<<", i):
                i += 2
            elif m := _HEREDOC.match(text, i):
                ops.append(m)
                i = m.end()
                continue
            elif ch == "\n" and ops:
                return i, ops
        i += 1
    return -1, []


def strip_heredocs(text: str) -> tuple[str, dict[int, tuple[str, bool]]]:
    """Cut heredoc bodies out. Each `<<WORD` becomes `<<HDn`; bodies[n] is (body, delimiter_was_quoted)."""
    bodies: dict[int, tuple[str, bool]] = {}
    out: list[str] = []
    i = 0
    while True:
        eol, ops = _next_heredoc_line(text, i)
        if not ops:
            out.append(text[i:])
            break
        lines = text[eol + 1:].split("\n")
        used = 0
        found: list[tuple[str, bool]] = []
        for op in ops:
            word = op.group(2) or op.group(3) or op.group(4)
            body: list[str] = []
            for line in lines[used:]:
                used += 1
                shown = line.rstrip("\r")
                if (shown.lstrip("\t") if op.group(1) else shown) == word:
                    found.append(("\n".join(body), bool(op.group(2) or op.group(3))))
                    break
                body.append(line)
            else:
                found = []
                break
        if not found:  # no terminator: not a heredoc after all
            out.append(text[i:eol + 1])
            i = eol + 1
            continue
        base = len(bodies)
        last = i
        for k, op in enumerate(ops):
            out.append(text[last:op.start()] + f"<<HD{base + k}")
            bodies[base + k] = found[k]
            last = op.end()
        out.append(text[last:eol + 1])
        i = eol + 1 + sum(len(x) + 1 for x in lines[:used])
    return "".join(out), bodies


def _match_paren(text: str, i: int) -> int:
    """Index just past the `)` that closes a `(` opened before position i."""
    depth = 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "'":
            j = text.find("'", i + 1)
            if j == -1:
                raise Deny("unparseable command")
            i = j + 1
            continue
        if ch == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            if i >= n:
                raise Deny("unparseable command")
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise Deny("unparseable command")


def _match_backtick(text: str, i: int) -> int:
    n = len(text)
    while i < n:
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == "`":
            return i
        i += 1
    raise Deny("unparseable command")


def tokenise(text: str) -> list[Command]:
    """Split a command text into simple commands, with quote removal. Raises Deny when it cannot parse."""
    cmds: list[Command] = []
    cur = Command()
    word: list[Part] | None = None
    pending: str | None = None  # a redirect operator waiting for its target word
    n = len(text)
    i = 0

    def end_word() -> None:
        nonlocal word, pending
        if word is None:
            return
        w = Word(word)
        word = None
        if pending is not None:
            cur.redirects.append(Redirect(pending, w))
            pending = None
        else:
            cur.words.append(w)

    def end_command(sep: str = "") -> None:
        nonlocal cur
        end_word()
        if pending is not None:
            raise Deny("unparseable command")
        if cur.words or cur.redirects or cur.subs:
            cmds.append(cur)
        cur = Command(piped_in=sep in ("|", "|&"))

    def add(kind: str, value: str) -> None:
        nonlocal word
        if word is None:
            word = []
        word.append((kind, value))

    def add_sub(inner: str) -> None:
        cur.subs.append(inner)
        add("v", "__SUB__")

    def dollar(i: int) -> int:
        if text.startswith("$(", i):
            j = _match_paren(text, i + 2)
            add_sub(text[i + 2:j - 1])
            return j
        if text.startswith("${", i):
            j = text.find("}", i + 2)
            if j == -1:
                raise Deny("unparseable command")
            name = text[i + 2:j]
            add("v", name if re.fullmatch(r"\w+", name) else "__SUB__")
            return j + 1
        m = _VAR.match(text, i + 1)
        if m:
            add("v", m.group(0))
            return m.end()
        add("c", "$")
        return i + 1

    while i < n:
        ch = text[i]
        if ch in " \t":
            end_word()
            i += 1
        elif ch == "\n":
            end_command()
            i += 1
        elif ch == "\\":
            if i + 1 >= n:
                raise Deny("unparseable command")
            if text[i + 1] != "\n":
                add("c", text[i + 1])
            i += 2
        elif ch == "'":
            j = text.find("'", i + 1)
            if j == -1:
                raise Deny("unparseable command")
            if word is None:
                word = []
            word.extend(("c", c) for c in text[i + 1:j])
            i = j + 1
        elif ch == '"':
            i += 1
            if word is None:
                word = []
            while True:
                if i >= n:
                    raise Deny("unparseable command")
                c = text[i]
                if c == '"':
                    i += 1
                    break
                if c == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt in '$`"\\':
                        add("c", nxt)
                    elif nxt != "\n":
                        add("c", "\\")
                        add("c", nxt)
                    i += 2
                elif c == "$":
                    i = dollar(i)
                elif c == "`":
                    j = _match_backtick(text, i + 1)
                    add_sub(text[i + 1:j].replace("\\`", "`"))
                    i = j + 1
                else:
                    add("c", c)
                    i += 1
        elif ch == "$":
            i = dollar(i)
        elif ch == "`":
            j = _match_backtick(text, i + 1)
            add_sub(text[i + 1:j].replace("\\`", "`"))
            i = j + 1
        elif ch == "#" and word is None:
            j = text.find("\n", i)
            i = n if j == -1 else j
        elif ch in "<>" and text.startswith("(", i + 1):
            j = _match_paren(text, i + 2)
            add_sub(text[i + 2:j - 1])
            i = j
        elif any(text.startswith(op, i) for op in _REDIRECT_OPS):
            op = next(op for op in _REDIRECT_OPS if text.startswith(op, i))
            if word is not None and all(k == "c" and v.isdigit() for k, v in word):
                word = None  # a bare number just before the operator is the descriptor: 2>file
            else:
                end_word()
            if pending is not None:
                raise Deny("unparseable command")
            pending = op
            i += len(op)
        elif ch in "()":
            end_command()
            cmds.append(Command(group=ch))
            i += 1
        elif any(text.startswith(s, i) for s in _SEPARATORS):
            sep = next(s for s in _SEPARATORS if text.startswith(s, i))
            end_command(sep)
            i += len(sep)
        elif ch in "*?[]{},":
            add("s", ch)
            i += 1
        elif ch == "~" and word is None:
            add("s", "~")
            i += 1
        else:
            add("c", ch)
            i += 1
    end_command()
    return cmds


# --- path resolution ------------------------------------------------------------------------------------------

_DEVICES = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}
_GLOB_CHARS = "*?["


def _expand_braces(parts: list[Part]) -> list[list[Part]] | None:
    """Bash brace expansion over unquoted braces; None when the result is too large to follow."""
    start = next((k for k, (kind, v) in enumerate(parts) if kind == "s" and v == "{"), None)
    if start is None:
        return [parts]
    depth = 0
    end = None
    for k in range(start, len(parts)):
        kind, v = parts[k]
        if kind == "s" and v == "{":
            depth += 1
        elif kind == "s" and v == "}":
            depth -= 1
            if depth == 0:
                end = k
                break
    literal_to = start + 1 if end is None else end + 1
    inner = [] if end is None else parts[start + 1:end]
    items: list[list[Part]] = [[]]
    depth = 0
    for kind, v in inner:
        depth += (kind == "s" and v == "{") - (kind == "s" and v == "}")
        if kind == "s" and v == "," and depth == 0:
            items.append([])
        else:
            items[-1].append((kind, v))
    if end is not None and len(items) == 1:
        rng = re.fullmatch(r"(-?\d+)\.\.(-?\d+)", "".join(v for k, v in inner if k == "c")) \
            if all(k == "c" for k, _ in inner) else None
        if rng:
            a, b = int(rng.group(1)), int(rng.group(2))
            if abs(b - a) >= _MAX_EXPANSIONS:
                return None
            items = [[("c", ch) for ch in str(x)] for x in range(a, b + (1 if b >= a else -1), 1 if b >= a else -1)]
    if end is None or len(items) == 1:  # not an expansion: the brace stays text
        head = parts[:start] + [("c", v) if k == "s" else (k, v) for k, v in parts[start:literal_to]]
        tail = _expand_braces(parts[literal_to:])
        return None if tail is None else [head + t for t in tail]
    out: list[list[Part]] = []
    for item in items:
        sub = _expand_braces(parts[:start] + item + parts[end + 1:])
        if sub is None:
            return None
        out.extend(sub)
        if len(out) > _MAX_EXPANSIONS:
            return None
    return out


class Resolver:
    """Resolves words to paths and says whether they can be inside the repo."""

    def __init__(self, root: str, env: dict[str, str], assigned: set[str]):
        self.root = os.path.realpath(root)
        self.env = env
        self.assigned = assigned

    def _var(self, name: str, cwd: str | None) -> str | None:
        if name == "PWD":
            return cwd
        if name in self.assigned or not re.fullmatch(r"[A-Za-z_]\w*", name):
            return None
        return self.env.get(name)

    def _chars(self, parts: list[Part], cwd: str | None) -> list[tuple[str, bool]] | None:
        """The expansion as (char, is_glob) pairs; None when a variable or ~user cannot be resolved."""
        out: list[tuple[str, bool]] = []
        k = 0
        if parts and parts[0] == ("s", "~"):
            k = 1
            while k < len(parts) and parts[k] != ("c", "/"):
                k += 1
            home = self.env.get("HOME")
            if k > 1 or not home or "HOME" in self.assigned:
                return None
            out.extend((c, False) for c in home)
        for kind, v in parts[k:]:
            if kind == "v":
                val = self._var(v, cwd)
                if val is None:
                    return None
                out.extend((c, False) for c in val)
            else:
                out.append((v, kind == "s" and v in _GLOB_CHARS))
        return out

    def can_be_inside(self, word: Word, cwd: str | None) -> bool:
        """True unless every expansion of the word is provably outside the repo."""
        expansions = _expand_braces(word.parts)
        if expansions is None:
            return True
        for parts in expansions:
            chars = self._chars(parts, cwd)
            if chars is None:
                return True
            text = "".join(c for c, _ in chars)
            if text in _DEVICES:
                continue
            glob_at = next((idx for idx, (_, g) in enumerate(chars) if g), None)
            if glob_at is not None:
                prefix = text[:glob_at]
                cut = prefix.rfind("/") + 1
                dirpart, leaf = prefix[:cut], prefix[cut:]
                if not os.path.isabs(dirpart):
                    if cwd is None:
                        return True
                    dirpart = os.path.join(cwd, dirpart or ".")
                shown = os.path.realpath(dirpart).rstrip("/") + "/" + leaf
                if shown.startswith(self.root + "/") or shown == self.root or self.root.startswith(shown):
                    return True
                continue
            path = text
            if not os.path.isabs(path):
                if cwd is None:
                    return True
                path = os.path.join(cwd, path)
            real = os.path.realpath(path)
            if real == self.root or real.startswith(self.root + "/"):
                return True
        return False

    def directory(self, word: Word, cwd: str | None) -> str | None:
        """The directory a cd goes to, or None when it cannot be told."""
        expansions = _expand_braces(word.parts)
        if not expansions or len(expansions) != 1:
            return None
        chars = self._chars(expansions[0], cwd)
        if chars is None or any(g for _, g in chars):
            return None
        path = "".join(c for c, _ in chars)
        if not os.path.isabs(path):
            if cwd is None:
                return None
            path = os.path.join(cwd, path)
        return os.path.realpath(path)


# --- judging --------------------------------------------------------------------------------------------------

_STD_WRITE = re.compile(r"\b(?:sys|process|console)\.(?:stdout|stderr)(?:\.buffer)?\.write\w*")
_WRITE_API = re.compile(r"""
    \bopen\b[^)]*?['"][rwaxbt+]*[wax+][rwaxbt+]*['"]
  | \bopen\b[^;\n]*?['"]\s*(?:\+?>{1,2}|\+<)
  | \b(?:write|writelines|writeFile|appendFile|createWriteStream|copyFile|cpSync|unlink|rm|rmdir|rmtree|rename
         |truncate|mkdir|makedirs|symlink|chmod|chown|utime|touch|savefig|to_csv|to_excel|to_json|to_parquet
         |savetxt|binwrite|syswrite)\w*\s*\(
  | \b(?:unlink|rename|rmdir|mkdir|symlink|truncate|chmod|chown)\s+['"$]
  | \bos\.(?:remove|removedirs|replace|system|popen|link|exec\w*|spawn\w*|kill)\b
  | \b(?:fs|path|Path|shutil)\.(?:remove|replace)\b
  | \bshutil\b | \bsubprocess\b | \bchild_process\b | \bexecSync\b | \bspawnSync\b | \bsystem\s*\(
  | \bFile\.(?:write|open|delete|rename|unlink|binwrite|truncate|chmod)\b | \bIO\.(?:write|binwrite)\b
  | \bFileUtils\b
""", re.X)
_AWK_WRITE = re.compile(r"""\bsystem\s*\(|\bprintf?\b[^;}]*?(?:>>?\s*(?:"|\$\w)|\|\s*")|"\s*\|\s*getline""")
_SED_I = re.compile(r"-[A-Za-z0-9]*i|--in-place")
_PERL_I = re.compile(r"-(?![MmIdCDVxeE])[A-Za-z0-9]*i|--in-place")
_RUBY_I = re.compile(r"-(?![MmIdCDVxeErIW])[A-Za-z0-9]*i|--in-place")
_ASSIGN = re.compile(r"[A-Za-z_]\w*\+?=")
_KEYWORDS = {"{", "}", "!", "if", "then", "elif", "else", "while", "until", "do", "time", "fi", "done"}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "ash"}
_PATH_PROGRAMS = {"tee", "cp", "mv", "install", "ln", "truncate", "rm", "touch", "mkdir", "rmdir", "unlink"}
_PATH_OPT_ARGS = {
    "truncate": {"-s", "-r", "--size", "--reference"},
    "install": {"-m", "-o", "-g", "-S", "--mode", "--owner", "--group", "--suffix"},
    "touch": {"-d", "-t", "-r", "--date", "--reference"},
    "mkdir": {"-m", "--mode"},
    "cp": {"-S", "--suffix"},
    "mv": {"-S", "--suffix"},
}
_WRAPPERS = {
    "env": {"-u", "-C"}, "sudo": {"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-D", "-T", "-U"}, "doas": {"-u", "-C"},
    "nice": {"-n"}, "timeout": {"-s", "-k"}, "stdbuf": {"-i", "-o", "-e"}, "ionice": {"-c", "-n", "-p"},
    "xargs": {"-I", "-n", "-P", "-d", "-s", "-L", "-E", "-a"}, "command": set(), "builtin": set(), "exec": set(),
    "nohup": set(), "time": set(), "setsid": set(), "busybox": set(), "npx": set(),
    "uv": {"--with", "--python", "-p", "--directory", "--project", "--env-file", "--extra", "--group", "-w"},
    "poetry": set(), "pipx": set(),
}
_INTERP_STDIN_NAMES = ("python", "pypy", "node", "nodejs", "deno", "bun", "perl", "ruby")


@dataclass
class Ctx:
    res: Resolver
    bodies: dict[int, tuple[str, bool]]


def _opt(w: Word) -> bool:
    return w.starts_with("-") and len(w.parts) > 1


def _scan_code(code: Word | str) -> None:
    text = code if isinstance(code, str) else code.text
    if not isinstance(code, str) and code.dynamic and not re.sub(r"\$\w+", "", text).strip():
        raise Deny("interpreter code that is computed")
    if _WRITE_API.search(_STD_WRITE.sub("", text)):
        raise Deny("interpreter code that writes or deletes files")


def _stdin_body(cmd: Command, ctx: Ctx) -> str | None:
    for r in cmd.redirects:
        if r.op == "<<<":
            return r.target.text
        if r.op == "<<":
            m = re.fullmatch(r"HD(\d+)", r.target.text)
            if m:
                return ctx.bodies[int(m.group(1))][0]
    return None


def _check_redirect(r: Redirect, ctx: Ctx, cwd: str | None) -> None:
    if r.op in ("<", "<<", "<<<", "<&"):
        return
    if r.op == ">&" and not r.target.dynamic and re.fullmatch(r"\d+|-", r.target.text):
        return
    if ctx.res.can_be_inside(r.target, cwd):
        raise Deny("redirect into the repo or to a target that cannot be resolved")


def _attached_target(name: str, w: Word) -> Word | None:
    """The directory in `-tDIR` or `--target-directory=DIR` (also abbreviated or in a cluster), else None."""
    if name not in ("cp", "mv", "ln", "install"):
        return None
    m = re.match(r"--t[a-z-]*=|-[A-Za-z]*?t(?=.)", w.text)
    # the option itself is literal text, so its length in characters is its length in parts
    return Word(w.parts[m.end():]) if m and all(k == "c" for k, _ in w.parts[: m.end()]) else None


def _paths_must_be_outside(name: str, args: list[Word], ctx: Ctx, cwd: str | None) -> None:
    skip_arg = _PATH_OPT_ARGS.get(name, set())
    i = 0
    ended = False
    while i < len(args):
        w = args[i]
        if not ended and w.text == "--":
            ended = True
        elif not ended and _opt(w):
            target = _attached_target(name, w)
            if target is not None and ctx.res.can_be_inside(target, cwd):
                raise Deny("file-writing program aimed into the repo or at an unresolvable path")
            if w.text in skip_arg:
                i += 1
        elif w.text != "-" or ended:
            if ctx.res.can_be_inside(w, cwd):
                raise Deny("file-writing program aimed into the repo or at an unresolvable path")
        i += 1


def _unwrap(name: str, args: list[Word]) -> list[Word] | None:
    """The words after a wrapper command (env, sudo, xargs ...) and its options; None if none follow."""
    optargs = _WRAPPERS[name]
    i = 0
    if name in ("uv", "poetry", "pipx"):
        if not args or args[0].text != "run":
            return None
        i = 1
    duration_pending = name == "timeout"
    while i < len(args):
        w = args[i]
        t = w.text
        if t == "--":
            i += 1
            break
        if _opt(w):
            i += 2 if t in optargs else 1
        elif name == "env" and _ASSIGN.match(t):
            i += 1
        elif duration_pending:
            duration_pending = False
            i += 1
        else:
            break
    rest = args[i:]
    return rest or None


def _python_parts(args: list[Word]) -> tuple[list[Word], str | None]:
    """Code strings of -c options and the script (or '-m'/'-' marker); python stops reading options at it."""
    codes: list[Word] = []
    i = 0
    while i < len(args):
        t = args[i].text
        if t == "-":
            return codes, "-"
        if t.startswith("--"):
            i += 1
            continue
        if t.startswith("-") and len(t) > 1:
            letters = t[1:]
            for j, ch in enumerate(letters):
                rest = letters[j + 1:]
                if ch == "c":
                    if rest:
                        codes.append(Word([("c", c) for c in rest]))
                    elif i + 1 < len(args):
                        codes.append(args[i + 1])
                        i += 1
                    break
                if ch == "m":
                    return codes, "-m"
                if ch in "WX":
                    if not rest:
                        i += 1
                    break
            i += 1
            continue
        return codes, t
    return codes, None


def _judge_shell_text(text: str, ctx: Ctx, cwd: str | None, depth: int) -> None:
    check(text, ctx, cwd, depth + 1)


def _judge_words(words: list[Word], st: Command, ctx: Ctx, cwd: str | None, depth: int) -> None:
    while True:
        while words and (words[0].text in _KEYWORDS or (_ASSIGN.match(words[0].text) and not _opt(words[0]))):
            words = words[1:]
        if not words:
            return
        w0 = words[0]
        if w0.dynamic or any(k == "s" and v in "*?" for k, v in w0.parts) or (
                len(w0.parts) > 1 and any(k == "s" and v == "{" for k, v in w0.parts)):
            raise Deny("computed program name")
        name = os.path.basename(w0.text)
        if name == "eval":
            raise Deny("eval")
        if name in _WRAPPERS:
            rest = _unwrap(name, words[1:])
            if rest is None:
                return
            words = rest
            continue
        break
    args = words[1:]
    texts = [a.text for a in args]
    body = _stdin_body(st, ctx)

    if name == "sed":
        if any(_SED_I.match(t) for t in texts):
            raise Deny("in-place editing")
    elif name == "perl":
        if any(_PERL_I.match(t) for t in texts):
            raise Deny("in-place editing")
        for k, t in enumerate(texts):
            if re.fullmatch(r"-[A-Za-z0-9]*[eE]", t) and k + 1 < len(args):
                _scan_code(args[k + 1])
        _stdin_script(name, args, texts, st, body)
    elif name == "ruby":
        if any(_RUBY_I.match(t) for t in texts):
            raise Deny("in-place editing")
        for k, t in enumerate(texts):
            if re.fullmatch(r"-[A-Za-z0-9]*e", t) and k + 1 < len(args):
                _scan_code(args[k + 1])
        _stdin_script(name, args, texts, st, body)
    elif name in ("awk", "gawk", "mawk", "nawk"):
        for k, t in enumerate(texts):
            if t == "-iinplace" or t.startswith("--include=inplace") or (
                    t in ("-i", "--include") and k + 1 < len(texts) and texts[k + 1].startswith("inplace")):
                raise Deny("in-place editing")
            if not t.startswith("-") and _AWK_WRITE.search(t):
                raise Deny("awk program that writes files or runs commands")
    elif name in _PATH_PROGRAMS:
        _paths_must_be_outside(name, args, ctx, cwd)
    elif name == "dd":
        for a in args:
            if a.starts_with("of="):
                if ctx.res.can_be_inside(Word(a.parts[3:]), cwd):
                    raise Deny("file-writing program aimed into the repo or at an unresolvable path")
    elif name in ("ed", "ex"):
        raise Deny("line editor")
    elif name in ("vi", "vim", "nvim", "view"):
        if any(t.startswith(("-c", "+", "--cmd")) or t in ("-s", "-S", "-es", "-Es", "-E") for t in texts):
            raise Deny("editor run with commands")
    elif name == "patch":
        if "--dry-run" not in texts:
            raise Deny("patch")
    elif name == "find":
        _judge_find(args, st, ctx, cwd, depth)
    elif name == "git":
        _judge_git(args, texts)
    elif re.fullmatch(r"(?:python|pypy)[\d.]*", name):
        codes, script = _python_parts(args)
        for c in codes:
            _scan_code(c)
        if not codes and script in (None, "-"):
            _stdin_check(st, body)
    elif name in ("node", "nodejs", "deno", "bun"):
        codes = []
        used: set[int] = set()
        for k, t in enumerate(texts):
            if t in ("-e", "-p", "--eval", "--print") or re.fullmatch(r"-[pe]{1,2}", t):
                if k + 1 < len(args):
                    codes.append(args[k + 1])
                    used.update((k, k + 1))
            elif t.startswith(("--eval=", "--print=")):
                codes.append(Word([("c", c) for c in t.split("=", 1)[1]]))
                used.add(k)
        for c in codes:
            _scan_code(c)
        positional = [t for k, t in enumerate(texts) if k not in used and not t.startswith("-")]
        if not codes and (not positional or positional[0] == "-"):
            _stdin_check(st, body)
    elif name in _SHELLS:
        _judge_shell(args, texts, st, ctx, cwd, depth, body)


def _stdin_script(name: str, args: list[Word], texts: list[str], st: Command, body: str | None) -> None:
    has_code = any(re.fullmatch(r"-[A-Za-z0-9]*[eE]", t) for t in texts)
    if not has_code and not any(not t.startswith("-") or t == "-" for t in texts):
        _stdin_check(st, body)


def _stdin_check(st: Command, body: str | None) -> None:
    if body is not None:
        _scan_code(body)
    elif st.piped_in:
        raise Deny("interpreter script read from a pipe")


def _judge_shell(args: list[Word], texts: list[str], st: Command, ctx: Ctx, cwd: str | None, depth: int,
                 body: str | None) -> None:
    for k, t in enumerate(texts):
        if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", t):
            for nxt in args[k + 1:]:
                if not _opt(nxt):
                    _judge_shell_text(nxt.text, ctx, cwd, depth)
                    return
            return
    if any(not t.startswith("-") for t in texts):
        return  # runs a script file
    if body is not None:
        _judge_shell_text(body, ctx, cwd, depth)
    elif st.piped_in:
        raise Deny("pipe into a shell")


def _judge_find(args: list[Word], st: Command, ctx: Ctx, cwd: str | None, depth: int) -> None:
    for k, a in enumerate(args):
        t = a.text
        if t in ("-delete", "-fprint", "-fprintf", "-fprint0", "-fls"):
            raise Deny("find that deletes or writes files")
        if t in ("-exec", "-execdir", "-ok", "-okdir"):
            sub: list[Word] = []
            for b in args[k + 1:]:
                if b.text in (";", "+"):
                    break
                sub.append(b)
            if sub:
                _judge_words(sub, Command(), ctx, cwd, depth)


def _judge_git(args: list[Word], texts: list[str]) -> None:
    i = 0
    while i < len(texts) and texts[i].startswith("-"):
        i += 2 if texts[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    if i >= len(texts):
        return
    sub, rest = texts[i], texts[i + 1:]
    if sub == "apply":
        readonly = "--check" in rest or (any(f in rest for f in ("--stat", "--numstat", "--summary"))
                                         and "--apply" not in rest)
        if not readonly or any(f in rest for f in ("--index", "--cached", "-3", "--3way")):
            raise Deny("git apply")
    elif sub == "checkout":
        if "--" in rest or "." in rest or "-f" in rest or "--force" in rest:
            raise Deny("git checkout of files")
    elif sub == "restore":
        if not ("--staged" in rest or "-S" in rest) or "--worktree" in rest or "-W" in rest:
            raise Deny("git restore")


def _cd_target(cmd: Command, ctx: Ctx, cwd: str | None) -> str | None:
    words = list(cmd.words)
    while words and _ASSIGN.match(words[0].text):
        words = words[1:]
    if not words or words[0].text not in ("cd", "pushd", "popd"):
        return cwd
    if words[0].text == "popd":
        return None
    args = [w for w in words[1:] if w.text not in ("-L", "-P", "--")]
    if not args:
        home = ctx.res.env.get("HOME")
        return os.path.realpath(home) if home else None
    if len(args) != 1 or args[0].text == "-":
        return None
    return ctx.res.directory(args[0], cwd)


def check(text: str, ctx: Ctx, cwd: str | None, depth: int = 0) -> None:
    """Raise Deny when any simple command in the text writes files through the shell."""
    if depth > _MAX_DEPTH:
        raise Deny("command nested too deeply")
    stack: list[str | None] = []
    for cmd in tokenise(text):
        if cmd.group == "(":
            stack.append(cwd)
            continue
        if cmd.group == ")":
            cwd = stack.pop() if stack else cwd
            continue
        for r in cmd.redirects:
            _check_redirect(r, ctx, cwd)
            m = re.fullmatch(r"HD(\d+)", r.target.text) if r.op == "<<" else None
            if m and not ctx.bodies[int(m.group(1))][1]:
                _check_body_substitutions(ctx.bodies[int(m.group(1))][0], ctx, cwd, depth)
        for sub in cmd.subs:
            check(sub, ctx, cwd, depth + 1)
        _judge_words(cmd.words, cmd, ctx, cwd, depth)
        cwd = _cd_target(cmd, ctx, cwd)


def _check_body_substitutions(body: str, ctx: Ctx, cwd: str | None, depth: int) -> None:
    """An unquoted heredoc delimiter lets $(...) and backticks in the body run."""
    for m in re.finditer(r"\$\(", body):
        check(body[m.end():_match_paren(body, m.end()) - 1], ctx, cwd, depth + 1)
    for m in re.finditer(r"(?<!\\)`", body):
        j = _match_backtick(body, m.end())
        check(body[m.end():j], ctx, cwd, depth + 1)


def decide(command: str, cwd: str | None, root: str, env: dict[str, str]) -> str | None:
    """The refusal label for a Bash command, or None when it is allowed."""
    assigned = set(re.findall(r"(?<![\w-])([A-Za-z_]\w*)\+?=", command))
    assigned |= set(re.findall(r"\bfor\s+([A-Za-z_]\w*)\s+in\b", command))
    assigned |= set(re.findall(r"\bread\s+(?:-\w+\s+)*([A-Za-z_]\w*)", command))
    text, bodies = strip_heredocs(command)
    try:
        check(text, Ctx(Resolver(root, env, assigned), bodies), cwd)
    except Deny as e:
        return str(e)
    return None


# --- hook protocol --------------------------------------------------------------------------------------------

def _deny(label: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": f"{_REASON} ({label})"}}


def run(raw: str, root: str | None = None, env: dict[str, str] | None = None) -> dict | None:
    """The hook's answer for one payload: a deny dict, or None to let the call go. Never raises."""
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return _deny("payload is not an object")
        if payload.get("hook_event_name") not in (None, "PreToolUse"):
            return None
        tool = payload.get("tool_name")
        if not isinstance(tool, str):
            return _deny("payload has no tool name")
        if tool != "Bash":
            return None
        tool_input = payload.get("tool_input")
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(command, str):
            return _deny("payload has no command text")
        root = root or os.environ.get("CLAUDE_PROJECT_DIR") or str(Path(__file__).resolve().parents[2])
        cwd = payload.get("cwd", root)
        cwd = cwd if isinstance(cwd, str) and os.path.isabs(cwd) else None
        label = decide(command, cwd, root, dict(os.environ if env is None else env))
        return _deny(label) if label else None
    except Exception:  # noqa: BLE001 - a hook that fails must not wave the call through
        return _deny("hook error")


def main() -> int:
    try:
        out = run(sys.stdin.read())
    except Exception:  # noqa: BLE001
        out = _deny("hook error")
    if out:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
