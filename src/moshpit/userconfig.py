"""User-level moshpit config, outside any repo (MOSH-88): `$MOSHPIT_CONFIG`, else `~/.moshpit/config.yaml`.

    hygiene:
      no_ai_attribution: true

A missing or broken file means defaults (every optional rule off).
"""

import os
from pathlib import Path

import yaml


def path() -> Path:
    env = os.environ.get("MOSHPIT_CONFIG")
    return Path(env).expanduser() if env else Path.home() / ".moshpit" / "config.yaml"


def load() -> dict:
    try:
        data = yaml.safe_load(path().read_text())
    except (OSError, ValueError, yaml.YAMLError):  # ValueError: not UTF-8
        return {}
    return data if isinstance(data, dict) else {}


def no_ai_attribution() -> bool:
    hygiene = load().get("hygiene")
    return isinstance(hygiene, dict) and hygiene.get("no_ai_attribution") is True
