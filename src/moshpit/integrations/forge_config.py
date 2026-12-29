"""The `forge` section of integrations.yaml and the forge mode it decides.

Modes (the table in the forge spec): section absent -> off; present and valid but not approved -> off, with the
owner message; present and invalid -> off, with the problem; present, valid and approved -> on.

The token lives in a file, `<data dir>/forge/<name>.token`, never in a process environment. It is never read into the
config: `ForgeConfig.token()` opens the file when a call needs it, so no repr, audit row or error text can hold it.
A refusal reason says what is wrong with the file, never where it is and never what it holds."""

import datetime
import errno
import json
import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path

from moshpit import audit, startup
from moshpit.integrations import config

KINDS = ("github", "gitlab")
_TOKEN_NAME = re.compile(r"[a-z0-9_-]{1,64}")  # used with fullmatch
# used with fullmatch. A part never starts with a dot: "." and ".." would climb out of repos/{owner}/{repo} in an API path.
_OWNER_REPO = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*")
NOT_APPROVED = "Forge mode is off: the forge section needs approved: {by, at} in integrations.yaml. Tasks are merged locally."
ACTION = "forge config"

_SCP = re.compile(r"^(?:[^@/\s]+@)?([^:/\s]+):(?!//)(.+)$")  # git@host:owner/repo.git
_URL = re.compile(r"^(?:https?|ssh|git)://(?:[^@/]+@)?([^/:]+)(?::\d+)?[/:](.+)$", re.I)


def split_remote(remote: str) -> tuple[str, str] | None:
    """(host, owner/repo) of a git remote URL, or None when its shape is not known."""
    s = (remote or "").strip()
    m = _URL.match(s) or _SCP.match(s)
    if not m:
        return None
    path = m.group(2).strip("/").removesuffix(".git")
    return m.group(1).lower(), path


class TokenFileError(ValueError):
    """The token file is refused. The text is short and carries no path and no token."""


def token_dir(data_dir: Path | str) -> Path:
    return Path(data_dir) / "forge"


