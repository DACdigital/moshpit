"""Read <data dir>/integrations.yaml. It lives outside the project repos on purpose: agents can change
repo files through merged work, so they must not be able to change where code is pushed.

The file is read at use time, so a change needs no restart. A missing file, project or key means the
feature is off, except review_posting, which is on unless switched off (see review_posting_enabled)."""

import sqlite3
from pathlib import Path

import yaml

FILE = "integrations.yaml"


def data_dir_of(conn: sqlite3.Connection) -> Path | None:
    """The folder of the database file behind `conn` (the moshpit data dir)."""
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            return Path(row[2]).parent
    return None


def load(data_dir: Path | str | None) -> dict:
    if not data_dir:
        return {}
    path = Path(data_dir) / FILE
    try:
        doc = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError):
        return {}
    return doc if isinstance(doc, dict) else {}


class ConfigError(ValueError):
    pass


def review_posting_enabled(data_dir: Path | str | None, project_id: str) -> bool:
    """Whether review rounds are posted on the project's pull requests: `review_posting: {enabled: true|false}`.
    Unlike the other sections this one is ON when the file, the project or the section is missing, so a
    project switches it off on purpose. It does not depend on the git host. Raises ConfigError for a value
    that is not a mapping with a boolean `enabled`."""
    if not data_dir:
        return True
    path = Path(data_dir) / FILE
    if not path.exists():
        return True
    try:
        doc = yaml.safe_load(path.read_text())
    except Exception as e:  # unreadable or unparsable: do not guess, an unknown file must not turn posting on
        raise ConfigError(f"{FILE} cannot be read: {type(e).__name__}: {e}") from e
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
    proj = load(data_dir).get(project_id)
    val = proj.get(key) if isinstance(proj, dict) else None
    return val if isinstance(val, dict) and val else None
