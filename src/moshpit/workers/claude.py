"""Claude Code worker adapter, driven through the Agent SDK (Driver S).

One ClaudeSDKClient (one Claude Code process) per session. The adapter never decides a gate:
it turns can_use_tool calls into events and waits for answer(). See worker-adapter.md.
"""

import asyncio
import contextlib
import errno
import fnmatch
import functools
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Mapping

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from moshpit import gitsafe, netguard, neutral, setup_guard
from moshpit import sandbox as project_sandbox
from moshpit.db import default_db_path, now
from moshpit.gates.engine import match_action
from moshpit.privacy import minimal_env, safe_text, short_reason, unseen
from moshpit.safe_read import ReadError, make_dirs_under, read_text_safe, write_new_under
from moshpit.shellwords import (MAX_COMMAND, CommandTooLong, command_strings, covered_parts, is_compound,
                                simple_commands)
from moshpit.workers.mcp import ALL_NAMES
from moshpit.workers import browser_log, connectors, runspace
from moshpit.worktree import review_key
from moshpit.workers.readonly import (HOME_MARK, OUTSIDE_DENY, build_classes, command_shape, listed_only,
                                      read_forms,
                                      read_only_bash, resolved_denied, rule_allows, rule_pattern_match, uses_cd)
from moshpit.workers.base import (
    AuthStatus,
    Decision,
    RunHandle,
    RunSpec,
    Seat,
    SessionRef,
    UnknownRequest,
    WorkerEvent,
)

log = logging.getLogger(__name__)

EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
# Edits are allowed only inside the worktree, and the CLI decides it, by a rule (`edit_rules`) on the path it then
# writes. A check in moshpit would look at the path at another moment than the write, so the permission callback never
# allows an edit: every edit call that reaches it is refused.
A_PERSON = "A person has to make this change: put it in your report and do not try again."
EDIT_OUTSIDE_REFUSED = "You may edit files only inside your worktree. Do not try again."
READ_ONLY_EDIT_DENY = "This run only reads: it may not edit files. Do not try again."
# What a worktree path may hold besides letters and digits. The rule is a pattern, so another character can make it
# match nothing, or more than the worktree.
RULE_PATH_CHARS = frozenset(" ._-+@=,()~#&'/")
# The CLI itself allows these in the workdir, by a rule (`build_options`) in the run's own TMPDIR, and in a few folders
# of its own config dir, which the deny rules close. It asks moshpit about other places, and the permission callback
# refuses every such call.
READ_TOOLS = ("Read", "Grep", "Glob", "LS", "NotebookRead")
READ_REFUSED = "You may read only files in your project folder and your own temporary folder."
GATED_TOOLS = EDIT_TOOLS + READ_TOOLS
# Off in every run: they change which folder is the workdir, of the run or of an agent it starts.
WORKTREE_TOOLS = ("EnterWorktree", "ExitWorktree", "Workflow")
ISOLATION_REFUSED = "A subagent works in your own project folder: start it without isolation."
ONLY_REFUSED = "This run has no such tool."
READ_ONLY_DENY = (*EDIT_TOOLS, "EnterPlanMode", "ExitPlanMode")  # roles with mode "plan": read and use moshpit tools
# Bash runs in the CLI sandbox (bubblewrap on Linux). Package registries stay reachable so builds can install
# dependencies.
SANDBOX_DOMAINS = ["pypi.org", "files.pythonhosted.org", "registry.npmjs.org", "github.com",
                   "objects.githubusercontent.com"]
SUMMARY_LIMIT = 500
STOP_GRACE_S = 5.0


# Isolation -----------------------------------------------------------------------------------

def clean_env(base: Mapping[str, str], seat: Seat | None = None) -> dict[str, str]:
    """Env for a worker, built from scratch: the names of privacy.BASE_ENV, CLAUDE_CONFIG_DIR (the seat's, which holds
    the CLI login: the CLI authenticates from that dir, so no ANTHROPIC_* or other CLAUDE_* name is passed) and the
    ENABLE_CLAUDEAI_MCP_SERVERS switch set here. Nothing else, so no SSH_AUTH_SOCK, GIT_*, GH_*, cloud or forge name."""
    env = minimal_env(base)
    # Defence in depth only: the CLI returns to the project directory after each Bash call. The boundary is the
    # `builtin cd -- <workdir> || exit 1` line that `in_root` puts before a read-only role's command.
    env["CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR"] = "1"
    config_dir = (seat.config_dir if seat else None) or base.get("CLAUDE_CONFIG_DIR")
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
    # git without implicit bare repositories and without system config: a bare repo committed into the checkout
    # cannot run a program (core.fsmonitor) when an agent, or the read-only guard, runs `git status` there.
    try:
        n = max(0, int(env.get("GIT_CONFIG_COUNT", "0")))
    except ValueError:
        n = 0
    env.update({"GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": "safe.bareRepository",
                f"GIT_CONFIG_VALUE_{n}": "explicit", "GIT_CONFIG_NOSYSTEM": "1"})
    extra = extra_path()
    if extra:  # tools the CLI needs that are not on the system PATH, such as socat for the sandbox
        env["PATH"] = os.pathsep.join([extra, base.get("PATH") or os.environ.get("PATH", "")])
    return env


def extra_path() -> str:
    """MOSHPIT_EXTRA_PATH: dirs (split by ':') put in front of PATH for the CLI and the sandbox check."""
    return os.environ.get("MOSHPIT_EXTRA_PATH", "").strip(os.pathsep)


PACKAGE_DIR = Path(__file__).resolve().parent
WRAPPER = PACKAGE_DIR / "cli_env.sh"
_staged: dict[str, str] | None = None  # {"path", "sha256"} of the staged copy, set by stage_wrapper
SHELL_WRAPPER = PACKAGE_DIR / "clean_shell.sh"  # the shell of a read-only role, see `clean_shell`
# Names the SDK itself sets for the CLI (subprocess_cli.py connect()); their values come from the SDK, not from us.
SDK_NAMES = ("CLAUDE_CODE_ENTRYPOINT", "CLAUDE_AGENT_SDK_VERSION", "CLAUDE_CODE_SDK_READS_SESSION_STATE",
             "CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING", "CLAUDE_AGENT_SDK_CLIENT_APP",
             "CLAUDE_AGENT_SDK_DERIVED_CLIENT_APP", "PWD")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_cli_path: str | None = None


def resolve_cli() -> str:
    """The absolute path of the real CLI, found the way the SDK finds it (bundled, then PATH) and cached."""
    global _cli_path
    if _cli_path is None:
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

        try:
            found = SubprocessCLITransport(prompt="", options=ClaudeAgentOptions())._find_cli()
        except Exception as e:
            raise RuntimeError("the claude CLI was not found") from e
        _cli_path = str(Path(found).resolve())
    return _cli_path


def forget_cli() -> None:
    """The next `resolve_cli` looks again. `_cli_path` has its links resolved, so an update that adds a file and moves
    a link to it is not seen through it."""
    global _cli_path
    _cli_path = None


# The CLI the SDK brings (pinned in pyproject.toml) is the one the edit rules were measured on. An SDK without a bundled
# CLI takes `claude` from PATH; a CLI that ignores a rule leaves the edit to the callback, which refuses it.
# The first CLI on which the whole of tests/test_agent_bash_reads.py passes: that file decides the number. Before 2.1.284
# every command fails with the `filesystem` settings of build_options; up to 2.1.296 a deny rule for a folder like
# `[id]` does not hold for Bash. The number must also stay at 2.1.248 or later: an older CLI ignores `verbatim_prompts`.
MIN_CLI = (2, 1, 299)
_CLI_VERSION = re.compile(rb"([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})(?:[ \r\n]|$)")
CLI_VERSION_OUTPUT = 65536  # a CLI that writes more than this to `--version` is ended and refused


async def cli_version_line(cli_path: str, env: Mapping[str, str], timeout: float,
                           args: tuple[str, ...] = ("--version",)) -> bytes:
    """What `--version` (or `args`) prints for the CLI a run would start: the same wrapper and env. b"" when there is
    no answer."""
    try:
        here = neutral.folder()
    except neutral.Refused as e:  # as it is: "update the CLI" would be the wrong remedy
        raise RuntimeError(e.reason) from None
    try:
        # The runner ends the whole process group at a limit and does not wait for a child that left the group.
        ran = await asyncio.to_thread(
            project_sandbox.run_host_group, [cli_path, *args], cwd=here, env=env,
            timeout=timeout, max_output=CLI_VERSION_OUTPUT)
    except OSError:
        return b""
    return ran.stdout.encode() if ran.returncode == 0 else b""  # None: ended at a limit


# In API key mode the wrapper gives the CLI the key on a file descriptor (cli_env.sh). A CLI that does not read it there
# goes on with another login if it finds one, so before every such start it has to say that it uses the key. The run
# itself loads no settings file, so neither does the question.
_KEY_IN_USE = {"loggedIn": True, "authMethod": "api_key", "apiKeySource": "ANTHROPIC_API_KEY"}
KEY_NOT_USED = ("No run starts in API key mode: the CLI did not say it uses this key. Update it (`uv sync`, `claude "
                "update`), remove a login in its own config, or retry if it did not answer in time.")


NO_CLI = "the claude CLI was not found or could not be started"
# For the page, which shows no path; the command itself is in `AuthStatus.sign_in`.
NOT_SIGNED_IN = "not signed in. The terminal of the moshpit server shows the command to sign in; then try again"


def _uid() -> int:
    return os.getuid()


