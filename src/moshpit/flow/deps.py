"""D-29: new dependencies. Agent Bash has no network; the PO approves a package and moshpit installs it.

Python only in v0: moshpit installs into <repo>/.venv with uv, outside the agent sandbox. The venv is not committed.
"""

import asyncio
import re
from pathlib import Path

from moshpit.privacy import forge_free_env

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z.+!-]{0,49}$")
MIN_REASON = 15
DEP_FILES = ("pyproject.toml", "uv.lock", "poetry.lock", "requirements.txt", "requirements-dev.txt", "Pipfile",
             "Pipfile.lock", "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock")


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
    p = await asyncio.create_subprocess_exec(*cmd, cwd=cwd, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.STDOUT, env=forge_free_env())
    try:
        out, _ = await asyncio.wait_for(p.communicate(), 600)
    except TimeoutError:
        p.kill()
        return 1, "timed out after 600 s"
    return p.returncode or 0, out.decode(errors="replace")


async def install(repo: str, package: str, version: str) -> tuple[bool, str]:
    venv = Path(repo) / ".venv"
    log = ""
    if not (venv / "bin" / "python").exists():
        code, out = await _run("uv", "venv", "-q", str(venv), cwd=repo)
        log += out
        if code:
            return False, log
    code, out = await _run("uv", "pip", "install", "-q", "--python", str(venv / "bin" / "python"),
                           f"{package}=={version}", cwd=repo)
    return code == 0, (log + out).strip() or "ok"
