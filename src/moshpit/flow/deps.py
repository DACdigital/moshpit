"""D-29: new dependencies. Agent Bash has no network; the PO approves a package and moshpit installs it.

Python only in v0: moshpit installs into <repo>/.venv with uv, outside the agent sandbox. The venv is not committed.
"""

import asyncio
import re
from pathlib import Path

from moshpit import sandbox

TIMEOUT_S = 600
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z.+!-]{0,49}$")
MIN_REASON = 15
DEP_FILES = ("pyproject.toml", "setup.py", "setup.cfg", "uv.toml", "uv.lock", "pylock.toml", "poetry.lock",
             "requirements.txt", "requirements-dev.txt", "Pipfile", "Pipfile.lock", "package.json",
             "package-lock.json", "pnpm-lock.yaml", "yarn.lock")


def check_request(package: str, version: str, reason: str, dev: bool) -> dict:
    package, version, reason = package.strip(), version.strip().lstrip("="), reason.strip()
    if not NAME_RE.match(package):
        raise ValueError("package must be a plain package name, like httpx")
    if not VERSION_RE.match(version):
        raise ValueError("version must be one exact version, like 0.27.2 (no ranges)")
    if len(reason) < MIN_REASON:
        raise ValueError(f"give a reason of at least {MIN_REASON} characters: what the task needs it for")
    return {"package": package, "version": version, "reason": reason, "dev": bool(dev), "manager": "python"}


def is_dep_file(path: str) -> bool:
    return Path(path).name in DEP_FILES


async def _run(*cmd: str, cwd: str) -> tuple[int, str]:
    """An install runs agent-chosen code (build and install scripts). The main checkout is read-only to it; only the
    venv is writable."""
    if refused := sandbox.network_refusal():  # an install needs a registry: refused before the venv is made
        return 1, f"did not run: {refused}"
    venv = Path(cwd) / ".venv"
    venv.mkdir(exist_ok=True)
    r = await asyncio.to_thread(sandbox.run_project_command, list(cmd), kind="deps", cwd=cwd, timeout=TIMEOUT_S,
                                cwd_rw=False, rw=[venv], network="user")  # a registry, never the host loopback
    if r.limit == "unavailable":
        return 1, f"did not run: {r.reason}"
    if r.limit:
        return 1, f"stopped: {r.reason}"
    return r.returncode or 0, r.output


async def install(repo: str, package: str, version: str) -> tuple[bool, str]:
    """--no-config: agents write the repo's uv.toml, pyproject [tool.uv] and .python-version, which could name another
    package source or a program to run. It skips the operator's own uv config files too."""
    venv = Path(repo) / ".venv"
    log = ""
    if not (venv / "bin" / "python").exists():
        code, out = await _run("uv", "venv", "--no-config", "-q", str(venv), cwd=repo)
        log += out
        if code:
            return False, log
    code, out = await _run("uv", "pip", "install", "--no-config", "-q", "--python",
                           str(venv / "bin" / "python"), f"{package}=={version}", cwd=repo)
    return code == 0, (log + out).strip() or "ok"
