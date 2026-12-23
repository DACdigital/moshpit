"""Operator command store: the setup, test, acceptance, mobile start and eval commands of a project.

A command is a JSON argv list, run without a shell. Only the operator sets one (`set`) or copies a reviewed proposal
into the store (`adopt`). Text from the repository (project.yaml, roles/*.md) can only become a proposal (`propose`),
and nothing runs a proposal. `adopt` takes the sha256 of the proposal text the operator saw, and refuses any other.

No caller reads the store yet: setup, checks, acceptance and the mobile check still use their old sources until they
are switched over. Functions here do not commit; the caller commits. They take the write lock when no transaction is
open, so a check and the write after it are one step.
"""

import hashlib
import json
import os
import re
import shlex
import sqlite3

from moshpit import audit
from moshpit.db import begin_write, now

FIXED_NAMES = ("setup", "test", "acceptance", "mobile_start")
PLACEHOLDERS = ("port", "item", "results", "evidence")
MAX_LINE = 8192  # characters of a command line, and of the whole argv
SHELL_CHARS = "|&;<>`$\n\r"  # refused anywhere in a line, quoted or not: no shell runs it, so none of it would work

_ROLE = re.compile(r"[a-z0-9][a-z0-9-]*")  # the loader's role id pattern
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
_SHELLS = ("sh", "bash", "dash", "zsh", "ksh")
_SHELL_VALUE = re.compile(r"(?<!\$)\{(" + "|".join(PLACEHOLDERS) + r")\}")  # ${port} is the shell's own variable
_ASSIGNMENT = re.compile(r"\s*[A-Za-z_][A-Za-z0-9_]*\+?=")
_UNUSABLE = re.compile(r"[\0\ud800-\udfff]")  # NUL and lone surrogates: no program or database takes them
# first words that only mean something to a shell
_BUILTINS = frozenset("! . : alias builtin case cd command eval exec exit export for hash if local read readonly return"
                      " set shift source times trap type ulimit umask unalias unset until wait while {".split())


class CommandError(ValueError):
    """A refused command, name, argv or adoption. `code` is stable; `hint` says what to do instead."""

    def __init__(self, code: str, message: str, hint: str = ""):
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


def check_name(name: str) -> str:
    if name in FIXED_NAMES:
        return name
    if isinstance(name, str) and name.startswith("eval:") and _ROLE.fullmatch(name[5:]):
        return name
    raise CommandError("UNKNOWN_COMMAND", "unknown command name",
                       "use setup, test, acceptance, mobile_start or eval:<role id>")


