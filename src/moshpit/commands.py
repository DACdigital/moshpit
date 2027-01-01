"""Operator command store: the setup, test, acceptance, mobile start and eval commands of a project.

A command is a JSON argv list, run without a shell. Only the operator sets one (`set`) or copies a reviewed proposal
into the store (`adopt`). Text from the repository (project.yaml, roles/*.md) can only become a proposal (`propose`),
and nothing runs a proposal. `adopt` takes the sha256 of the proposal text the operator saw, and refuses any other.

Every one of them runs from the store only (`runnable`). Functions here do not commit; the caller commits. They take the
write lock when no transaction is open, so a check and the write after it are one step.

The two policy settings of project.yaml (`SETTINGS`) take the same way: the text of the proposal is the value as JSON,
and the accepted value is in project_setting. Only `setting` gives one to the code that uses it.
"""

import hashlib
import json
import re
import shlex
import sqlite3

from moshpit import audit
from moshpit.db import begin_write, now

FIXED_NAMES = ("setup", "test", "acceptance", "mobile_start")
PLACEHOLDERS = ("port", "item", "results", "evidence")
SETTINGS = ("sandbox_hosts", "seat_owner")
VALUES = {"acceptance": ("item", "results", "evidence"), "mobile_start": ("port",)}  # what each command gets when it runs
MAX_LINE = 8192  # characters of a command line, and of the whole argv
SHELL_CHARS = "|&;<>`$\n\r"  # refused anywhere in a line, quoted or not: no shell runs it, so none of it would work

_ROLE = re.compile(r"[a-z0-9][a-z0-9-]*")  # the loader's role id pattern
_PLACEHOLDER = re.compile(r"(?<!\$)\{([a-z_]+)\}")  # ${port} is the shell's own variable
_SAFE_VALUE = re.compile(r"[A-Za-z0-9_./][A-Za-z0-9_./-]*")  # one plain word: nothing a shell or a program reads
_ASSIGNMENT = re.compile(r"\s*[A-Za-z_][A-Za-z0-9_]*\+?=")
_UNUSABLE = re.compile(r"[\0\ud800-\udfff]")  # NUL and lone surrogates: no program or database takes them
_HOST = re.compile(r"(\*\.)?[A-Za-z0-9_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*(:[0-9]{1,5})?")  # ASCII: no lookalikes
# first words that only mean something to a shell
_BUILTINS = frozenset("! . : alias builtin case cd command eval exec exit export for hash if local read readonly return"
                      " set shift source times trap type ulimit umask unalias unset until wait while {".split())


WHERE = "'Commands to review' on the project home page"  # the screen where the operator accepts a command
ARCHITECT = "named by the architect"  # the reason of a test command no file holds yet (flow/testline.py)
# Lock files whose setup line moshpit suggests. Such a suggestion holds nothing back until a person accepts it.
LOCK_FILES = {"uv.lock": "uv sync", "package-lock.json": "npm ci"}
SUGGESTED = "suggested by moshpit because of this lock file, nothing runs until you accept it"
FOUND = "found by moshpit in the project's test files, nothing runs until you accept it"
FOUND_COMMAND = "python3 -m unittest"  # the command the test files it finds can run (flow/sync.py)


def suggestions() -> list[str]:
    """Every setup line moshpit can suggest: one lock file, or both in the order of LOCK_FILES."""
    lines = list(LOCK_FILES.values())
    return [*lines, " && ".join(lines)]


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


def kind(name: str) -> str:
    return "setting" if name in SETTINGS else "command"


def _check_known(name: str) -> None:
    if name not in SETTINGS:
        check_name(name)


def check_setting(name: str, text: str) -> list[str] | str:
    """The value in the JSON `text` of a setting: a list of host names, or one user id. Refuses anything else."""
    if len(text) > MAX_LINE:
        raise CommandError("TOO_LONG", f"the value is longer than {MAX_LINE} characters")
    value = json.loads(text)
    if name == "sandbox_hosts":
        if not isinstance(value, list):
            raise CommandError("BAD_HOST", "it is not a list of host names")
        for i, host in enumerate(value, 1):
            if not isinstance(host, str) or not _HOST.fullmatch(host):
                raise CommandError("BAD_HOST", f"entry {i} is not a host name")
    elif not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise CommandError("BAD_USER", "it is not a user id")
    return value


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


def _is_script(argv: list[str], i: int) -> bool:
    """The line of ["sh", "-c", line], the form a shell line is stored in: braces in it may be the shell's own."""
    return i == 2 and argv[:2] == ["sh", "-c"]