def read_token_file(data_dir: Path | str | None, name: str, *, read: bool = True) -> str:
    """Open `<data dir>/forge/<name>.token` and check it; return its stripped content ("" when read is False).

    Refused, with TokenFileError: a bad name, a symlink (O_NOFOLLOW), anything but a regular file, a file of another
    user, a group or other permission bit, and an empty file. The checks run on the open descriptor, so a file
    swapped between the check and the read cannot get past them."""
    if data_dir is None:
        raise TokenFileError("there is no data directory for the token file")
    if not _TOKEN_NAME.fullmatch(name):
        raise TokenFileError("the token name must be 1 to 64 characters of a-z, 0-9, _ and -")
    dir_fd = _open_token_dir(data_dir)
    try:
        try:
            # O_NONBLOCK: a FIFO in its place must not hang the open; it is refused below as not a regular file.
            fd = os.open(f"{name}.token", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=dir_fd)
        except FileNotFoundError:
            raise TokenFileError("the token file is missing") from None
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise TokenFileError("the token file is a symlink") from None
            raise TokenFileError("the token file cannot be opened") from None
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise TokenFileError("the token file is not a regular file")
        if st.st_uid != os.getuid():
            raise TokenFileError("the token file is not owned by the moshpit user")
        if st.st_mode & 0o077:
            raise TokenFileError("the token file mode must be 0600: no group or other permission")
        if st.st_nlink > 1:
            raise TokenFileError("the token file has another hard link")
        if st.st_size == 0:
            raise TokenFileError("the token file is empty")
        if st.st_size > TOKEN_MAX_BYTES:
            raise TokenFileError("the token file is larger than 64 KiB")
        if not read:
            return ""
        with os.fdopen(os.dup(fd), "rb", closefd=True) as f:
            raw = f.read(TOKEN_MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > TOKEN_MAX_BYTES:  # grew between the fstat and the read
        raise TokenFileError("the token file is larger than 64 KiB")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise TokenFileError("the token file is not UTF-8 text") from None
    value = text.removesuffix("\n").removesuffix("\r").strip(" \t")
    if "\n" in value or "\r" in value:
        raise TokenFileError("the token file has more than one line")
    if "\x00" in value:
        raise TokenFileError("the token file has a NUL byte")
    if not value:
        raise TokenFileError("the token file is empty")
    return value


TOKEN_MAX_BYTES = 65_536


def _open_token_dir(data_dir: Path | str) -> int:
    """Open `<data dir>/forge` as a directory that is not a symlink, and check its owner and mode on the descriptor:
    the moshpit user, 0700. The data dir itself is the operator's own path and may be reached through a link."""
    try:
        dir_fd = os.open(token_dir(data_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        raise TokenFileError("the token file is missing") from None
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise TokenFileError("the token directory is a symlink") from None
        if e.errno == errno.ENOTDIR:
            raise TokenFileError("the token directory is not a directory") from None
        raise TokenFileError("the token directory cannot be opened") from None
    try:
        st = os.fstat(dir_fd)
        if st.st_uid != os.getuid():
            raise TokenFileError("the token directory is not owned by the moshpit user")
        if st.st_mode & 0o077:
            raise TokenFileError("the token directory mode must be 0700: no group or other permission")
    except BaseException:
        os.close(dir_fd)
        raise
    return dir_fd


@dataclass(frozen=True)
class ForgeConfig:
    kind: str
    host: str
    token_name: str
    owner_repo: str
    approved_by: str
    approved_at: str
    data_dir: Path | None = None
    no_checks: bool = False  # a person signed that this repository has no checks; a merge then does not wait for one

    def token(self) -> str:
        """The API token, read from its file now. Raises TokenFileError (a ValueError) when the file is refused."""
        return read_token_file(self.data_dir, self.token_name)


@dataclass(frozen=True)
class ForgeMode:
    on: bool
    code: str  # absent | not_approved | invalid | on
    reason: str
    config: ForgeConfig | None = None


def _date(value) -> str | None:
    if isinstance(value, datetime.datetime):
        return value.date().isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, str):
        try:
            return datetime.date.fromisoformat(value.strip()).isoformat()
        except ValueError:
            return None
    return None


def _signed(section: dict, key: str) -> tuple[tuple[str, str] | None, str | None]:
    """((by, at), problem) of a line a person signs, `key: {by, at}`; (None, None) when it is not there."""
    value = section.get(key)
    if value is None:
        return None, None
    if not isinstance(value, dict):
        return None, f"forge.{key} must be a mapping with by and at"
    by = str(value.get("by") or "").strip()
    if not by:
        return None, f"forge.{key}.by must not be empty"
    at = _date(value.get("at"))
    if not at:
        return None, f"forge.{key}.at must be a date such as 2026-12-18"
    return (by, at), None


def _check(section, push, data_dir: Path | None) -> tuple[ForgeConfig | None, bool, str | None]:
    """(config, approved, problem). A problem makes the section invalid."""
    where = "forge"
    if not isinstance(section, dict):
        return None, False, f"{where} must be a mapping, not {type(section).__name__}"
    kind = section.get("kind")
    if kind not in KINDS:
        return None, False, f"{where}.kind must be one of {', '.join(KINDS)}"
    remote = push.get("remote") if isinstance(push, dict) else None
    parts = split_remote(str(remote)) if remote else None
    if not parts:
        return None, False, f"{where} needs a push.remote whose host can be read"
    key = push.get("key") if isinstance(push, dict) else None
    if key and not Path(str(key)).expanduser().is_absolute():
        # ssh resolves a relative path against the directory of git, moshpit against its own: they differ.
        return None, False, "push.key must be an absolute path (or start with ~/)"
    host = str(section.get("host") or "").strip().lower()
    if host != parts[0]:
        return None, False, f"{where}.host must equal the host in push.remote"
    if kind == "github" and host != "github.com":
        return None, False, f"{where}.kind github supports only github.com until GitHub Enterprise is supported"
    if not _OWNER_REPO.fullmatch(parts[1]):
        return None, False, "the repository in push.remote must be owner/repo, each part of A-Z, a-z, 0-9, _, . and -"
    name = section.get("token")
    if name is None:
        return None, False, f"{where}.token is missing: the name of the token file"
    if not isinstance(name, str) or not _TOKEN_NAME.fullmatch(name):
        return None, False, f"{where}.token name must be 1 to 64 characters of a-z, 0-9, _ and -"
    try:
        read_token_file(data_dir, name, read=False)
    except TokenFileError as e:
        return None, False, f"{where}.token: {e}"
    approved, problem = _signed(section, "approved")
    if problem:
        return None, False, problem
    no_checks, problem = _signed(section, "no_checks")
    if problem:
        return None, False, problem
    by, at = approved or ("", "")
    cfg = ForgeConfig(kind, host, name, parts[1], by, at, Path(data_dir) if data_dir else None, no_checks is not None)
    return cfg, approved is not None, None


def forge_mode(conn: sqlite3.Connection, project: dict) -> ForgeMode:
    """The project's forge mode. Never raises: a file that cannot be read makes the section invalid."""
    pid = project["id"]
    data_dir = config.data_dir_of(conn)
    try:
        proj = config.project_strict(data_dir, pid)
    except config.ConfigError as e:
        return ForgeMode(False, "invalid", str(e))
    section = proj.get("forge") if proj else None
    if proj is None or section is None:
        return ForgeMode(False, "absent", "No forge section: tasks are merged locally.")
    cfg, approved, problem = _check(section, proj.get("push"), data_dir)
    if problem or cfg is None:
        return ForgeMode(False, "invalid", problem or "forge section is invalid")
    if not approved:
        return ForgeMode(False, "not_approved", NOT_APPROVED, cfg)
    # A GitHub token in the start environment keeps forge mode off even when the section is fixed at runtime: the
    # startup refusal only sees the sections as they were at start. Names only, never a value. The start
    # environment is read, never os.environ.
    names = sorted(n for n in startup.start_env_names() if n in startup.GITHUB_TOKEN_NAMES)
    if names:
        return ForgeMode(False, "invalid", f"{', '.join(names)} is set in moshpit's environment; unset it and restart")
    return ForgeMode(True, "on", "Forge mode is on.", cfg)


def note_state(conn: sqlite3.Connection, project: dict, mode: ForgeMode) -> bool:
    """One `forge config` audit row per change of state of an invalid section: when it becomes invalid, when the
    problem changes, and when it is fixed. The last row is the memory, so a restart writes nothing twice.
    Returns True when a row was written."""
    if conn.in_transaction:  # the row is committed here; never commit a transaction the caller left open
        return False
    pid = project["id"]
    last = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = ? ORDER BY id DESC LIMIT 1",
                        (pid, ACTION)).fetchone()
    prev = json.loads(last["detail"]) if last else {}
    was_bad = prev.get("outcome") == "refused"
    if mode.code == "invalid":
        if was_bad and prev.get("reason") == mode.reason[:300]:
            return False
        detail = {"task": None, "step": "config", "outcome": "refused", "reason": mode.reason[:300]}
    elif was_bad:
        why = "forge section removed" if mode.code == "absent" else "forge section is valid again"
        detail = {"task": None, "step": "config", "outcome": "ok", "reason": why}
    else:
        return False
    audit.record(conn, pid, ACTION, "project", pid, detail, actor_type="moshpit", actor_id="moshpit")
    conn.commit()
    return True