def text_sha256(text: str) -> str:
    """The sha256 of the text exactly as written, UTF-8, with no normalisation."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _shell_hint(text: str) -> str:
    return f"no shell runs this command; to use one on purpose, set it as {json.dumps(['sh', '-c', text])}"


def _check_placeholders(element: str) -> None:
    for found in _PLACEHOLDER.findall(element):
        if found not in PLACEHOLDERS:
            raise CommandError("UNKNOWN_PLACEHOLDER", f"unknown placeholder {{{found}}}",
                               "placeholders are " + ", ".join("{" + p + "}" for p in PLACEHOLDERS))


def _scripts(argv: list[str]) -> frozenset[int]:
    """The positions of the script a shell in argv is given with -c, also behind a wrapper such as env."""
    found = []
    for start, word in enumerate(argv):
        if os.path.basename(word) not in _SHELLS:
            continue
        i, command = start + 1, False
        while i < len(argv) and len(argv[i]) > 1 and argv[i][0] in "-+":
            option, i = argv[i], i + 1
            if option == "--":
                break
            if not option.startswith("--"):
                command = command or (option[0] == "-" and "c" in option)
                i += option[-1] in "oO"  # -o pipefail: the next word belongs to the option
        if command and i < len(argv):
            found.append(i)
    return frozenset(found)


def _check_elements(argv: list[str]) -> None:
    """Known placeholders only. A script gets none: its value would run as shell text. Other braces in it are its own."""
    scripts = _scripts(argv)
    for i, element in enumerate(argv):
        if i not in scripts:
            _check_placeholders(element)
        elif _SHELL_VALUE.search(element):
            raise CommandError("SHELL_PLACEHOLDER", "a placeholder inside a shell script would run its value as code",
                               'pass it after the script: ["sh", "-c", "check \\"$1\\"", "sh", "{item}"]')


def _needs_shell(text: str) -> bool:
    """A comment, ~, a glob or a parenthesis outside quotes: split into argv, the line would mean something else."""
    quote, start, skip = "", True, False
    for c in text:
        if skip:
            skip = False
        elif c == "\\" and quote != "'":
            skip = True
        elif quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c in "*?[()" or (start and c in "#~"):
            return True
        start = not quote and not skip and c in " \t"
    return False


def parse_line(text: str) -> list[str]:
    """Split a command line into argv like a POSIX shell would split words. Shell syntax is refused, not run."""
    if not isinstance(text, str) or not text.strip():
        raise CommandError("EMPTY_COMMAND", "the command is empty")
    if len(text) > MAX_LINE:
        raise CommandError("TOO_LONG", f"the command is longer than {MAX_LINE} characters")
    if _UNUSABLE.search(text):
        raise CommandError("BAD_CHARACTER", "the command contains a NUL or a lone surrogate character")
    if any(c in text for c in SHELL_CHARS):
        raise CommandError("SHELL_SYNTAX", "the command uses shell syntax (| & ; < > $ ` or a line break)",
                           _shell_hint(text))
    try:
        argv = shlex.split(text, comments=False, posix=True)
    except ValueError:
        raise CommandError("BAD_QUOTING", "the command has an unclosed quote or a trailing backslash")
    if _ASSIGNMENT.match(text) or _needs_shell(text) or (argv and argv[0] in _BUILTINS):
        raise CommandError("SHELL_SYNTAX", "the command needs a shell (NAME=, #, ~, a glob, ( ) or a shell builtin)",
                           _shell_hint(text))
    if not argv or not argv[0]:
        raise CommandError("EMPTY_COMMAND", "the command has no program")
    _check_elements(argv)
    return argv


def check_argv(argv) -> list[str]:
    """A stored argv: a non-empty list of strings, a program, no NUL, known placeholders only, at most MAX_LINE."""
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise CommandError("BAD_ARGV", "argv must be a non-empty list of strings")
    if not argv[0]:
        raise CommandError("BAD_ARGV", "argv has no program")
    if any(_UNUSABLE.search(a) for a in argv):
        raise CommandError("BAD_ARGV", "argv contains a NUL or a lone surrogate character")
    if sum(len(a) for a in argv) > MAX_LINE:
        raise CommandError("BAD_ARGV", f"argv is longer than {MAX_LINE} characters")
    _check_elements(argv)
    return list(argv)


def substitute(argv: list[str], mapping: dict[str, str]) -> list[str]:
    """Replace {port} {item} {results} {evidence} inside each element, once, with the value as is: no quoting, so a
    value stays one argument whatever it holds. A shell script is left as it is, and a placeholder in one is refused.
    An unknown placeholder or a missing value is refused."""
    for key in mapping:
        if key not in PLACEHOLDERS:
            raise CommandError("UNKNOWN_PLACEHOLDER", f"unknown placeholder {{{key}}}")

    def one(m: re.Match) -> str:
        key = m.group(1)
        if key not in mapping:
            raise CommandError("MISSING_VALUE", f"no value for {{{key}}}")
        return str(mapping[key])
    _check_elements(argv)
    scripts = _scripts(argv)
    return [element if i in scripts else _PLACEHOLDER.sub(one, element) for i, element in enumerate(argv)]


def _lock(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        begin_write(conn)


def _actor(by: str) -> str:
    if not isinstance(by, str) or not by.strip():
        raise CommandError("BAD_ACTOR", "who set the command is missing")
    return by


def get(conn: sqlite3.Connection, project_id: str, name: str) -> list[str] | None:
    """The operator's argv for this command, or None when it is not set."""
    check_name(name)
    row = conn.execute("SELECT argv FROM project_command WHERE project_id = ? AND name = ?", (project_id, name)).fetchone()
    return json.loads(row["argv"]) if row else None


def _store(conn, project_id: str, name: str, argv: list[str], by: str) -> list[str] | None:
    previous = get(conn, project_id, name)
    ts = now()
    conn.execute("INSERT INTO project_command (project_id, name, argv, set_by, set_at, created_at) VALUES (?,?,?,?,?,?)"
                 " ON CONFLICT(project_id, name) DO UPDATE SET argv = excluded.argv, set_by = excluded.set_by,"
                 " set_at = excluded.set_at", (project_id, name, json.dumps(argv), by, ts, ts))
    return previous


def set(conn: sqlite3.Connection, project_id: str, name: str, argv: list[str], by: str) -> None:  # noqa: A001
    """The operator sets a command directly. One audit row names who."""
    check_name(name)
    by = _actor(by)
    argv = check_argv(argv)
    _lock(conn)
    previous = _store(conn, project_id, name, argv, by)
    audit.record(conn, project_id, "command.set", "command", name, {"name": name, "argv": argv, "previous": previous},
                 actor_type="human", actor_id=by)


def _adoptable(text: str, argv_json: str | None) -> list[str]:
    return json.loads(argv_json) if argv_json is not None else ["sh", "-c", text]