def _check_elements(argv: list[str]) -> None:
    for i, element in enumerate(argv):
        if not _is_script(argv, i):
            _check_placeholders(element)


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


def check_argv(argv: object) -> list[str]:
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
    """Replace {port} {item} {results} {evidence} inside each element, once. A value must be one plain word (letters,
    digits, _ . / -, not starting with -), so it is data wherever the command puts it, a shell line included. This is
    the boundary: nothing here tries to tell how a command reads its arguments. An unsafe value, an unknown
    placeholder or a missing value is refused."""
    for key in mapping:
        if key not in PLACEHOLDERS:
            raise CommandError("UNKNOWN_PLACEHOLDER", f"unknown placeholder {{{key}}}")
        if not _SAFE_VALUE.fullmatch(str(mapping[key])):
            raise CommandError("UNSAFE_VALUE", f"the value of {{{key}}} is not a plain word",
                               "use letters, digits, _ . / - and no leading -")

    def one(m: re.Match) -> str:
        key = m.group(1)
        if key not in PLACEHOLDERS:
            return m.group(0)  # only in a shell line: elsewhere it is refused above
        if key not in mapping:
            raise CommandError("MISSING_VALUE", f"no value for {{{key}}}")
        return str(mapping[key])
    _check_elements(argv)
    return [_PLACEHOLDER.sub(one, element) for element in argv]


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


def setting(conn: sqlite3.Connection, project_id: str, name: str) -> list[str] | str | None:
    """The value of a policy setting in force, or None when none is. The one way it reaches the code that uses it."""
    row = conn.execute("SELECT value FROM project_setting WHERE project_id = ? AND key = ?", (project_id, name)).fetchone()
    return json.loads(row["value"]) if row else None


def _in_force(conn: sqlite3.Connection, project_id: str, name: str) -> list[str] | str | None:
    return setting(conn, project_id, name) if name in SETTINGS else get(conn, project_id, name)


def _detail(name: str, value: list[str] | str) -> dict:
    return {"value" if name in SETTINGS else "argv": value}


def _store(conn: sqlite3.Connection, project_id: str, name: str, argv: list[str] | str,
           by: str) -> list[str] | str | None:
    previous = _in_force(conn, project_id, name)
    ts = now()
    if name in SETTINGS:
        conn.execute("INSERT INTO project_setting (project_id, key, value, set_by, set_at, created_at) VALUES (?,?,?,?,?,?)"
                     " ON CONFLICT(project_id, key) DO UPDATE SET value = excluded.value, set_by = excluded.set_by,"
                     " set_at = excluded.set_at", (project_id, name, json.dumps(argv), by, ts, ts))
        return previous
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


def keep_hosts(conn: sqlite3.Connection, project_id: str, hosts: list[str]) -> None:
    """The upgrade keeps hosts of the built-in list in force, so that no agent reaches more than before."""
    _store(conn, project_id, "sandbox_hosts", hosts, "migration")
    audit.record(conn, project_id, "setting.kept", "setting", "sandbox_hosts", {"name": "sandbox_hosts", "value": hosts},
                 actor_type="moshpit", actor_id="migration")


def _adoptable(text: str, argv_json: str | None) -> list[str]:
    return json.loads(argv_json) if argv_json is not None else ["sh", "-c", text]


def _supersede(conn: sqlite3.Connection, project_id: str, name: str, actor_type: str, actor_id: str) -> None:
    row = conn.execute("SELECT id, sha256 FROM command_proposal WHERE project_id = ? AND name = ? AND state = 'pending'",
                       (project_id, name)).fetchone()
    if row:
        conn.execute("UPDATE command_proposal SET state = 'superseded', updated_at = ? WHERE id = ? AND state = 'pending'",
                     (now(), row["id"]))
        audit.record(conn, project_id, f"{kind(name)}.superseded", kind(name), name, {"name": name, "sha256": row["sha256"]},
                     actor_type=actor_type, actor_id=actor_id)


def withdraw(conn: sqlite3.Connection, project_id: str, name: str, actor_type: str = "moshpit",
             actor_id: str = "sync") -> None:
    """The repository no longer offers this command: its pending proposal can no longer be adopted."""
    _lock(conn)
    _supersede(conn, project_id, name, actor_type, actor_id)


