"""Read <data dir>/integrations.yaml. It lives outside the project repos on purpose: agents can change
repo files through merged work, so they must not be able to change where code is pushed.

The file is read at use time, so a change needs no restart. A missing file, project or key means the
feature is off, except review_posting, which is on unless switched off (see review_posting_enabled),
and push.task_branches, which is on in autonomous mode once push.remote and push.key are set (see task_push)."""

import sqlite3
from pathlib import Path

import yaml

from moshpit.safe_read import ReadError, read_text_safe

FILE = "integrations.yaml"


def data_dir_of(conn: sqlite3.Connection) -> Path | None:
    """The folder of the database file behind `conn` (the moshpit data dir)."""
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            return Path(row[2]).parent
    return None


class ConfigError(ValueError):
    """`message` is the text moshpit raised it with."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _reason(e: Exception) -> str:
    """The exception type and a short reason. Never the path or a snippet of the file: the text reaches API
    replies, the audit log and pushed events."""
    name = type(e).__name__
    if isinstance(e, yaml.YAMLError):
        mark = getattr(e, "problem_mark", None)
        problem = getattr(e, "problem", None) or "invalid YAML"
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        return f"{name}: {problem}{where}"
    if isinstance(e, UnicodeDecodeError):
        return f"{name}: {e.reason}"
    if isinstance(e, OSError):
        return f"{name}: {e.strerror or 'cannot be read'}"
    return name


def _read(data_dir: Path | str | None) -> tuple[bool, object]:
    """(found, parsed document). A missing file is (False, None). A file that cannot be read, decoded or parsed
    raises ConfigError naming the file, so no caller sees a bare UnicodeDecodeError, OSError or YAMLError."""
    if not data_dir:
        return False, None
    path = Path(data_dir) / FILE
    try:
        text = read_text_safe(path, default=None, follow_symlinks=True)  # the operator's own file, often a link
    except ReadError as e:  # unreadable or not UTF-8: do not guess what the file meant
        raise ConfigError(str(e)) from None
    if text is None:
        return False, None
    try:
        return True, yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"{FILE} cannot be read: {_reason(e)}") from e


def load(data_dir: Path | str | None) -> dict:
    """The parsed file, {} when it is missing or not a mapping. Raises ConfigError when it cannot be read."""
    doc = _read(data_dir)[1]
    return doc if isinstance(doc, dict) else {}


def project_strict(data_dir: Path | str | None, project_id: str) -> dict | None:
    """The project's entry, None when the file, the entry or its content is missing. Unlike `load`, a file that
    exists with the wrong shape (not a mapping, or a project entry that is not a mapping) raises ConfigError."""
    found, doc = _read(data_dir)
    if not found or doc is None:
        return None
    if not isinstance(doc, dict):
        raise ConfigError(f"{FILE} must be a mapping of project ids, not a {type(doc).__name__}")
    proj = doc.get(project_id)
    if proj is not None and not isinstance(proj, dict):
        raise ConfigError(f"{FILE}: {project_id} must be a mapping, not a {type(proj).__name__}")
    return proj


def review_posting_enabled(data_dir: Path | str | None, project_id: str) -> bool:
    """Whether review rounds are posted on the project's pull requests: `review_posting: {enabled: true|false}`.
    Unlike the other sections this one is ON when the file, the project or the section is missing, so a
    project switches it off on purpose. It does not depend on the git host. Raises ConfigError for a value
    that is not a mapping with a boolean `enabled`."""
    found, doc = _read(data_dir)  # unreadable or unparsable raises: an unknown file must not turn posting on
    if not found:
        return True
    proj = doc.get(project_id) if isinstance(doc, dict) else None
    if not isinstance(proj, dict) or proj.get("review_posting") is None:  # a null section counts as missing
        return True
    val = proj["review_posting"]
    where = f"{FILE}: {project_id}.review_posting"
    if not isinstance(val, dict):
        raise ConfigError(f"{where} must be a mapping such as {{enabled: false}}, not {type(val).__name__}")
    unknown = sorted(str(k) for k in val if k != "enabled")
    if unknown:
        raise ConfigError(f"{where} has unknown keys: {', '.join(unknown)} (only 'enabled' is allowed)")
    enabled = val.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{where}.enabled must be true or false, not {enabled!r}")
    return enabled


def section(data_dir: Path | str | None, project_id: str, key: str) -> dict | None:
    """One project's section, None when it is missing or empty. Raises ConfigError when the file cannot be read."""
    proj = load(data_dir).get(project_id)
    val = proj.get(key) if isinstance(proj, dict) else None
    return val if isinstance(val, dict) and val else None