def _supersede(conn, project_id: str, name: str, actor_type: str, actor_id: str) -> None:
    row = conn.execute("SELECT id, sha256 FROM command_proposal WHERE project_id = ? AND name = ? AND state = 'pending'",
                       (project_id, name)).fetchone()
    if row:
        conn.execute("UPDATE command_proposal SET state = 'superseded', updated_at = ? WHERE id = ? AND state = 'pending'",
                     (now(), row["id"]))
        audit.record(conn, project_id, "command.superseded", "command", name, {"name": name, "sha256": row["sha256"]},
                     actor_type=actor_type, actor_id=actor_id)


def propose(conn: sqlite3.Connection, project_id: str, name: str, text: str, source_file: str | None,
            source_commit: str | None, reason: str, actor_type: str = "moshpit", actor_id: str = "sync") -> dict | None:
    """Record repository text as a proposal for this command. Returns the new proposal, or None when nothing was
    added: the text is the pending proposal already, or it splits to the argv in the store (then a pending proposal
    for another text is superseded). A new text supersedes the pending one. Nothing runs a proposal."""
    check_name(name)
    try:
        argv: list[str] | None = parse_line(text)
    except CommandError as e:
        if e.code != "SHELL_SYNTAX":
            raise
        argv = None
    offered = check_argv(argv if argv is not None else ["sh", "-c", text])  # what adopt would store
    digest = text_sha256(text)
    _lock(conn)
    current = conn.execute("SELECT sha256 FROM command_proposal WHERE project_id = ? AND name = ? AND state = 'pending'",
                           (project_id, name)).fetchone()
    if current and current["sha256"] == digest:
        return None
    _supersede(conn, project_id, name, actor_type, actor_id)
    if get(conn, project_id, name) == offered:
        return None  # the repository says what the store says: nothing to review
    ts = now()
    conn.execute("INSERT INTO command_proposal (project_id, name, text, argv, sha256, source_file, source_commit, reason,"
                 " state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?, 'pending', ?, ?)",
                 (project_id, name, text, None if argv is None else json.dumps(argv), digest, source_file, source_commit,
                  reason, ts, ts))
    audit.record(conn, project_id, "command.proposed", "command", name,
                 {"name": name, "sha256": digest, "text": text, "source_file": source_file,
                  "source_commit": source_commit, "reason": reason}, actor_type=actor_type, actor_id=actor_id)
    return next(p for p in pending(conn, project_id) if p["name"] == name)


def pending(conn: sqlite3.Connection, project_id: str) -> list[dict]:
    """The proposals waiting for the operator, one per command name. `argv` is what adopt would store, and `shell`
    says it is ["sh", "-c", text] because the text uses shell syntax."""
    rows = conn.execute("SELECT * FROM command_proposal WHERE project_id = ? AND state = 'pending' ORDER BY name",
                        (project_id,)).fetchall()
    return [{"name": r["name"], "text": r["text"], "sha256": r["sha256"], "argv": _adoptable(r["text"], r["argv"]),
             "shell": r["argv"] is None, "source_file": r["source_file"], "source_commit": r["source_commit"],
             "reason": r["reason"], "created_at": r["created_at"]} for r in rows]


def adopt(conn: sqlite3.Connection, project_id: str, name: str, sha256: str, by: str) -> list[str]:
    """Copy the pending proposal into the store, only if `sha256` is that proposal's. Returns the stored argv."""
    check_name(name)
    by = _actor(by)
    _lock(conn)
    current = conn.execute("SELECT * FROM command_proposal WHERE project_id = ? AND name = ? AND state = 'pending'",
                           (project_id, name)).fetchone()
    if current is None or current["sha256"] != sha256:
        if conn.execute("SELECT 1 FROM command_proposal WHERE project_id = ? AND name = ? AND state = 'adopted'"
                        " AND sha256 = ?", (project_id, name, sha256)).fetchone():
            raise CommandError("PROPOSAL_ADOPTED", "this proposal is adopted already", "reload the project commands")
        if current is None:
            raise CommandError("NO_PROPOSAL", "no proposal is waiting for this command", "reload the project commands")
        raise CommandError("PROPOSAL_CHANGED", "the proposal changed since it was shown",
                           "reload the project commands and review the new text")
    argv = check_argv(_adoptable(current["text"], current["argv"]))
    moved = conn.execute("UPDATE command_proposal SET state = 'adopted', updated_at = ? WHERE id = ? AND state = 'pending'",
                         (now(), current["id"])).rowcount
    if moved != 1:  # unreachable under the write lock; fail closed if a caller held a stale read
        raise CommandError("PROPOSAL_CHANGED", "the proposal changed since it was shown",
                           "reload the project commands and review the new text")
    previous = _store(conn, project_id, name, argv, by)
    audit.record(conn, project_id, "command.adopted", "command", name,
                 {"name": name, "sha256": sha256, "argv": argv, "previous": previous}, actor_type="human", actor_id=by)
    return argv
