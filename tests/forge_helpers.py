"""Shared helper: a forge token file the way the spec lays it out (<data dir>/forge/<name>.token, mode 0600)."""

import os
from pathlib import Path

from moshpit.integrations import forge, gitlab

SCOPE: dict = {}  # set per test by the autouse fixture in conftest: {"data_dir": <tmp>}


def scoped_github(runner=forge.default_runner, cwd=None):
    """A GitHub host for acme/repo with a FAKE token and a data dir inside the test's tmp dir. `cwd` is the clone
    that finding paths are shown relative to; no tool ever runs in it."""
    return forge.GitHub(runner, cwd, repo="acme/repo", token="FAKE-forge-token", data_dir=SCOPE["data_dir"])


def scoped_gitlab(runner=forge.default_runner, cwd=None):
    return gitlab.GitLab(runner, cwd, repo="acme/repo", host="gitlab.com", token="FAKE-forge-token",
                         data_dir=SCOPE["data_dir"])


def write_token(data_dir: Path | str, name: str = "acme", value: str = "FAKE-forge-token", mode: int = 0o600) -> Path:
    d = Path(data_dir) / "forge"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    d.chmod(0o700)
    p = d / f"{name}.token"
    if p.is_symlink() or p.exists():
        p.unlink()
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value)
    os.chmod(p, mode)
    return p