def _stage_dir_ok(d: Path, what: str = "CLI wrapper") -> None:
    """The staging dir is a real dir (not a symlink) of this user with mode 0700, or this raises, naming the condition."""
    where = f"the {what} dir ({d.name})"
    # The wrapper is staged once, at server start; the clean shell at every run start.
    again = "restart moshpit" if what == "CLI wrapper" else "start the run again"
    try:
        st = d.lstat()
    except FileNotFoundError:
        raise RuntimeError(f"{where} is missing: {again}") from None
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"{where} is a symlink: remove it and {again}")
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"{where} is not a directory: remove it and {again}")
    if st.st_uid != _uid():
        raise RuntimeError(f"{where} is not owned by this user: remove it and {again}")
    if stat.S_IMODE(st.st_mode) != 0o700:
        raise RuntimeError(f"{where} has mode {stat.S_IMODE(st.st_mode):04o}, not 0700: run `chmod 700` on it")


# Run as its own process: a staged file is written only there, never through a descriptor of moshpit's. A child that
# another thread starts holds our descriptors until its exec, and a file that is open for writing cannot be run.
_WRITE_COPY = """import os, sys
with open(sys.argv[1], "rb") as f:
    data = memoryview(f.read())
fd = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o500)
while data:
    data = data[os.write(fd, data):]
os.fchmod(fd, 0o500)
os.close(fd)
print("written", end="")
"""


def _install(source: Path, d: Path, name: str, what: str) -> dict[str, str]:
    """Copy a packaged script to d/name (mode 0500, dir d 0700, both this user's) and return its path and SHA-256.
    The source must be the real file of this package (no symlink, not elsewhere). Refuses a dir that exists with
    another owner or mode, or that is a symlink. A copy that passes the checks of `_verify` is kept; else a new one
    is written and checked the same way."""
    try:
        src_st = source.lstat()
    except OSError:
        raise RuntimeError(f"the packaged {what} is missing") from None
    if stat.S_ISLNK(src_st.st_mode):
        raise RuntimeError(f"the packaged {what} is a symlink")
    if not stat.S_ISREG(src_st.st_mode) or source.resolve() != PACKAGE_DIR.resolve() / source.name:
        raise RuntimeError(f"the packaged {what} is not the file of the moshpit package")
    body = source.read_bytes()
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    _stage_dir_ok(d, what)
    target = d / name
    try:
        mode = target.lstat().st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
            raise RuntimeError(f"the {what} target is not a regular file (a directory or another kind of file)")
    except FileNotFoundError:
        pass
    staged = {"path": str(target), "sha256": hashlib.sha256(body).hexdigest()}
    with contextlib.suppress(RuntimeError):
        _verify(staged, what)
        return staged
    # Written under a unique name in the same 0700 dir, then renamed over the target: the rename is atomic and
    # replaces an older copy (or a link in its place) without following it, so two servers on one data dir never see
    # a half-written or a missing copy and never fight over the name.
    tmp = d / f".{name}.{os.getpid()}.{uuid.uuid4().hex}"
    try:
        writer = [sys.executable, "-I", "-S", "-c", _WRITE_COPY, str(source), tmp.name]  # it runs in `d`
        if project_sandbox.probe_shell(writer, env={}, cwd=str(d), timeout=60) != "written":
            raise OSError("the writer did not write the copy")
        os.rename(tmp, target)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"the {what} cannot be put in place") from None
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _verify(staged, what)
    return staged


