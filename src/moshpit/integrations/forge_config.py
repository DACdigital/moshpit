"""The `forge` section of integrations.yaml and the forge mode it decides.

Modes (the table in the forge spec): section absent -> off; present and valid but not approved -> off, with the
owner message; present and invalid -> off, with the problem; present, valid and approved -> on.

The token is never read into the config: `ForgeConfig.token()` reads the env var named by `token_env` when a call
needs it, so no repr, audit row or error text can hold it. A reason names the env var, never its value."""

import datetime
import json
import os
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass

from moshpit import audit
from moshpit.integrations import config
from moshpit.privacy import FORGE_ENV_PREFIX

KINDS = ("github", "gitlab")
TOKEN_PREFIX = FORGE_ENV_PREFIX
_ENV_NAME = re.compile(r"MOSHPIT_FORGE_[A-Z0-9_]+")  # used with fullmatch: ^MOSHPIT_FORGE_[A-Z0-9_]+$
NOT_APPROVED = "Not merged through the forge: the project owner has not approved forge mode."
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


@dataclass(frozen=True)
class ForgeConfig:
    kind: str
    host: str
    token_env: str
    owner_repo: str
    approved_by: str
    approved_at: str

    def token(self, environ: Mapping[str, str] | None = None) -> str:
        """The API token, read now. Raises KeyError when the variable is gone and ValueError when it is empty."""
        value = (environ if environ is not None else os.environ)[self.token_env].strip()
        if not value:
            raise ValueError(f"{self.token_env} is empty")
        return value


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


def _check(section, push, environ: Mapping[str, str]) -> tuple[ForgeConfig | None, bool, str | None]:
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
    host = str(section.get("host") or "").strip().lower()
    if host != parts[0]:
        return None, False, f"{where}.host must equal the host in push.remote"
    if kind == "github" and host != "github.com":
        return None, False, f"{where}.kind github supports only github.com until GitHub Enterprise is supported"
    env_name = str(section.get("token_env") or "").strip()
    if not _ENV_NAME.fullmatch(env_name):
        return None, False, f"{where}.token_env must name a {TOKEN_PREFIX}* variable (A-Z, 0-9 and _ only)"
    if not (environ.get(env_name) or "").strip():
        return None, False, f"{where}.token_env {env_name} is not set or is empty"
    approval = section.get("approved")
    by = at = ""
    if approval is not None:
        if not isinstance(approval, dict):
            return None, False, f"{where}.approved must be a mapping with by and at"
        by = str(approval.get("by") or "").strip()
        if not by:
            return None, False, f"{where}.approved.by must not be empty"
        at = _date(approval.get("at")) or ""
        if not at:
            return None, False, f"{where}.approved.at must be a date such as 2026-12-18"
    cfg = ForgeConfig(kind, host, env_name, parts[1], by, at)
    return cfg, approval is not None, None


def forge_mode(conn: sqlite3.Connection, project: dict, environ: Mapping[str, str] | None = None) -> ForgeMode:
    """The project's forge mode. Never raises: a file that cannot be read makes the section invalid."""
    env = environ if environ is not None else os.environ
    pid = project["id"]
    data_dir = config.data_dir_of(conn)
    try:
        proj = config.project_strict(data_dir, pid)
    except config.ConfigError as e:
        return ForgeMode(False, "invalid", str(e))
    section = proj.get("forge") if proj else None
    if proj is None or section is None:
        return ForgeMode(False, "absent", "No forge section: tasks are merged locally.")
    cfg, approved, problem = _check(section, proj.get("push"), env)
    if problem or cfg is None:
        return ForgeMode(False, "invalid", problem or "forge section is invalid")
    if not approved:
        return ForgeMode(False, "not_approved", NOT_APPROVED, cfg)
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