def offer(text: str) -> tuple[list[str] | None, list[str]]:
    """The argv the line splits to (None when it needs a shell) and what adopt would store. Refuses the rest."""
    try:
        argv: list[str] | None = parse_line(text)
    except CommandError as e:
        if e.code != "SHELL_SYNTAX":
            raise
        argv = None
    return argv, check_argv(argv if argv is not None else ["sh", "-c", text])


def _offer(name: str, text: str) -> tuple[list[str] | None, list[str] | str]:
    return (None, check_setting(name, text)) if name in SETTINGS else offer(text)


def propose(conn: sqlite3.Connection, project_id: str, name: str, text: str, source_file: str | None,
            source_commit: str | None, reason: str, actor_type: str = "moshpit", actor_id: str = "sync") -> dict | None:
    """Record repository text as a proposal for this command. Returns the new proposal, or None when nothing was
    added: the text is the pending proposal already, or it splits to the argv in the store (then a pending proposal
    for another text is superseded). A new text supersedes the pending one. Nothing runs a proposal."""
    _check_known(name)
    argv, offered = _offer(name, text)
    digest = text_sha256(text)
    _lock(conn)
    current = conn.execute("SELECT sha256 FROM command_proposal WHERE project_id = ? AND name = ? AND state = 'pending'",
                           (project_id, name)).fetchone()
    if current and current["sha256"] == digest:
        return None
    _supersede(conn, project_id, name, actor_type, actor_id)
    if _in_force(conn, project_id, name) == offered:
        return None  # the repository says what the store says: nothing to review
    ts = now()
    conn.execute("INSERT INTO command_proposal (project_id, name, text, argv, sha256, source_file, source_commit, reason,"
                 " state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?, 'pending', ?, ?)",
                 (project_id, name, text, None if argv is None else json.dumps(argv), digest, source_file, source_commit,
                  reason, ts, ts))
    audit.record(conn, project_id, f"{kind(name)}.proposed", kind(name), name,
                 {"name": name, "sha256": digest, "text": text, "source_file": source_file,
                  "source_commit": source_commit, "reason": reason}, actor_type=actor_type, actor_id=actor_id)
    return next(p for p in pending(conn, project_id) if p["name"] == name)


def note_repo(conn: sqlite3.Connection, project_id: str, name: str, text: str, source_file: str | None,
              source_commit: str | None, error: CommandError | None = None) -> None:
    """Remember that the repository offers this command. `error` says why the text cannot be one."""
    conn.execute("INSERT INTO repo_command (project_id, name, text, source_file, source_commit, code, reason, created_at)"
                 " VALUES (?,?,?,?,?,?,?,?)",
                 (project_id, name, text.encode("utf-8", "backslashreplace").decode("utf-8"),  # a lone surrogate
                  source_file, source_commit, error and error.code, error and error.message, now()))


def skipped(conn: sqlite3.Connection, project_id: str) -> list[dict[str, str]]:
    """Repository texts that cannot be a command: name, text, and why. A name that has a waiting proposal or an accepted
    command is left out; hosts the upgrade kept (`keep_hosts`) are no acceptance."""
    return [dict(r) for r in conn.execute(
        "SELECT name, text, code, reason FROM repo_command WHERE project_id = :p AND code IS NOT NULL AND name NOT IN"
        " (SELECT name FROM command_proposal WHERE project_id = :p AND state = 'pending'"
        " UNION SELECT name FROM project_command WHERE project_id = :p"
        " UNION SELECT key FROM project_setting WHERE project_id = :p AND set_by != 'migration') ORDER BY rowid", {"p": project_id})]


def accepted(conn: sqlite3.Connection, project_id: str) -> list[dict]:
    """The operator's commands (`argv`) and settings (`value`); the other key is None. `dropped`: the repository no
    longer has it, and it stays in force until removed. A command typed in the page was never in the repository: its
    adoption (reason FOUND, no source file) says so, and nothing about it is dropped."""
    rows = conn.execute("SELECT c.name, c.argv, c.value, c.set_by, c.set_at, r.name IS NULL AS gone,"
                        " p.reason AS adopted_reason, p.source_file AS adopted_from FROM"
                        " (SELECT project_id, name, argv, NULL AS value, set_by, set_at FROM project_command UNION ALL"
                        " SELECT project_id, key, NULL, value, set_by, set_at FROM project_setting) c"
                        " LEFT JOIN repo_command r ON r.project_id = c.project_id AND r.name = c.name"
                        " LEFT JOIN command_proposal p ON p.id = (SELECT MAX(id) FROM command_proposal cp"
                        " WHERE cp.project_id = c.project_id AND cp.name = c.name AND cp.state = 'adopted')"
                        " WHERE c.project_id = ? ORDER BY c.value IS NOT NULL, c.name", (project_id,)).fetchall()
    line = _unasked_line(conn, project_id)
    unasked = bool(line and _allowed_unasked(conn, project_id))
    test = {"unasked": unasked, "offer": None if unasked or _declined(conn, project_id) else line}
    return [{**(test if r["name"] == "test" else {}), "name": r["name"], "argv": r["argv"] and json.loads(r["argv"]),
             "value": None if r["value"] is None else json.loads(r["value"]), "set_by": r["set_by"], "set_at": r["set_at"],
             "dropped": bool(r["gone"]) and not (r["adopted_reason"] == FOUND and r["adopted_from"] is None)}
            for r in rows]