def _verify(staged: dict[str, str], what: str) -> str:
    """The checks that run before EVERY use of a staged script. Fails closed, and the message names the condition:
    dir (symlink, owner, mode), copy (missing, symlink, not a regular file, a second link, owner, mode, hash
    differing)."""
    target = Path(staged["path"])
    _stage_dir_ok(target.parent, what)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)  # a named pipe must not block here
    except FileNotFoundError:
        raise RuntimeError(f"the staged {what} is missing") from None
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise RuntimeError(f"the staged {what} is a symlink") from None
        raise RuntimeError(f"the staged {what} cannot be opened") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f"the staged {what} is not a regular file")
        if st.st_nlink != 1:
            raise RuntimeError(f"the staged {what} has another link")
        if st.st_uid != _uid():
            raise RuntimeError(f"the staged {what} is not owned by this user")
        if stat.S_IMODE(st.st_mode) != 0o500:
            raise RuntimeError(f"the staged {what} has mode {stat.S_IMODE(st.st_mode):04o}, not 0500")
        with os.fdopen(os.dup(fd), "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
    finally:
        os.close(fd)
    if digest != staged["sha256"]:
        raise RuntimeError(f"the staged {what} differs from the installed one (hash mismatch)")
    return str(target)


def stage_wrapper(data_dir: Path | str | None = None, shell_beside: Path | str | None = None) -> str:
    """Install cli_env.sh as <data dir>/cli/cli_env.sh (see `_install`). The SDK executes this copy, never the
    packaged file: git checks the package file out group-writable under umask 002, so its own mode proves nothing."""
    global _staged
    base = Path(data_dir) if data_dir is not None else default_db_path().parent
    base.mkdir(parents=True, exist_ok=True)
    _staged = _install(WRAPPER, base / "cli", WRAPPER.name, "CLI wrapper")
    _staged["shell_beside"] = str(shell_beside or base)
    cli_wrapper()
    return _staged["path"]


def cli_wrapper() -> str:
    """The staged wrapper, checked (`_verify`); it stages first if nothing was staged yet."""
    if _staged is None:
        stage_wrapper()
    assert _staged is not None
    return _verify(_staged, "CLI wrapper")


# A startup file that defines an alias and a function; the probe below must see neither.
_PROBE_RC = ("shopt -s expand_aliases\nalias moshpit_probe_alias='echo LOADED'\n"
             "moshpit_probe_function() { echo LOADED; }\n")


def _probe_clean_shell(shell: str) -> None:
    """Run the clean shell the way the CLI does (`-c -l`, sourcing a startup file) against a scratch home that
    tries every way in. Anything but the bare marker on stdout means it loads something: raise."""
    with tempfile.TemporaryDirectory(prefix="moshpit-shell-") as home:
        rc = Path(home) / ".bashrc"
        for name in (rc.name, ".profile"):
            write_new_under(home, [], name, _PROBE_RC.encode())
        script = (f'source {shlex.quote(str(rc))} 2>/dev/null\n. {shlex.quote(str(rc))} 2>/dev/null\n'
                  'alias\ndeclare -F\necho "clean=${MOSHPIT_CLEAN_SHELL-}"')
        env = {"HOME": home, "PATH": "/usr/bin:/bin", "BASH_ENV": str(rc),
               "BASH_FUNC_moshpit_probe_function%%": "() { echo LOADED; }"}
        out = project_sandbox.probe_shell([shell, "-c", "-l", script], env=env, cwd=home)
        if out is None:
            raise RuntimeError("the clean shell does not run, so no read-only run starts: check that /bin/bash is there "
                               "and that the disk of ~/.moshpit-shell allows programs to run (not mounted noexec)")
    if out != "clean=1\n":
        raise RuntimeError("the clean shell loads aliases or functions, so no read-only run starts: check that "
                           "/bin/bash is an unchanged GNU bash")


def _beside_data(name: str) -> Path:
    """<data dir>-<name>, beside the folder `stage_wrapper` was given for it (the server: ~/.moshpit), not in it, because
    the sandbox denies that folder to a run."""
    wrapper = Path(cli_wrapper())
    data = Path((_staged or {}).get("shell_beside") or wrapper.parent.parent).resolve()
    return data.parent / f"{data.name}-{name}"


def clean_shell(deny_read: tuple[str, ...] = ()) -> str:
    """The shell for CLAUDE_CODE_SHELL of a read-only role: a staged copy of clean_shell.sh, checked and probed,
    or this raises. It lives beside the data dir (`_beside_data`)."""
    d = _beside_data("shell")
    try:
        staged = _install(SHELL_WRAPPER, d, "bash", "clean shell")  # the CLI wants "bash" in the path
        shell = staged["path"]
        if any(p and Path(shell).is_relative_to(p) for p in deny_read):
            raise RuntimeError("the clean shell is under a path the run cannot read, so no read-only run starts: take "
                               "that path out of MOSHPIT_DENY_READ")
        _probe_clean_shell(shell)
    except OSError:
        raise RuntimeError("the clean shell cannot be set up, so no read-only run starts: make your home folder "
                           "writable for this user (the shell goes into ~/.moshpit-shell), and check that the disk is "
                           "not full") from None
    return shell


def cli_launch(env: Mapping[str, str]) -> tuple[str, dict[str, str]]:
    """(cli_path, options.env) for ClaudeAgentOptions. The SDK starts the CLI with {**os.environ, **options.env} and
    cannot remove a name, and moshpit never writes os.environ (a coroutine or a thread that reads one of its own
    MOSHPIT_* settings meanwhile would see it gone). So the SDK starts the wrapper, which rebuilds the env from the
    names of `env` and SDK_NAMES with `env -i` and execs the real CLI: every other name is absent in the CLI. The
    wrapper's two inputs travel in options.env, so they never touch os.environ and are not passed on."""
    cli = resolve_cli()
    if not cli.startswith("/"):
        raise RuntimeError("the path of the claude CLI must be absolute")
    names = sorted({*env, *SDK_NAMES})
    if not all(_NAME.fullmatch(n) for n in names):
        raise ValueError("an environment name for the CLI is not a plain name")
    return cli_wrapper(), {**env, "MOSHPIT_CHILD_CLI": cli, "MOSHPIT_CHILD_KEEP": " ".join(names)}


CLI_SAYS_LINES = 100  # of one process, in the log
CLI_SAYS_CHARS = 500  # of one line


def cli_says() -> Callable[[str], None]:
    """Takes the error output of one CLI process, a line at a time, to the log. Without it the SDK gives the CLI the
    server's own error output, which can be a terminal: the CLI could then switch Ctrl-C off there."""
    count = 0

    def say(line: str) -> None:
        nonlocal count
        count += 1
        if count <= CLI_SAYS_LINES:
            plain = "".join(c for c in line[:4 * CLI_SAYS_CHARS] if c == "\t" or not unseen(c)).replace("\t", " ")
            log.warning("claude CLI: %s", safe_text(plain, long_tokens=True, secrets=True)[:CLI_SAYS_CHARS])
        elif count == CLI_SAYS_LINES + 1:
            log.warning("claude CLI: the rest of what it says is not shown")

    return say


# Allow list ----------------------------------------------------------------------------------

def tool_allowed(patterns: list[str], tool: str, tool_input: dict) -> bool:
    """Does the role's allow list cover this call? `Read`, or `Bash(pytest*)` style patterns. A compound command is
    covered only when every part of it matches one of the Bash patterns."""
    command = str(tool_input.get("command") or "")
    if tool == "Bash" and "Bash" not in patterns and "Bash(*)" not in patterns:
        globs = [p[5:-1] for p in patterns if p.startswith("Bash(") and p.endswith(")")]
        if any("*" not in g and g == command for g in globs):
            return True
        parts = covered_parts(command)
        return bool(parts) and all(any(rule_pattern_match(g, part) for g in globs) for part in parts or [])
    for p in patterns:
        if "(" in p and p.endswith(")"):
            name, _, arg = p[:-1].partition("(")
            subject = tool_input.get("command") or tool_input.get("file_path") or ""
            if name == tool and (rule_pattern_match(arg, str(subject)) if tool == "Bash"  # up to a word boundary
                                 else fnmatch.fnmatch(str(subject), arg)):
                return True
        elif p == tool or fnmatch.fnmatch(tool, p):
            return True
    return False


def may_commit(allow: list[str], deny: list[str]) -> bool:
    """May the role commit? Its allow list covers a plain commit and no deny entry does."""
    call = "git commit -m x"
    return tool_allowed(allow, "Bash", {"command": call}) and not any(
        match_action(d, f"Bash({call})", whole_text=True, behind_path=True) for d in deny)


# moshpit's own sentences that tell an agent to run a merge, each whole and with what is left of it, so that no
# other text of a prompt changes. The branch name is the group.
_MERGE_SENTENCES = (
    (r"\n\nBefore you work: merge (\S+) into your branch, do not rebase: run `git merge \1`, fix any conflicts, "
     r"then go on\. Your branch may be behind \1\.", ""),
    (r"\n\nTo bring your branch up to date, merge (\S+) into your branch, do not rebase: `git merge \1`\. "
     r"This holds over an older rule that says otherwise\.", ""),
    (r"(merge (\S+) into your branch, do not rebase): run `git merge \2` in your worktree\. After a conflict, "
     r"fix the files, `git add` them and run `git merge --continue`\.", r"\1."),
    (r"([Mm]erge (\S+) into your branch, do not rebase \()`git merge \2`(?: in your worktree)?; "
     r"(?=never fetch or pull\))", r"\1"),
)


def without_merge_commands(text: str) -> str:
    """For a role that may not commit: it cannot merge, and a command named to it would only wait for a person."""
    for sentence, left in _MERGE_SENTENCES:
        text = re.sub(sentence, left, text)
    return text


def inside(workdir: str, path: str) -> bool:
    root = Path(workdir).resolve()
    p = (root / Path(path).expanduser()).resolve()
    return p == root or root in p.parents


def has_part(workdir: str, path: str, name: str) -> bool:
    """True when `path` (inside `workdir`) has a part `name`, as it is written or where its links lead."""
    root = Path(workdir).resolve()
    named = root / Path(path).expanduser()
    return any(part.lower() == name for p in (named, named.resolve()) if p != root
               for part in (p.relative_to(root).parts if p.is_relative_to(root) else p.parts))


def shown_path(workdir: str, path: str) -> str:
    """The file as a refusal names it: from the worktree root when it is below it, else as it was given."""
    full = os.path.join(os.path.abspath(workdir), os.path.expanduser(path))
    for root in (os.path.abspath(workdir), os.path.realpath(workdir)):
        if full.startswith(root + os.sep):
            return full[len(root) + 1:]
    return path or "this file"


def edit_refusal(workdir: str, path: str) -> str:
    """Why an edit call was refused, in words for the agent. Only the text: the call is refused whatever this says."""
    if path and not inside(workdir, path):
        return EDIT_OUTSIDE_REFUSED
    name = shown_path(workdir, path)
    if path and has_part(workdir, path, ".git"):
        why = "git reads a .git file or folder before every command"
    elif path and has_part(workdir, path, ".claude"):
        why = "agents do not edit a .claude folder"
    else:
        why = "agents do not edit tool settings, shell start files or hook folders"
    return f"You may not edit {name}: {why}. {A_PERSON}"


def role_refusal(allowed_tools: list[str], tool: str, name: str) -> str:
    """Why the role's list refuses this edit call: it lacks the tool, or its pattern for the tool leaves the file out."""
    if any(fnmatch.fnmatch(tool, entry.partition("(")[0]) for entry in allowed_tools):
        return f"You may not edit {name}: your role's {tool} tool does not cover it. {A_PERSON}"
    return f"You may not edit {name}: your role does not have the {tool} tool. {A_PERSON}"


def edit_scopes(allowed_tools: list[str]) -> list[str]:
    """The places below the worktree that a role's list lets it edit, none when it names no edit tool. An entry such as
    `Edit(*.py)` gives the same file name pattern; one with a folder in it gives no place."""
    scopes = []
    for entry in allowed_tools:
        name, _, arg = entry.partition("(")
        if not arg and any(fnmatch.fnmatch(tool, name) for tool in EDIT_TOOLS):
            scopes.append("**")
        elif name in EDIT_TOOLS and arg.endswith(")") and "/" not in arg:
            scopes.append(f"**/{arg[:-1]}")
    return list(dict.fromkeys(scopes))


def edit_rules(workdir: str, allowed_tools: list[str]) -> dict[str, list[str]]:
    """The CLI allow and deny rules that let a role edit its worktree but no .claude folder in it; none when
    `edit_scopes` gives no place. The CLI allows some places below .claude by itself, so only a deny rule closes them;
    it answers such a call in its own words, before any hook. An `Edit` rule holds for every edit tool, so the hook also
    holds each call to the role's own list."""
    scopes = edit_scopes(allowed_tools)
    if not scopes:
        return {"allow": [], "deny": []}
    # As it is, and as it may be named. The deny rule for the second is a second layer only: the CLI also checks where
    # a path leads.
    roots = dict.fromkeys((os.path.realpath(workdir), os.path.abspath(workdir)))
    for root in roots:
        if not all(c.isalnum() or c in RULE_PATH_CHARS for c in root) or any(
                part.endswith((" ", ".")) for part in root.split("/")):
            raise ValueError("rename the folder: edits cannot be limited to a worktree whose path has special "
                             "characters, such as [ ] * ? { } or a name that ends in a space or a dot")
    return {"allow": [f"Edit(/{root}/{scope})" for root in roots for scope in scopes],
            "deny": [f"Edit(/{root}/**/.claude/**)" for root in roots]}


# The CLI's own words for a command it could not put in its sandbox. A command's output starts with "Exit code".
_SANDBOX_DOWN = re.compile(r"Sandbox is (?:required|enabled) "
                           r"(?:but failed to initialize|\(sandbox\.failIfUnavailable\) and stopped being available)")


class SandboxUnavailable(RuntimeError):
    pass


HEADERS_IGNORED = ("ANTHROPIC_CUSTOM_HEADERS is set in the Claude CLI's own config. Runs in API key mode ignore it.")


def sets_custom_headers(seat: Seat | None) -> bool:
    """True when the config file of the CLI of `seat` sets custom headers. A file that cannot be read sets none: this
    is for a note only."""
    env = clean_env(os.environ, seat)
    folder = env.get("CLAUDE_CONFIG_DIR") or env.get("HOME", "")
    try:  # the operator's own file, which may be a link
        doc = json.loads(read_text_safe(Path(folder, ".claude.json"), follow_symlinks=True))
        return bool(doc["env"]["ANTHROPIC_CUSTOM_HEADERS"])
    except (ValueError, LookupError, TypeError, RecursionError):
        return False


def sandbox_missing() -> list[str]:
    """Tools the CLI sandbox needs and this machine lacks. Linux needs bubblewrap and socat; macOS has its own."""
    if os.uname().sysname != "Linux":
        return []
    path = os.pathsep.join(p for p in (extra_path(), os.environ.get("PATH", "")) if p)
    return [t for t in ("bwrap", "socat") if not shutil.which(t, path=path)]


# moshpit no longer has this setting. While it is set, with any value, no run starts: whoever set it expects something
# that will not happen. The run's own text does not spell the name, which the scrubber of run errors takes for a key.
REMOVED_SETTING = "MOSHPIT_BASH_SANDBOX"
REMOVED_STATUS = (f"{REMOVED_SETTING} is no longer supported: unset it and restart moshpit. No agent run starts while "
                  "it is set.")
REMOVED_REFUSAL = ("The Bash sandbox switch is no longer supported: unset its variable, which the banner names, and "
                   "restart moshpit. No run starts while it is set.")


def _nested_refusal(why: str) -> str:
    """The reason first: a run's error is cut at 200 characters."""
    return (f"{why[:80] or 'no reason was given'}. Allow bubblewrap to make a sandbox inside a sandbox (README, Linux sandbox), then restart moshpit. "
            "No run starts: agent commands need it and this system refuses it")


def sandbox_status() -> dict:
    """Can agent Bash and project commands run in the sandbox on this machine? Checked at start and shown on home,
    so a missing tool is seen before the first run fails, not after. `notes` are non-blocking."""
    refused = project_sandbox.network_refusal()
    notes = [f"{refused}: package installs do not run"] if refused else []
    if why := setup_guard.refusal():
        notes.append(why)
    try:
        gitsafe.require_git()
    except gitsafe.GitTooOld as e:
        return {"ok": False, "missing": [], "notes": notes,
                "message": e.reason + ". No agent run starts until it can."}
    if REMOVED_SETTING in os.environ:
        return {"ok": False, "missing": [], "notes": notes, "message": REMOVED_STATUS}
    missing = sandbox_missing()
    if missing:
        return {"ok": False, "missing": missing, "notes": notes,
                "message": f"The Bash sandbox cannot run: {' and '.join(missing)} not found. No agent run starts "
                           "until it can. Install them (apt install bubblewrap socat) or point "
                           "MOSHPIT_EXTRA_PATH at them."}
    usable, why = project_sandbox.available()
    if not usable:
        return {"ok": False, "missing": [], "notes": notes,
                "message": f"The sandbox cannot run: {why}. No agent run starts and no project command runs "
                           "until it can."}
    usable, why = project_sandbox.nested_available()
    if not usable:
        return {"ok": False, "missing": [], "notes": notes,
                "message": f"{_nested_refusal(why)}. Project commands still run."}
    return {"ok": True, "missing": [], "notes": notes, "message": None}


_HOME_VAR = re.compile(r"\$\{HOME\}|\$HOME(?![A-Za-z0-9_])")  # the whole name: `$HOMEX` is another variable
ROLE_DENIES = "A deny rule of your role covers this command."
COMPOUND_DENY = ("Your role's allow list does not cover this command. Run simple commands one by one, without pipes, "
                 "$(...), heredocs, redirections to a file or a line that ends in a backslash (for a long commit message use git commit -F <file>). A "
                 "rule that names a chain counts only for that exact text, without *.")
CONTROL_CHAR_DENY = "The command has a control character (only tab and newline are allowed). Remove it."


NEEDS_PARSER_DENY = ("The command mixes a dollar sign, a single quote and a backslash, or runs a re-parse (eval, source, "
                     "xargs, -exec, sh -c) with a dollar sign or a backslash. The check needs the full shell parser "
                     "for that, which is not built yet. Split the command or write it without them.")

_REPARSE = re.compile(r"\b(?:eval|source|xargs)\b|(?:^|[\s;&|(`])\.\s|-exec")
_SHELL_WORD = re.compile(r"\b(?:ba|z|da)?sh\b")
_DASH_C = re.compile(r"(?:^|\s)-[A-Za-z]*c\b")


def _needs_parser(command: str) -> bool:
    """Refuse without parsing, on the raw string: (1) a dollar sign, a single quote and a backslash anywhere, in any
    order; (2) a re-parse (eval, source, `. file`, xargs, -exec, sh/bash/zsh/dash -c) with a dollar sign or a
    backslash anywhere. Bash joins text before it reads it (`$\\<newline>'`, `eval` rebuilding a quote), so any
    reading of the text fails open; this fails closed. It refuses harmless commands (`IFS=$'\\n'`) until the full
    shell parser. The re-parse words are also looked for with quotes and backslashes removed (`e"v"al`). Linear."""
    has_d, has_b = "$" in command, "\\" in command
    if has_d and has_b and "'" in command:
        return True
    if not (has_d or has_b):
        return False
    for text in (command, re.sub(r"[\\'\"]", "", command)):
        if _REPARSE.search(text) or (_SHELL_WORD.search(text) and _DASH_C.search(text)):
            return True
    return False


def bash_reads_denied(command: str, deny_read: tuple[str, ...], workdir: str | None = None) -> str | None:
    """A denied path named in a Bash command, after expanding ~ and $HOME and collapsing `/./` and `//`, and a
    denied path that a word of the command resolves to (`..`, symlinks, `~`; a loop or an error is a refusal, see
    `resolved_denied`). Only a first check: the sandbox is what really holds Bash to the workdir, since a command
    can build a path the text does not show."""
    if len(command) > MAX_COMMAND:  # the cap is on what the agent sent, before any expansion
        return COMMAND_TOO_LONG_DENY
    if any(c < " " and c not in "\t\n" or c == "\x7f" for c in command):  # HOME_MARK must never collide
        return CONTROL_CHAR_DENY
    if _needs_parser(command):  # raw string, before any stripping: fail closed until the full shell parser
        return NEEDS_PARSER_DENY
    home = str(Path.home())
    # Expansion grows the text: `~/` (2 characters) becomes the home path plus `/`. Bound the expanded text for the
    # worst case, so a command within the cap is never refused for its expanded size.
    expanded_limit = MAX_COMMAND * max(1, (len(home) + 2) // 2)
    text = _HOME_VAR.sub(lambda _: home, command)
    text = text.replace("~/", home + "/").replace("~ ", home + " ")
    text = re.sub(r"/(?:\.?/)+", "/", text)
    for p in deny_read:
        if p and p.rstrip("/") in text:
            log.warning("read guard: denied path %r", p)
            return OUTSIDE_DENY
    shell_text = _HOME_VAR.sub(HOME_MARK, command)  # as sent: parsed within the cap
    return resolved_denied(text, deny_read, workdir, limit=expanded_limit, shell_text=shell_text)


# a builder fetched from the remote to rebase, which raised a network gate. Main is the local branch.
# A first check, like bash_reads_denied: the sandbox network allowlist is what really holds an agent offline.
def remote_git_deny(main: str, commits: bool = True) -> str:
    how = f" (`git merge {main}` in your worktree)" if commits else ""
    return ("Never fetch or pull: moshpit agents work from the local repo only. The main branch is local and current; "
            f"to bring your branch up to date, merge {main} into your branch, do not rebase{how}.")


_GIT_OPTS_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}


def _remote_git_args(args: list[str]) -> bool:
    """args follow `git`: skip the global options, then look at the subcommand."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in _GIT_OPTS_WITH_ARG else 1
    if i >= len(args):
        return False
    sub, rest = args[i], args[i + 1:]
    if sub in ("fetch", "pull", "ls-remote"):
        return True
    if sub == "remote":
        return bool(rest) and rest[0] in ("add", "set-url", "update")
    if sub == "submodule":
        return "update" in rest and "--remote" in rest
    if sub == "clone":
        return any("://" in a or a.startswith("git@") for a in rest)
    return False


COMMAND_TOO_LONG_DENY = (f"Command is longer than {MAX_COMMAND} characters (the limit). "
                         "Write the script to a file and run the file.")


def bash_uses_remote(command: str) -> bool:
    """True when a Bash command fetches, pulls or otherwise reaches a git remote, anywhere in a chain
    (`cd x && git fetch`) or inside `sh -c '...'`. Quoted text such as a commit message does not count.
    A command past MAX_COMMAND is not parsed and counts as a hit: it fails closed."""
    try:
        parsed = simple_commands(command)
    except CommandTooLong:
        return True
    for words in parsed:
        for i, w in enumerate(words):
            if w == "git" or w.endswith("/git"):
                if _remote_git_args(words[i + 1:]):
                    return True
                break  # the rest are git's own args
    return False


NO_CD_DENY = "Read-only role: do not change directory (cd, pushd, popd). Every command runs in the worktree root."
NO_BUILD_DENY = ("Read-only role: use only the listed read programs (cat, ls, head, tail, wc, grep, rg, find, git, "
                 "diff, sort, uniq, cut, tr, file, stat, tree, and any a human added), by name or as /usr/bin/<name>, "
                 "in every part of the command, with only their read options (no output file: sort -o, tree -o). "
                 "Shell builtins such as eval, source, trap, mapfile, fc, history, print "
                 "and echo are not programs. No git -c or aliases, no find -exec or -delete, no rg --pre. Do not build "
                 "words with $, backticks, backslashes, joined quotes, or unquoted braces or wildcards. An unquoted "
                 "~, ^ or # inside a word counts as a wildcard: quote a revision such as 'HEAD~1'.")


# A read-only role's command runs only in the shell moshpit chose: the CLI falls back to the operator's shell, silently,
# when it rejects CLAUDE_CODE_SHELL.
CLEAN_SHELL_LINE = "[[ ${MOSHPIT_CLEAN_SHELL-} == 1 ]] || builtin exit 1\n"


def in_root(tool_input: dict, workdir: str, clean: bool = False) -> dict:
    """The command with a prefix that returns to the real worktree root first: the boundary of the read-only check.
    The prefix is its own line, so it covers every part of a compound command (`a & b`, `a || b`, `a; b`), and the
    shell exits at once when the root cannot be entered. `clean`: also exit unless this is the clean shell."""
    return {**tool_input, "command": f"builtin cd -- {shlex.quote(os.path.realpath(workdir))} || exit 1\n"
                                     f"{CLEAN_SHELL_LINE if clean else ''}{tool_input.get('command') or ''}"}


MAIN_CHECKOUT_DENY = ("You work in the project's main checkout, which only reviewed changes may touch. Bash here "
                      "may only read, and the edit tools are off. To read a file, use the Read tool; with Bash, run one reading "
                      "command at a time, without pipes, \";\" or \"&&\". Write through your moshpit tools.")


def read_deny_rules(path: str) -> list[str]:
    """The Read deny rules of one absolute path. A directory takes `/**` for what is inside it; a file takes the
    path alone, because a pattern ending in `/**` matches only what is below a directory. A path that does not exist
    yet (it may become either) takes both. A rule is a pattern, so a path with pattern characters (`app/[id]`) is also
    given with these escaped: the Read tool needs that form, the Bash sandbox the plain one."""
    p = path.rstrip("/")
    ends = ["/**"] if os.path.isdir(p) else [""] if os.path.exists(p) else ["", "/**"]
    escaped = re.sub(r"[\\*?\[\]{}!]", lambda m: "?" if m[0] == "\\" else "\\" + m[0], p)
    return [f"Read(/{form}{end})" for form in dict.fromkeys((p, escaped)) for end in ends]


def sandbox_settings(deny_read: tuple[str, ...], hosts: tuple[str, ...] | None = None) -> tuple[dict, str | None]:
    """The CLI sandbox for Bash and the Read deny rules (they hold for the tools and for sandboxed Bash).
    Fails closed: when the sandbox cannot run, no run starts. The same for a git older than the runner's floor."""
    try:
        gitsafe.require_git()
    except gitsafe.GitTooOld as e:
        raise SandboxUnavailable(e.reason) from None
    rules = [rule for p in deny_read if p.startswith("/") for rule in read_deny_rules(p)]
    settings = json.dumps({"permissions": {"deny": rules}}) if rules else None
    if REMOVED_SETTING in os.environ:
        raise SandboxUnavailable(REMOVED_REFUSAL)
    missing = sandbox_missing()
    if missing:
        raise SandboxUnavailable(f"the Bash sandbox needs {' and '.join(missing)}: install it "
                                 f"(apt install bubblewrap socat)")
    usable, why = project_sandbox.available()
    if not usable:
        raise SandboxUnavailable(f"the sandbox cannot run: {why}")
    usable, why = project_sandbox.nested_available()
    if not usable:
        raise SandboxUnavailable(_nested_refusal(why))
    # No network to this computer for Bash: the moshpit API, the MCP port and any dev server stay out of reach. The
    # sandbox checks the address it connects to, and a deny beats an approval and an allowed name.
    try:
        own = netguard.own_addresses()
        domains = [d for d in (SANDBOX_DOMAINS if hosts is None else hosts) if not netguard.written_as_own(d)]
    except OSError:
        raise SandboxUnavailable("the addresses of this computer cannot be read, so a run cannot be kept off them: "
                                 "no agent run starts") from None
    denied = list(dict.fromkeys((*netguard.ALWAYS_DENIED, *own)))
    return ({"enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": False,
             "allowUnsandboxedCommands": False,
             "network": {"allowedDomains": domains, "deniedDomains": denied, "allowUnixSockets": [],
                         "allowLocalBinding": False}}, settings)


# Rate limits ---------------------------------------------------------------------------------

def rate_limit_data(info: Any) -> dict:
    """status, resets_at, utilization (highest window) and both windows, from raw.unifiedWindows."""
    raw = getattr(info, "raw", None) or {}
    windows = {}
    for name, w in (raw.get("unifiedWindows") or {}).items():
        windows[name] = {"utilization": w.get("utilization"), "resets_at": w.get("resetsAt"),
                         "status": w.get("status")}
    status = info.status
    if status != "rejected" and any(w["status"] == "rejected" for w in windows.values()):
        status = "rejected"
    resets_at = info.resets_at
    if status == "rejected":
        rejected = [w["resets_at"] for w in windows.values() if w["status"] == "rejected" and w["resets_at"]]
        if rejected:
            resets_at = max(rejected)
    utils = [w["utilization"] for w in windows.values() if w["utilization"] is not None]
    util = max(utils) if utils else info.utilization
    return {"status": status, "resets_at": resets_at, "utilization": util, "windows": windows}


def usage_windows(resp: Any) -> dict | None:
    """The 5-hour and weekly windows from a `get_usage` control response, in the same shape as
    rate_limit_data()["windows"]: utilization 0..1, resets_at in epoch seconds."""
    limits = (resp or {}).get("rate_limits") if isinstance(resp, dict) else None
    if not limits:
        return None
    out = {}
    for name in ("five_hour", "seven_day"):
        w = limits.get(name)
        if not w:
            continue
        pct = w.get("utilization_precise", w.get("utilization"))
        util = pct / 100 if pct is not None else None
        resets = w.get("resets_at")
        try:
            resets = datetime.fromisoformat(resets).timestamp() if isinstance(resets, str) else resets
        except ValueError:
            resets = None
        out[name] = {"utilization": util, "resets_at": resets,
                     "status": "rejected" if (w.get("locked_reason") or (util or 0) >= 1) else "allowed"}
    return out or None


# Adapter -------------------------------------------------------------------------------------

def _read_only(spec: RunSpec) -> bool:
    """A run whose Bash may only read: a read-only role, or a run in the project's main checkout."""
    return spec.mode == "plan" or spec.main_checkout

def edit_hook_refusal(spec: RunSpec, tool: str, path: str) -> str | None:
    """Why the hook refuses this edit call before the CLI looks at it, or None. The CLI's rules and the permission
    callback hold the worktree; this holds what depends on the run and the role, and words the refusal."""
    if _read_only(spec):  # the CLI allows some places by itself, so the callback is not enough
        return MAIN_CHECKOUT_DENY if spec.main_checkout else READ_ONLY_EDIT_DENY
    # A file name pattern of an edit tool is matched against the file name, as `edit_rules` gives it to the CLI.
    if not tool_allowed(spec.allowed_tools, tool, {"file_path": os.path.basename(path)}):
        return role_refusal(spec.allowed_tools, tool, shown_path(spec.workdir, path))
    return None


class _Session:
    def __init__(self, spec: RunSpec, session_id: str):
        self.spec = spec
        self.handle = RunHandle(spec.run_id, session_id)
        self.client: Any = None
        self.space: runspace.Space | None = None  # holds every process of the run
        self.queue: asyncio.Queue[WorkerEvent | None] = asyncio.Queue()
        self.seq = 0
        self.pending: dict[str, asyncio.Future] = {}
        self.always_allow: set[str] = set()
        self.turn: asyncio.Task | None = None
        self.cost_total = spec.cost_baseline_usd
        self.started = False
        self.closed = False
        self.last_result: Any = None
        self.calls: dict[str, tuple[int, int, int, int]] = {}  # model call id -> input, output, cache read, write
        self.browser_calls: set[str] = set()  # tool call ids: their results are cleaned too (browser_log)


def _kill_group(start: "asyncio.Future[asyncio.subprocess.Process]") -> None:
    if not start.cancelled() and not start.exception():
        with contextlib.suppress(ProcessLookupError):
            os.killpg(start.result().pid, signal.SIGKILL)


async def _end_group(start: "asyncio.Future[asyncio.subprocess.Process]") -> None:
    """Kill the process group of a process that was started, or still is starting. The start is never cancelled: cut
    off midway, asyncio kills the leader alone and can wait for ever for pipes it has not connected."""
    start.add_done_callback(_kill_group)  # runs even if a second cancel ends the waits below
    await asyncio.wait([start])
    if start.cancelled() or start.exception():
        return
    with contextlib.suppress(TimeoutError):  # a child that left the group may hold the pipes: no wait without a limit
        await asyncio.wait_for(start.result().wait(), STOP_GRACE_S)


class ClaudeAdapter:
    name = "claude"
    # The longest TMPDIR, in bytes, that the CLI's sandbox supports. A longer one is refused.
    max_scratch_bytes = 72
    version_timeout_s = 30.0

    def __init__(self, client_factory: Callable[[ClaudeAgentOptions], Any] = ClaudeSDKClient,
                 cli_version: str | None = None):
        self._factory = client_factory
        self._sessions: dict[str, _Session] = {}
        self._held: dict[str, runspace.Space] = {}  # by folder: a run whose processes could not be ended
        self.version = cli_version

    async def check(self, seat: Seat | None) -> AuthStatus:
        """`auth status` of the CLI that the runs use, with the seat's config dir. Never reads the token."""
        forget_cli()  # an update can have replaced it, and the run that follows starts the one found here
        try:
            exe = resolve_cli()
        except RuntimeError:
            return AuthStatus(False, None, NO_CLI)
        env = clean_env(os.environ, seat)
        try:
            here = neutral.folder()
        except neutral.Refused as e:
            return AuthStatus(False, None, e.reason)
        # its own group, so its children can be ended with it
        start = asyncio.ensure_future(asyncio.create_subprocess_exec(
            exe, "auth", "status", env=env, cwd=here,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True))
        try:
            proc = await asyncio.shield(start)
            out, err = await proc.communicate()
        except asyncio.CancelledError:  # the caller gave up: nothing in the group may stay, also after claude ended
            await _end_group(start)
            raise
        except OSError:  # its text names the path
            return AuthStatus(False, None, NO_CLI)
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            said = (err or out).decode(errors="replace").strip()[:200]
            return AuthStatus(False, None, said or "the claude CLI did not say whether you are signed in")
        if not data.get("loggedIn"):
            folder = env.get("CLAUDE_CONFIG_DIR")
            # the person's terminal can have another folder set: always set or unset it
            setting = f"CLAUDE_CONFIG_DIR={shlex.quote(folder)}" if folder else "env -u CLAUDE_CONFIG_DIR"
            return AuthStatus(False, data.get("authMethod"), NOT_SIGNED_IN, f"{setting} {shlex.quote(exe)} auth login")
        return AuthStatus(True, data.get("authMethod"), data.get("subscriptionType") or "")

    async def usage(self, seat: Seat | None, timeout_s: float = 30.0) -> dict | None:
        """Seat windows without spending tokens: start a bare session and send the CLI's
        `get_usage` control request (not in the SDK's public API). None when it fails."""
        cli_path, cli_env = cli_launch(clean_env(os.environ, seat))
        try:
            here = neutral.folder()
        except neutral.Refused as e:
            log.warning("no usage probe: %s", e)
            return None
        opts = ClaudeAgentOptions(cwd=here, model="haiku", strict_mcp_config=True,
                                  setting_sources=[], cli_path=cli_path, env=cli_env, max_turns=1, stderr=cli_says())
        client = self._factory(opts)
        try:
            await asyncio.wait_for(client.connect(), timeout_s)
            if hasattr(client, "get_usage"):
                resp = await asyncio.wait_for(client.get_usage(), timeout_s)
            else:
                resp = await asyncio.wait_for(client._query._send_control_request({"subtype": "get_usage"}), timeout_s)
            return usage_windows(resp)
        except Exception:
            return None
        finally:
            with contextlib.suppress(Exception):
                await client.disconnect()

    # options ---------------------------------------------------------------------------------

    def build_options(self, sess: _Session, resume: str | None = None) -> ClaudeAgentOptions:
        spec = sess.spec
        servers = dict(spec.mcp_servers)
        if spec.moshpit_server is not None:
            servers["moshpit"] = spec.moshpit_server
        moshpit_tools = [f"mcp__moshpit__{n}" for n in ALL_NAMES]

        async def keepalive(hook_input, _tool_use_id, _ctx):  # the Python SDK needs a PreToolUse hook
            # Hooks run before the allow rules, so this also covers pre-allowed Bash patterns.
            if (hook_input or {}).get("tool_name") == "Agent" and ((hook_input or {}).get("tool_input") or {}).get("isolation"):
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                               "permissionDecisionReason": ISOLATION_REFUSED}}
            tool = (hook_input or {}).get("tool_name")
            if spec.only_tools is not None and tool not in spec.only_tools:  # the CLI allows some reads by itself
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                               "permissionDecisionReason": ONLY_REFUSED}}
            if tool == "WebFetch":  # it runs outside the sandbox, so its host is checked here
                url = str(((hook_input or {}).get("tool_input") or {}).get("url") or "")
                if why := await netguard.url_refusal(url):
                    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                   "permissionDecisionReason": why}}
            if tool in EDIT_TOOLS:
                tool_input = (hook_input or {}).get("tool_input") or {}
                path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
                if why := edit_hook_refusal(spec, tool, path):
                    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                   "permissionDecisionReason": why}}
            if tool == "Bash":
                command = str(((hook_input or {}).get("tool_input") or {}).get("command") or "")
                if len(command) > MAX_COMMAND:
                    # Every parse below is capped; this refuses first, in O(1), so no command of an agent can
                    # hold the event loop. Write a long script to a file with the edit tools instead.
                    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                   "permissionDecisionReason": COMMAND_TOO_LONG_DENY}}
                if bash_uses_remote(command):
                    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                   "permissionDecisionReason": remote_git_deny(
                                                       spec.main_branch,
                                                       may_commit(spec.allowed_tools, spec.disallowed_tools))}}
                if spec.mode == "plan" and not read_only_bash(command, spec.workdir):
                    # What the guard accepts never moves the shell (`grep -rn cd src` is a read). The rest is denied
                    # when it names cd, can build a word out of pieces, or has a command word that is not a listed
                    # program (fail closed: an allow list, see `listed_only`); other commands go to the human gate.
                    cd, classes = uses_cd(command), build_classes(command)
                    if not listed_only(command, spec.read_programs, spec.allowed_tools, spec.workdir):
                        classes.append("program")
                    if cd or classes:
                        self._emit(sess, "guard_deny", **command_shape(command, classes + (["cd"] if cd else [])))
                        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                       "permissionDecisionReason": NO_CD_DENY if cd else NO_BUILD_DENY}}
                hit = bash_reads_denied(command, spec.deny_read, spec.workdir)
                if hit:
                    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                   "permissionDecisionReason": hit}}
                # The CLI approves the role's Bash patterns by itself, so a compound command is checked here, before
                # them. Refused, not gated: the agent can run the parts one by one and nothing waits.
                if (spec.mode != "plan" and not spec.main_checkout and "Bash" not in sess.always_allow
                        and is_compound(command) and not tool_allowed(spec.allowed_tools, "Bash", {"command": command})
                        and not read_only_bash(command, spec.workdir)):
                    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                   "permissionDecisionReason": COMPOUND_DENY}}
                forms = read_forms(command) if read_only_bash(command, spec.workdir) else []
                parse = functools.cache(command_strings)  # each form is parsed once, however long the deny list is
                if any(  # the CLI matches a deny rule by its first words only, and `x *` covers a bare `x` for it
                        match_action(d, f"Bash({form}{end})", whole_text=True, commands=parse)
                        for d in spec.disallowed_tools for form in forms for end in ("", " ")):
                    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                   "permissionDecisionReason": ROLE_DENIES}}
                if _read_only(spec):  # the CLI would allow a plain read by itself: every command goes to the callback
                    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask"}}
            return {"continue_": True}

        run_env = {**clean_env(os.environ, spec.seat), **spec.env,
                   **({"ENABLE_CLAUDEAI_MCP_SERVERS": "true"} if spec.connectors is not None else {})}
        if spec.only_tools is not None:  # auto memory is loaded whatever the setting sources are
            run_env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
        if _read_only(spec):
            # A second layer: the shell also starts in the worktree (see `clean_env`).
            run_env["CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR"] = "1"
            run_env["CLAUDE_CODE_SHELL"] = clean_shell(spec.deny_read)
        if spec.scratch:  # the CLI gives sandboxed Bash a TMPDIR under CLAUDE_CODE_TMPDIR
            run_env["TMPDIR"] = run_env["CLAUDE_CODE_TMPDIR"] = spec.scratch
        if spec.uv_cache:
            run_env["UV_CACHE_DIR"] = spec.uv_cache
        kw: dict[str, Any] = dict(
            cwd=spec.workdir,
            model=spec.model,
            system_prompt={"type": "preset", "preset": "claude_code", "append": spec.system_append},
            mcp_servers=servers,
            strict_mcp_config=spec.connectors is None,  # the connectors come from the account, not from mcp_servers
            setting_sources=[],
            # Never the CLI plan mode, and not acceptEdits (it auto-allows some Bash and skips the gate). In plan
            # mode the CLI tells the agent not to change anything, so it would not call moshpit's own write tools
            # (brief, architecture, plan), and it saves plan files to ~/.claude/plans, a folder shared by every
            # project. A read-only role ("plan") instead gets no file edit tools and no plan mode tools.
            permission_mode="default",
            # Edit tools stay out: allowed by name they could write anywhere. `edit_rules` allows them by path.
            # Bash patterns stay out for main_checkout and read-only roles: the CLI would approve them without
            # calling the callback, so the command would run without the root prefix.
            allowed_tools=[*(t for t in spec.allowed_tools if t.split("(")[0] not in GATED_TOOLS
                             and not ((spec.main_checkout or spec.mode == "plan") and t.split("(")[0] == "Bash")),
                           *moshpit_tools],
            disallowed_tools=[*spec.disallowed_tools, *WORKTREE_TOOLS, *(READ_ONLY_DENY if spec.mode == "plan" else ())],
            can_use_tool=lambda tool, tool_input, ctx: self._can_use_tool(sess, tool, tool_input),
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[keepalive])]},
            # Text in a prompt stays text: much of it is written by agents or comes from other people, and the CLI
            # must not read it as an instruction to itself. For every role and every sender, because messages are
            # joined into one text. Commands typed in a message are plain text too.
            verbatim_prompts=True,
        )
        if spec.only_tools is not None:  # not even loaded: the denials in the hook and callback are the second layer
            # A read tool is loaded but never allowed by name: the CLI then reads only in the run's folder and asks
            # about any other place, and the callback refuses that.
            kw.update(tools=[t for t in spec.only_tools if t in READ_TOOLS],
                      allowed_tools=[t for t in spec.only_tools if t.startswith("mcp__moshpit__")],
                      strict_mcp_config=True,
                      mcp_servers={k: v for k, v in servers.items() if k == "moshpit"})
        sandbox, settings = sandbox_settings(spec.deny_read, spec.sandbox_hosts)
        if spec.scratch and len(os.fsencode(spec.scratch)) > self.max_scratch_bytes:
            raise SandboxUnavailable("the path of the run's temporary folder is too long for the Bash sandbox: it is "
                                     "under your home folder, so that path must be shorter")
        # Bash sees no disk but this list; `deny_read` and the folders beside the run's own stay closed inside it.
        own = [p for p in (spec.scratch, spec.uv_cache) if p]
        try:
            readable = project_sandbox.run_read_paths(spec.workdir, own, spec.deny_read, spec.repo)
        except project_sandbox.BindRefused:
            raise SandboxUnavailable("a folder of the run is or holds the home folder, or is a folder agents may not "
                                     "read, so its commands cannot be isolated: move the project or the moshpit "
                                     "data folder") from None
        beside = [str(Path(spec.scratch).parent)] if spec.scratch else []
        try:
            readable += project_sandbox.operator_read_paths(
                spec.read_paths, [*spec.deny_read, *beside, *spec.closed_roots], spec.repo)
        except project_sandbox.BindRefused:
            raise SandboxUnavailable("an entry of sandbox.read_paths in the user config is a link or passes through "
                                     "one, is or holds the home folder, is in or around this project, or is in a "
                                     "folder agents may not read: name the real path of a smaller folder, or of "
                                     "the tool itself") from None
        try:  # the project's objects and LFS files, read-only, for a task folder with its own `.git`
            borrowed = project_sandbox.borrowed_objects(spec.workdir, spec.repo)
            lfs = project_sandbox.borrowed_lfs(borrowed) if borrowed else None
        except project_sandbox.BindRefused:
            raise SandboxUnavailable("`.git/objects` or `.git/lfs/objects` in the project is reached through a "
                                     "link, so the run cannot read it safely: make it a plain folder") from None
        readable += [p for p in (borrowed, lfs) if p]
        if _read_only(spec):
            readable.append(run_env["CLAUDE_CODE_SHELL"])
        path = os.pathsep.join(p for p in (extra_path(), os.environ.get("PATH", "")) if p)
        if socat := shutil.which("socat", path=path):  # it also runs inside the sandbox, for the network
            readable.append(os.path.realpath(socat))
        run_env["PATH"], names = project_sandbox.run_path(
            run_env.get("PATH") or os.environ.get("PATH") or os.defpath, readable, spec.deny_read, spec.repo,
            str(_beside_data("node")))
        readable += names
        sandbox["filesystem"] = {"allowWrite": own, "allowRead": readable,
                                 "denyRead": ["/", *beside, *spec.closed_roots]}
        # The CLI lets sandboxed Bash write in the run's folder, `.git` and `.moshpit` too. A run in the main folder
        # only reads them: moshpit writes both on the host. Only what is there: the CLI puts a stand-in file on a
        # missing path.
        if spec.main_checkout:
            # A run with no task of its own writes no task folder. The top folder that holds them is made first:
            # the rule holds only what is there when the run starts.
            tops = list(dict.fromkeys((".worktrees", spec.task_root)))
            names = [os.path.join(spec.workdir, name) for name in (".git", ".moshpit", *tops)]
            for named in names:  # the rule would hold the target of a link, and the run could replace the link
                if os.path.islink(named):
                    raise SandboxUnavailable(f"`{os.path.basename(named)}` in the project folder is a link, so a "
                                             "run there could replace it: make it a plain folder")
            for top in tops:
                try:
                    make_dirs_under(spec.workdir, (top,))
                except (ReadError, OSError):
                    raise SandboxUnavailable("the folder for the task folders cannot be made in the project "
                                             "folder") from None
            sandbox["filesystem"]["denyWrite"] = [p for p in map(os.path.realpath, names) if os.path.exists(p)]
        elif borrowed:  # the task's own git folder stays writable, but not what makes git run or read elsewhere
            own_git = os.path.join(os.path.realpath(spec.workdir), ".git")
            closed = [os.path.join(own_git, name) for name in ("config", "hooks", "objects/info/alternates")]
            sandbox["filesystem"]["denyWrite"] = [os.path.dirname(borrowed),
                                                  *(p for p in closed if os.path.exists(p))]
        kw["sandbox"] = sandbox
        kw["cli_path"], kw["env"] = cli_launch(run_env)
        kw["stderr"] = cli_says()
        edits = {"allow": [], "deny": []} if _read_only(spec) else edit_rules(spec.workdir, spec.allowed_tools)
        allow = edits["allow"]
        if spec.scratch:  # the one place outside the workdir that the read tools may read
            allow.append(f"Read(/{spec.scratch}/**)")
        if allow:
            merged = json.loads(settings or "{}")
            permissions = merged.setdefault("permissions", {})
            permissions["allow"] = allow
            if edits["deny"]:
                permissions["deny"] = [*permissions.get("deny", []), *edits["deny"]]
            settings = json.dumps(merged)
        # The CLI's own config can set env names over ours; `settings` wins over it.
        # A key or a header there would be used instead of the key on the descriptor, so both names are blanked.
        # With the CLI's env scrubbing on, its sandbox does not apply the file rules above, so it is off in every run.
        pinned = {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "0"}
        if spec.only_tools is not None:
            pinned["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
        if "ANTHROPIC_API_KEY" in run_env:
            pinned.update({"ANTHROPIC_API_KEY": "", "ANTHROPIC_CUSTOM_HEADERS": ""})
        if _read_only(spec):
            pinned.update({"CLAUDE_CODE_SHELL": run_env["CLAUDE_CODE_SHELL"], "CLAUDE_CODE_SHELL_PREFIX": "",
                           "CLAUDE_ENV_FILE": "", "MOSHPIT_CLEAN_SHELL": ""})  # only the clean shell sets the marker
        unsigned = {} if spec.ai_attribution else {"attribution": {"commit": "", "pr": "", "sessionUrl": False}}
        kw["settings"] = json.dumps({**json.loads(settings or "{}"), **unsigned, "env": pinned})
        if resume:
            kw["resume"] = resume
        else:
            kw["session_id"] = sess.handle.session_id
        if spec.max_turns:
            kw["max_turns"] = spec.max_turns
        if spec.budget.max_usd:
            kw["max_budget_usd"] = spec.budget.max_usd
        return ClaudeAgentOptions(**kw)

    # lifecycle -------------------------------------------------------------------------------

    async def start(self, spec: RunSpec) -> RunHandle:
        return await self._open(spec, str(uuid.uuid4()), resume=None)

    async def resume(self, ref: SessionRef, spec: RunSpec) -> RunHandle:
        return await self._open(spec, ref.session_id, resume=ref.session_id)

    async def held(self, *folders: str) -> bool:
        """Is a process of an ended run still alive in one of these folders? Nothing of it is read or run then."""
        for folder in folders:
            if space := self._held.get(folder):
                if not await space.end(1.0):
                    return True
                self._held.pop(folder, None)
        return False

    async def _open(self, spec: RunSpec, session_id: str, resume: str | None) -> RunHandle:
        if self._active_on_session(session_id):
            raise RuntimeError(f"session {session_id} already has a process")  # one process per session
        if await self.held(spec.workdir, spec.workdir.removesuffix(review_key(""))):  # a reviewer's: its task's too
            raise RuntimeError(runspace.NOT_ENDED)
        sess = _Session(spec, session_id)
        options = self.build_options(sess, resume)
        await self._require_new_cli(options)
        await self._require_key_in_use(options)
        if launcher := runspace.launcher():
            options.env[runspace.ENV] = launcher
        sess.client = self._factory(options)
        try:
            await sess.client.connect()
        except asyncio.CancelledError:  # a start that hung is given up: no CLI is left behind
            with contextlib.suppress(Exception):
                await asyncio.wait_for(sess.client.disconnect(), timeout=STOP_GRACE_S)
            raise
        try:
            sess.space = runspace.Space.of(sess.client) if runspace.ENV in options.env else None
        except RuntimeError:
            await sess.client.disconnect()
            raise
        self._sessions[spec.run_id] = sess
        if spec.prompt:
            self._start_turn(sess, spec.prompt)
        return sess.handle

    async def _require_new_cli(self, options: ClaudeAgentOptions) -> None:
        """Read at every start: the CLI can be replaced while moshpit runs. Before refusing, the CLI is looked for again,
        and `options` then names the one that was checked."""
        async def version() -> tuple[int, ...] | None:
            line = await cli_version_line(str(options.cli_path), options.env, self.version_timeout_s)
            match = _CLI_VERSION.match(line)
            return tuple(map(int, match.groups())) if match else None

        found = await version()
        if not found or found < MIN_CLI:
            forget_cli()
            cli = resolve_cli()
            if cli != options.env["MOSHPIT_CHILD_CLI"]:  # the same file has just been asked
                options.env["MOSHPIT_CHILD_CLI"] = cli
                found = await version()
        if found and found >= MIN_CLI:
            return
        have = ".".join(map(str, found)) if found else "one whose version cannot be read"
        raise RuntimeError(f"moshpit needs claude CLI {'.'.join(map(str, MIN_CLI))} or later and would start {have}: "
                           "run `uv sync` in moshpit, or `claude update` for your own CLI")

    async def _require_key_in_use(self, options: ClaudeAgentOptions) -> None:
        if "ANTHROPIC_API_KEY" not in options.env:
            return
        # Asked with the settings of the run, so that the answer is about the same setup.
        ask = ("--setting-sources=", "--settings", str(options.settings), "auth", "status")
        out = await cli_version_line(str(options.cli_path), options.env, self.version_timeout_s, ask)
        try:
            said = json.loads(out)
        except ValueError:
            said = None
        if not isinstance(said, dict) or any(said.get(name) != value for name, value in _KEY_IN_USE.items()):
            raise RuntimeError(KEY_NOT_USED)

    def _active_on_session(self, session_id: str) -> bool:
        return any(s.handle.session_id == session_id and not s.closed for s in self._sessions.values())

    def _get(self, handle: RunHandle) -> _Session:
        return self._sessions[handle.run_id]

    async def send(self, handle: RunHandle, text: str) -> None:
        sess = self._get(handle)
        if sess.closed:
            raise RuntimeError("session is closed")
        if sess.turn and not sess.turn.done():
            raise RuntimeError("a turn is already running")
        self._start_turn(sess, text)

    async def answer(self, handle: RunHandle, request_id: str, decision: Decision) -> None:
        sess = self._get(handle)
        fut = sess.pending.get(request_id)
        if fut is None or fut.done():
            raise UnknownRequest(request_id)
        fut.set_result(decision)

    async def interrupt(self, handle: RunHandle) -> None:
        sess = self._get(handle)
        if sess.turn and not sess.turn.done():
            await sess.client.interrupt()

    async def stop(self, handle: RunHandle, reason: str = "stopped") -> None:
        """Interrupt, wait a short time, then end the process. Emits finished."""
        sess = self._get(handle)
        if sess.closed:
            return
        if sess.turn and not sess.turn.done():
            with contextlib.suppress(Exception):  # a hung CLI never answers: the SDK alone would wait 60 s
                await asyncio.wait_for(sess.client.interrupt(), timeout=STOP_GRACE_S)
            _, pending = await asyncio.wait({sess.turn}, timeout=STOP_GRACE_S)
            if pending:
                sess.turn.cancel()
                with contextlib.suppress(BaseException):
                    await sess.turn
        await self._close(sess, reason)

    async def _close(self, sess: _Session, reason: str) -> None:
        if sess.closed:
            return
        sess.closed = True
        for fut in sess.pending.values():
            if not fut.done():
                fut.set_result(Decision(False, "The run was stopped."))
        try:
            await asyncio.wait_for(sess.client.disconnect(), timeout=STOP_GRACE_S)
        except Exception:
            pass
        finally:  # also when the CLI left by itself: its background commands may still run
            if sess.space and not await sess.space.end():
                self._held[sess.spec.workdir] = sess.space
                reason = runspace.NOT_ENDED_REASON
                self._emit(sess, "error", kind="crashed", message=runspace.NOT_ENDED)
        self._emit(sess, "finished", exit_reason=reason)
        sess.queue.put_nowait(None)

    async def events(self, handle: RunHandle) -> AsyncIterator[WorkerEvent]:
        sess = self._get(handle)
        while True:
            ev = await sess.queue.get()
            if ev is None:
                return
            yield ev

    # events ----------------------------------------------------------------------------------

    def _emit(self, sess: _Session, event: str, **data: Any) -> None:
        sess.seq += 1
        sess.queue.put_nowait(WorkerEvent(sess.handle.run_id, sess.seq, now(), event, data))

    def _emit_started(self, sess: _Session, version: str | None = None) -> None:
        if not sess.started:
            sess.started = True
            self._emit(sess, "started", session_id=sess.handle.session_id, model=sess.spec.model,
                       version=version or self.version)

    def _start_turn(self, sess: _Session, text: str) -> None:
        sess.turn = asyncio.create_task(self._run_turn(sess, text))

    async def _run_turn(self, sess: _Session, text: str) -> None:
        try:
            await sess.client.query(text)
            async for msg in sess.client.receive_response():
                self._translate(sess, msg)
            self._emit_started(sess)
            self._emit_turn_end(sess, await self._context(sess))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._emit(sess, "error", kind="crashed", message=short_reason(f"{type(e).__name__}: {e}"))
            await self._close(sess, "crashed")

    async def _context(self, sess: _Session) -> dict | None:
        try:
            c = await sess.client.get_context_usage()
        except Exception:
            return None
        total, mx = c.get("totalTokens"), c.get("maxTokens")
        if total is not None and mx:
            return {"total_tokens": total, "max_tokens": mx, "fraction": total / mx}
        if c.get("percentage") is not None:
            return {"total_tokens": total, "max_tokens": mx, "fraction": c["percentage"] / 100}
        return None

    def _emit_turn_end(self, sess: _Session, context: dict | None) -> None:
        r = sess.last_result
        self._emit(sess, "turn_end", result=getattr(r, "result", None),
                   is_error=bool(getattr(r, "is_error", False)),
                   subtype=getattr(r, "subtype", "success"), context=context)
        sess.last_result = None

    def _translate(self, sess: _Session, msg: Any) -> None:
        if isinstance(msg, SystemMessage):
            if msg.subtype == "init":
                v = msg.data.get("claude_code_version")
                self._emit_started(sess, f"claude {v}" if v else None)
        elif isinstance(msg, AssistantMessage):
            self._emit_started(sess)
            self._note_call(sess, msg)
            if getattr(msg, "error", None) == "rate_limit":
                self._emit(sess, "error", kind="rate_limited", message="rate limit")
            for b in msg.content:
                if isinstance(b, TextBlock) and b.text:
                    failed = {"error": True} if getattr(msg, "error", None) else {}  # the API's error, not a reply
                    self._emit(sess, "assistant_text", text=b.text, **failed)
                elif isinstance(b, ToolUseBlock):
                    given = b.input
                    if b.name == browser_log.TOOL:
                        sess.browser_calls.add(b.id)
                        given = browser_log.logged_input(given)
                    self._emit(sess, "tool_call", id=b.id, name=b.name, input=given)
        elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
            for b in msg.content:
                if isinstance(b, ToolResultBlock):
                    said = _result_text(b.content)
                    if b.tool_use_id in sess.browser_calls:
                        said = browser_log.logged_result(said, bool(b.is_error))
                    self._emit(sess, "tool_result", id=b.tool_use_id, ok=not b.is_error, summary=said[:SUMMARY_LIMIT])
                    if b.is_error and _SANDBOX_DOWN.match(_summary(b.content)):  # ends the run, see _run_turn
                        raise SandboxUnavailable("the Bash sandbox did not start, so the run was stopped: check that "
                                                 "bubblewrap and socat work on this machine")
        elif isinstance(msg, RateLimitEvent):
            self._emit(sess, "rate_limit", **rate_limit_data(msg.rate_limit_info))
        elif isinstance(msg, ResultMessage):
            self._on_result(sess, msg)

    def _note_call(self, sess: _Session, msg: AssistantMessage) -> None:
        """One model call can arrive as several messages with the same id: count it once."""
        u = getattr(msg, "usage", None)
        if not u or getattr(msg, "parent_tool_use_id", None):
            return
        cid = msg.message_id or msg.uuid or f"n{len(sess.calls)}"
        n = (int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0),
             int(u.get("cache_read_input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0))
        if sess.calls.get(cid) == n:
            return
        sess.calls[cid] = n
        # progress of the running turn, for the run page only: usage is recorded when the turn ends
        self._emit(sess, "call_usage", call=cid, tokens_in=n[0], tokens_out=n[1], cache_read=n[2], cache_write=n[3])

    def _on_result(self, sess: _Session, msg: ResultMessage) -> None:
        u = msg.usage or {}
        ctxs, sess.calls = [i + r + w for i, _, r, w in sess.calls.values()], {}
        delta = 0.0
        if msg.total_cost_usd is not None:
            delta = max(0.0, msg.total_cost_usd - sess.cost_total)  # the CLI total is per session
            sess.cost_total = msg.total_cost_usd
        self._emit(sess, "usage", tokens_in=u.get("input_tokens", 0), tokens_out=u.get("output_tokens", 0),
                   cache_read=u.get("cache_read_input_tokens"), cache_write=u.get("cache_creation_input_tokens"),
                   cost_estimate=delta, cost_total=sess.cost_total, calls=len(ctxs), context_sum=sum(ctxs),
                   context_max=max(ctxs, default=0))
        if msg.is_error and msg.api_error_status == 429:
            self._emit(sess, "error", kind="rate_limited", message=msg.result or "rate limit")
        sess.last_result = msg

    # permission callback ---------------------------------------------------------------------

    async def _can_use_tool(self, sess: _Session, tool: str, tool_input: dict):
        if sess.spec.only_tools is not None and tool not in sess.spec.only_tools:  # not even a person may add one
            return PermissionResultDeny(message=ONLY_REFUSED)
        # Before any rule or question: no role, rule or person may open this computer to a run.
        if tool == netguard.NETWORK_TOOL and (why := await netguard.refusal(str(tool_input.get("host") or ""))):
            return PermissionResultDeny(message=why)
        if connectors.is_connector(tool):  # never through the gate: read tools for the fetcher, nothing else
            if sess.spec.connectors is not None and connectors.allowed(tool, sess.spec.connectors):
                return PermissionResultAllow()
            return PermissionResultDeny(message="Connector tools are read only, and only for the source fetcher.")
        if sess.spec.connectors is not None and tool.startswith("mcp__") and not tool.startswith("mcp__moshpit__"):
            return PermissionResultDeny(message="The source fetcher may use only moshpit and the connector read tools.")
        if sess.spec.main_checkout and (tool in EDIT_TOOLS or (
                tool == "Bash" and not read_only_bash(str(tool_input.get("command") or ""), sess.spec.workdir))):
            return PermissionResultDeny(message=MAIN_CHECKOUT_DENY)
        if tool in EDIT_TOOLS:
            path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
            return PermissionResultDeny(message=edit_refusal(sess.spec.workdir, path))
        if tool in READ_TOOLS:
            return PermissionResultDeny(message=READ_REFUSED)
        if tool == "Bash" and read_only_bash(str(tool_input.get("command") or ""), sess.spec.workdir):
            # Plain reads. The prefix makes the root-relative check true: the command runs in the worktree root.
            return PermissionResultAllow(updated_input=in_root(tool_input, sess.spec.workdir, _read_only(sess.spec)))
        if tool == "Bash" and sess.spec.mode == "plan":  # a rule covers one simple command inside the root, no more
            rule_ok = rule_allows(sess.spec.allowed_tools, str(tool_input.get("command") or ""), sess.spec.workdir)
        else:
            rule_ok = tool_allowed(sess.spec.allowed_tools, tool, tool_input)
        if tool.startswith("mcp__moshpit__") or tool in sess.always_allow or rule_ok:
            if tool == "Bash" and sess.spec.mode == "plan":  # a read-only role never depends on the shell's directory
                return PermissionResultAllow(updated_input=in_root(tool_input, sess.spec.workdir, clean=True))
            return PermissionResultAllow()
        data: dict[str, Any]
        if tool == "AskUserQuestion":
            kind, data = "question", {"questions": _questions(tool_input)}
        else:  # includes ExitPlanMode: the orchestrator maps it to the spec gate
            kind, data = "permission_request", {"tool": tool, "input": tool_input}
        request_id = uuid.uuid4().hex
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        sess.pending[request_id] = fut
        self._emit(sess, kind, request_id=request_id, **data)
        try:
            d: Decision = await fut
        finally:
            sess.pending.pop(request_id, None)
        if not d.allow:
            return PermissionResultDeny(message=d.message or "Refused.")
        if d.remember and tool != netguard.NETWORK_TOOL:  # there a yes is for one host, never for the tool
            sess.always_allow.add(tool)
        updated = {**tool_input, **d.updated_input} if d.updated_input else None
        if tool == "AskUserQuestion" and updated is not None:
            updated = _with_answers(tool_input, updated)
        if tool == "Bash" and sess.spec.mode == "plan":  # a command a human approves once also starts in the root
            updated = in_root(updated or tool_input, sess.spec.workdir, clean=True)
        return PermissionResultAllow(updated_input=updated)


def _with_answers(tool_input: dict, updated: dict) -> dict:
    """The CLI reads AskUserQuestion answers from `answers` (question text to answer), as
    checked in the M0 spike. The gate gives `answer`: a string for every question, or a dict."""
    if "answers" in updated or "answer" not in updated:
        return updated
    answer = updated.pop("answer")
    texts = [q.get("question", "") for q in tool_input.get("questions", [])]
    if isinstance(answer, dict):
        updated["answers"] = {t: str(answer.get(t, "")) for t in texts}
    else:
        updated["answers"] = {t: str(answer) for t in texts}
    return updated


def _questions(tool_input: dict) -> list[dict]:
    out = []
    for q in tool_input.get("questions", []):
        out.append({"text": q.get("question", ""), "multi": bool(q.get("multiSelect")),
                    "options": [o.get("label", "") for o in q.get("options") or []]})
    return out


def _result_text(content: Any) -> str:
    if isinstance(content, list):
        content = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
    return str(content or "")


def _summary(content: Any) -> str:
    return _result_text(content)[:SUMMARY_LIMIT]
