"""User-level moshpit config, outside any repo: `$MOSHPIT_CONFIG`, else `~/.moshpit/config.yaml`.

    hygiene:
      no_ai_attribution: true
    sandbox:
      read_paths: [/home/me/.pyenv]

A missing file means defaults (every optional rule off). A broken one does too, except for `fs.roots` and
`sandbox.read_paths`, which refuse.
"""

import math
import os
from pathlib import Path

import yaml

from moshpit.safe_read import FileMissing, read_text_safe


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


class ConfigError(Exception):
    """A config value that is present but wrong. The message names the key."""


def _strict_section(name: str, key: str, bad: str, file: Path | None = None) -> dict:
    """The mapping `name` of the config, {} when it or the file is not there. A file or section that is there but
    cannot be used raises ConfigError, which starts with `bad`. `file` is read in place of path()."""
    try:
        data = yaml.safe_load(read_text_safe(file or path(), follow_symlinks=True))
    except FileMissing:
        return {}
    except (OSError, ValueError, yaml.YAMLError, RecursionError) as e:  # ValueError: not UTF-8, too large, not a file
        raise ConfigError(f"{bad}: the config file cannot be read or parsed ({type(e).__name__})") from None
    if data is not None and not isinstance(data, dict):
        raise ConfigError(f"{bad}: the config file is not a mapping")
    section = data.get(name) if isinstance(data, dict) else None
    if section is not None and not isinstance(section, dict):
        raise ConfigError(f"{bad}: `{name}` must be a mapping (it has `{key}`), not a {type(section).__name__}")
    return section or {}


PATTERN_CHARS = frozenset("*?[]{}")  # the CLI sandbox takes a path as a pattern: `t*ls` would open its neighbours


def sandbox_read_paths(file: Path | None = None) -> list[str]:
    """Folders and files outside the project that agent Bash may also read (`sandbox.read_paths`), for tools that
    moshpit does not know. No key means none; a wrong value raises ConfigError. What an entry may open is checked at the
    run start (sandbox.operator_read_paths). `file` is the checked real path of the config (default: path())."""
    bad = f"sandbox.read_paths in {path().name} is invalid"
    section = _strict_section("sandbox", "read_paths", bad, file)
    paths = section.get("read_paths", [])
    if not isinstance(paths, list):
        raise ConfigError(f"{bad}: it must be a list of absolute paths")
    for i, p in enumerate(paths, 1):
        if not isinstance(p, str) or not os.path.isabs(p) or not os.path.exists(p) or PATTERN_CHARS & set(p):
            raise ConfigError(f"{bad}: entry {i} must be the absolute path of an existing folder or file, without "
                              "any of * ? [ ] { }")
    return paths


def fs_roots() -> list[str]:
    """Folders a project may live under (`fs.roots`).

    No file, or no `fs.roots` key, means the home folder. A value that is there but wrong (not a list, an empty
    list, a relative or missing folder, a file that cannot be read or parsed) raises ConfigError: a bad guard
    config must never widen access, so there is no fallback to home.
    """
    bad = f"fs.roots in {path().name} is invalid"
    fs = _strict_section("fs", "roots", bad)
    if "roots" not in fs:  # no file, no `fs`, `fs:` and `fs: {}` all mean the home folder
        return [str(Path.home())]
    roots = fs["roots"]
    if not isinstance(roots, list) or not roots:
        raise ConfigError(f"{bad}: it must be a non-empty list of absolute folders")
    for r in roots:
        if not isinstance(r, str) or not os.path.isabs(r):
            raise ConfigError(f"{bad}: every entry must be an absolute folder path")
        if not os.path.isdir(r):
            raise ConfigError(f"{bad}: {r} is not an existing folder")
    return list(roots)


DIALOG_TIMEOUT_DEFAULT_S = 120.0
DIALOG_TIMEOUT_MAX_S = 600.0


def fs_dialog_timeout() -> float:
    """Seconds the folder dialog may stay open (`fs.dialog_timeout_s`, default 120, at most 600).

    No key means the default. A value that is there but not a finite number above 0 and up to the cap (a string, a
    bool, null, zero, a negative, .inf, .nan, too large) raises ConfigError: no silent fallback, no overflow later.
    """
    fs = _fs()
    if "dialog_timeout_s" not in fs:
        return DIALOG_TIMEOUT_DEFAULT_S
    v = fs["dialog_timeout_s"]
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 < v <= DIALOG_TIMEOUT_MAX_S:
        raise ConfigError(f"fs.dialog_timeout_s in {path().name} is invalid: it must be a number of seconds above 0 "
                          f"and up to {int(DIALOG_TIMEOUT_MAX_S)}")
    return float(v)


def no_ai_attribution() -> bool:
    hygiene = load().get("hygiene")
    return isinstance(hygiene, dict) and hygiene.get("no_ai_attribution") is True