_PLAIN_WORD = re.compile(r"[A-Za-z0-9_.,:/@%+=-]+\Z")  # a shell reads such a word as it is written


def plain_line(argv: list[str]) -> str | None:
    """The line a shell reads as exactly these words, or None when there is none."""
    plain = argv and "=" not in argv[0] and all(_PLAIN_WORD.match(a) for a in argv)
    return " ".join(argv) if plain else None


def _unasked_line(conn: sqlite3.Connection, project_id: str) -> str | None:
    """The accepted test command as a line that could run without a card: the repository still says the same."""
    line = plain_line(get(conn, project_id, "test") or [])
    repo = conn.execute("SELECT text, code FROM repo_command WHERE project_id = ? AND name = 'test'",
                        (project_id,)).fetchone()
    return line if line and repo and not repo["code"] and repo["text"].strip() == line else None


def _allowed_unasked(conn: sqlite3.Connection, project_id: str) -> dict | None:
    """A person accepted this command knowing that builders run it without asking. The newest answer of a person
    decides, and one that does not say yes (every accept before the sentence) means no. Returns that yes: only one
    with `flags` was given to the sentence that names the verbosity flags."""
    accept = conn.execute("SELECT actor_type, detail FROM audit_event WHERE project_id = ? AND object_id = 'test'"
                          " AND action IN ('command.adopted', 'command.set', 'command.unasked',"
                          " 'command.asking', 'command.ask_each_time') ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()
    if not accept or accept["actor_type"] != "human":
        return None
    detail = json.loads(accept["detail"])
    yes = detail.get("unasked") is True and detail.get("argv") == get(conn, project_id, "test")
    return detail if yes else None


# They only change how much a test run prints.
_VERBOSITY = frozenset({"-q", "-qq", "--quiet", "-v", "-vv", "--verbose"})


def runs_unasked(conn: sqlite3.Connection, project_id: str, command: str) -> str | None:
    """The accepted line when an agent may run this shell command without a card: that line, alone or with verbosity
    flags after it when the yes covers them. Only blanks, tabs and newlines are trimmed, which a shell ignores too: any other character is part
    of a word."""
    line = _unasked_line(conn, project_id)
    text = command.strip(" \t\n")
    if not line or text != line and not (
            text.startswith(line + " ") and all(w in _VERBOSITY for w in text[len(line) + 1:].split(" "))):
        return None
    yes = _allowed_unasked(conn, project_id)
    return line if yes and (text == line or yes.get("flags") is True) else None


def _declined(conn: sqlite3.Connection, project_id: str) -> bool:
    """A person was offered to let this command run unasked and said to keep asking: it is not offered again."""
    last = conn.execute("SELECT action FROM audit_event WHERE project_id = ? AND object_id = 'test' AND action"
                        " IN ('command.adopted', 'command.set', 'command.unasked', 'command.asking', 'command.ask_each_time')"
                        " ORDER BY id DESC LIMIT 1",
                        (project_id,)).fetchone()
    return bool(last) and last["action"] == "command.asking"


def keep_asking(conn: sqlite3.Connection, project_id: str, line: str, by: str) -> None:
    """A person wants to go on being asked about this command: the offer goes away until the command is accepted anew."""
    by = _actor(by)
    _lock(conn)
    if line != _unasked_line(conn, project_id):
        raise CommandError("PROPOSAL_CHANGED", "the test command changed since it was shown",
                           "reload the project commands and review it")
    audit.record(conn, project_id, "command.asking", "command", "test",
                 {"name": "test", "argv": get(conn, project_id, "test")}, actor_type="human", actor_id=by)


def ask_each_time(conn: sqlite3.Connection, project_id: str, by: str) -> None:
    """A person takes the yes back: the command stays accepted and builders are asked again, from their next call. It
    only makes things stricter, so it needs no line to compare; the offer is shown again."""
    by = _actor(by)
    _lock(conn)
    argv = get(conn, project_id, "test")
    if argv is None:
        raise CommandError("NOT_ACCEPTED", "no accepted command has this name", "reload the project commands")
    audit.record(conn, project_id, "command.ask_each_time", "command", "test", {"name": "test", "argv": argv},
                 actor_type="human", actor_id=by)


def allow_unasked(conn: sqlite3.Connection, project_id: str, line: str, by: str) -> None:
    """A person lets builders run the accepted test command without asking: `line` is the one they were shown."""
    by = _actor(by)
    _lock(conn)
    if line != _unasked_line(conn, project_id):
        raise CommandError("PROPOSAL_CHANGED", "the test command changed since it was shown",
                           "reload the project commands and review it")
    audit.record(conn, project_id, "command.unasked", "command", "test",
                 {"name": "test", "argv": get(conn, project_id, "test"), "unasked": True, "flags": True},
                 actor_type="human",
                 actor_id=by)


def _label(name: str) -> str:
    if name in SETTINGS:
        return {"sandbox_hosts": "list of allowed hosts", "seat_owner": "seat owner"}[name]
    return f"eval command of the role {name[5:]}" if name.startswith("eval:") else f"{name.replace('_', ' ')} command"


def unread(name: str) -> str:
    """The words for a command that is in the repository file and that no sync has read yet."""
    return (f"moshpit has not read the {_label(name)} from the repository yet. Sync the project, then accept it under"
            f" {WHERE}.")


def waiting(conn: sqlite3.Connection, project_id: str, name: str) -> str | None:
    """Why this command cannot run yet (or the setting is not in force), in words for the operator: the repository has
    one and none is accepted. None when one is accepted, or when there is none at all."""
    if _in_force(conn, project_id, name) is not None:
        return None
    row = conn.execute("SELECT code, reason, source_file FROM repo_command WHERE project_id = ? AND name = ?",
                       (project_id, name)).fetchone()
    offer_ = next((p for p in pending(conn, project_id) if p["name"] == name), None)
    if row and row["source_file"] in LOCK_FILES:
        return None
    if offer_ and offer_["reason"] == ARCHITECT:
        return f"The {_label(name)} the architect named is not accepted yet. Accept it under {WHERE}."
    if offer_ and offer_["reason"] == FOUND:
        return f"The {_label(name)} moshpit found is not accepted yet. Accept it under {WHERE}."
    if offer_ or (row and row["code"] is None):
        return f"The {_label(name)} from the repository is not accepted yet. Accept it under {WHERE}."
    if row:
        return (f"The {_label(name)} from the repository cannot be used: {row['reason']}. Change it in"
                f" {row['source_file']}, then accept it under {WHERE}.")
    return None


def runnable(conn: sqlite3.Connection, project_id: str, name: str) -> list[str] | None:
    """The accepted command, or None when the project has none. The one way a project command reaches the runner; one
    with `VALUES` still goes through `substitute` for them. Refuses a command that is not accepted yet, and one that
    needs a value it does not get."""
    argv = get(conn, project_id, name)
    if argv is None:
        why = waiting(conn, project_id, name)
        if why:
            raise CommandError("COMMAND_NOT_ACCEPTED", why)
        return None
    try:
        substitute(argv, dict.fromkeys(VALUES.get(name, ()), "x"))
        return argv
    except CommandError as e:
        raise CommandError("COMMAND_UNUSABLE", f"The {_label(name)} cannot run: {e.message}. Change it in the repository,"
                           f" then accept the new one under {WHERE}.", e.hint)


def refusal(conn: sqlite3.Connection, project_id: str, name: str) -> str | None:
    """What `runnable` says when it refuses this command, else None."""
    try:
        runnable(conn, project_id, name)
    except CommandError as e:
        return e.message
    return None


def _problem(conn: sqlite3.Connection, name: str, value: list[str] | str) -> str | None:
    """Why a valid offer cannot be accepted now. A run for an owner with no user would use the login of the server."""
    if name != "seat_owner" or conn.execute("SELECT 1 FROM user WHERE id = ?", (value,)).fetchone():
        return None
    if value == "default" and not conn.execute("SELECT 1 FROM user").fetchone():
        return None
    return "There is no user with this id. Correct seat_owner in .moshpit/project.yaml, then sync the project."


def pending(conn: sqlite3.Connection, project_id: str) -> list[dict]:
    """The proposals waiting for the operator, one per command name. `argv` is what adopt would store, and `shell`
    says it is ["sh", "-c", text] because the text uses shell syntax. A setting has `value` instead, and `current`: the
    value in force until the operator decides, or None. `problem` says why it cannot be accepted, or is None."""
    rows = conn.execute("SELECT * FROM command_proposal WHERE project_id = ? AND state = 'pending' ORDER BY name",
                        (project_id,)).fetchall()
    return [{"name": r["name"], "text": r["text"], "sha256": r["sha256"],
             **({"may_unask": True} if r["name"] == "test"
                and plain_line(_adoptable(r["text"], r["argv"])) == r["text"].strip() else {}),
             **({"argv": None, "shell": False, "value": json.loads(r["text"]),
                 "current": setting(conn, project_id, r["name"])} if r["name"] in SETTINGS else
                {"argv": _adoptable(r["text"], r["argv"]), "shell": r["argv"] is None, "value": None, "current": None}),
             "problem": _problem(conn, r["name"], json.loads(r["text"])) if r["name"] in SETTINGS else None,
             "source_file": r["source_file"], "source_commit": r["source_commit"],
             "reason": r["reason"], "created_at": r["created_at"]} for r in rows]


def adopt(conn: sqlite3.Connection, project_id: str, name: str, sha256: str, by: str,
          unasked: bool = False) -> list[str] | str:
    """Copy the pending proposal into the store, only if `sha256` is that proposal's. Returns the stored argv or value."""
    _check_known(name)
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
    argv = (check_setting(name, current["text"]) if name in SETTINGS else
            check_argv(_adoptable(current["text"], current["argv"])))
    if problem := _problem(conn, name, argv):
        raise CommandError("UNKNOWN_USER", problem)
    moved = conn.execute("UPDATE command_proposal SET state = 'adopted', updated_at = ? WHERE id = ? AND state = 'pending'",
                         (now(), current["id"])).rowcount
    if moved != 1:  # unreachable under the write lock; fail closed if a caller held a stale read
        raise CommandError("PROPOSAL_CHANGED", "the proposal changed since it was shown",
                           "reload the project commands and review the new text")
    previous = _store(conn, project_id, name, argv, by)
    audit.record(conn, project_id, f"{kind(name)}.adopted", kind(name), name,
                 {"name": name, "sha256": sha256, **_detail(name, argv), "previous": previous,
                  **({"unasked": True, "flags": True} if unasked and name == "test" else {})}, actor_type="human", actor_id=by)
    return argv


def remove(conn: sqlite3.Connection, project_id: str, name: str, by: str) -> None:
    """The operator takes an accepted command or setting back. When the repository still offers one, it waits for the operator
    again, so the command stays required."""
    by = _actor(by)
    _lock(conn)
    argv = _in_force(conn, project_id, name)
    if argv is None:
        raise CommandError("NOT_ACCEPTED", "no accepted command has this name", "reload the project commands")
    conn.execute("DELETE FROM project_setting WHERE project_id = ? AND key = ?" if name in SETTINGS else
                 "DELETE FROM project_command WHERE project_id = ? AND name = ?", (project_id, name))
    audit.record(conn, project_id, f"{kind(name)}.removed", kind(name), name, {"name": name, **_detail(name, argv)},
                 actor_type="human", actor_id=by)
    row = conn.execute("SELECT * FROM repo_command WHERE project_id = ? AND name = ? AND code IS NULL",
                       (project_id, name)).fetchone()
    if row:
        from moshpit.sync import PROJECT_FILE  # sync imports this module, so it is imported here
        adopted = conn.execute("SELECT reason FROM command_proposal WHERE project_id = ? AND name = ? AND state ="
                               " 'adopted' ORDER BY id DESC LIMIT 1", (project_id, name)).fetchone()
        # what the person accepted decides how it is offered again: a found command comes back as found, and the page
        # shows its typed field beside it; anything else keeps its reason. The row's own source file has the last word:
        # a project.yaml line was not found in test files, so it never comes back as found either
        reason = (FOUND if adopted is not None and adopted["reason"] == FOUND and row["source_file"] != PROJECT_FILE
                  else SUGGESTED if row["source_file"] in LOCK_FILES else "from the repository")
        propose(conn, project_id, name, row["text"], row["source_file"], row["source_commit"], reason,
                actor_type="human", actor_id=by)
