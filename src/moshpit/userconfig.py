"""User-level moshpit config, outside any repo: `$MOSHPIT_CONFIG`, else `~/.moshpit/config.yaml`.

    hygiene:
      no_ai_attribution: true

A missing or broken file means defaults (every optional rule off).
"""

import os
from pathlib import Path

import yaml

from moshpit.safe_read import read_text_safe


def path() -> Path:
    env = os.environ.get("MOSHPIT_CONFIG")
    return Path(env).expanduser() if env else Path.home() / ".moshpit" / "config.yaml"


def load() -> dict:
    try:
        data = yaml.safe_load(read_text_safe(path(), follow_symlinks=True))  # the operator's own file, often a link
    except (OSError, ValueError, yaml.YAMLError):  # ValueError: not UTF-8
        return {}
    return data if isinstance(data, dict) else {}


def _fs() -> dict:
    fs = load().get("fs")
    return fs if isinstance(fs, dict) else {}


def fs_roots() -> list[str]:
    """Folders a project may live under (`fs.roots`); the home folder when not set or not a list of strings."""
    roots = _fs().get("roots")
    if isinstance(roots, list) and roots and all(isinstance(r, str) and os.path.isabs(r) for r in roots):
        return list(roots)
    return [str(Path.home())]


def fs_dialog_timeout() -> float:
    """Seconds the folder dialog may stay open (`fs.dialog_timeout_s`, default 120)."""
    v = _fs().get("dialog_timeout_s")
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 120.0


def no_ai_attribution() -> bool:
    hygiene = load().get("hygiene")
    return isinstance(hygiene, dict) and hygiene.get("no_ai_attribution") is True
