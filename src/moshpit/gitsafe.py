"""moshpit's own git calls.

Two layers live here.

The older one, `run`, `pinned` and `branch_sha`, runs git on a project repo or one of its task worktrees on the host. An
agent can change files in its worktree, and a git config or hook there would run a program on the host the next time
moshpit calls git. So these calls name the git dir themselves (GIT_DIR, GIT_COMMON_DIR: taken from the main repo's
registry of worktrees, never from the worktree's own `.git` file or `commondir`) and turn off fsmonitor and hooks.
Their callers are unchanged and so is their behaviour.

The hardened runner, `run_mirror`, `run_remote` and `run_agent`, is the one every host git call moves to. Its rules:
- the env is built from nothing (`fixed_env`), never filtered from the parent's;
- every call carries the fixed `-c` options (`fixed_options`) and the call is checked against an allow list
  (`guard_call`): per mode (and per operation in agent mode) a closed set of subcommands, and per subcommand the
  exact options, values and words it takes. What is not listed is refused;
- `mirror` and `remote` run on the host and only on the moshpit-owned mirror, which is checked on every call
  (`check_mirror`); `remote` also reaches the network through one pinned ssh (`ssh_command`);
- `agent` is the only mode that touches a repo an agent can write, and it runs inside the project-command sandbox;
  `fetch_import`, the one fetch, keeps that rule: its upload side runs in the same sandbox;
- git older than 2.43 is refused.

`run_as_person` is neither: only the fetch of an existing project uses it, with the person's own access and its own
options.
"""

import contextlib
import errno
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from moshpit import branchname, neutral
from moshpit import sandbox
from moshpit.privacy import DIFF_LIKE, NO_LFS_DOWNLOAD, NO_PROGRAMS, git_env, scrub_paths
from moshpit.safe_read import FileMissing, ReadError, make_dirs_under, read_bytes_under, read_text_safe, write_new_under


# ---------------------------------------------------------------- the options of a call on a repo


def _common_dir(path: Path | str) -> Path | None:
    """The common git dir of the repo or worktree that holds `path`, by the layout alone: no `commondir` file is read.
    None where there is no repo."""
    here = Path(path).resolve()
    for d in (here, *here.parents):
        dot = d / ".git"
        if dot.is_dir():
            return dot
        if dot.is_file():
            try:
                text = read_text_safe(dot, max_bytes=4096)
            except (OSError, ValueError):
                return None
            if not text.startswith("gitdir:"):
                return None
            gitdir = (d / text.removeprefix("gitdir:").strip()).resolve()
            common = gitdir.parent.parent  # <common>/worktrees/<id> is a worktree; a submodule's gitdir stands alone
            return common if gitdir.parent.name == "worktrees" and (common / "HEAD").is_file() else gitdir
    return None


# What moshpit's git calls still take from the user's global config: whose folders git may work in, and what decides
# whether a file of a checkout counts as changed or new, or which attributes it has. `git lfs install` writes its
# filter there.
GLOBAL_KEPT = ("safe.directory", "core.excludesfile", "core.attributesfile", "core.autocrlf", "core.eol", "core.safecrlf")


def _with_user_config(env: Mapping[str, str]) -> dict[str, str]:
    """`env` with the user's global config read again: for a call that only reads config."""
    return {k: v for k, v in env.items() if k != "GIT_CONFIG_GLOBAL"}


Entry = tuple[str, str, str, str | None]  # scope, origin, key, value; a key without a value has None


def _entries(repo: Path | str, env: Mapping[str, str]) -> list[Entry]:
    """Every entry of the config that git reads for `repo` with `env`, in git's order; none when git cannot read it."""
    # Every key is listed and filtered by the callers: a pattern of git can miss a name, by the locale.
    # `env` may read the user's config, which the call itself does not: a setting there must not decide what is listed.
    listed = _listed(Path(repo), env, "-c", "safe.bareRepository=all", "config", "--includes", "-z", "--list",
                     "--show-scope", "--show-origin")
    found: list[Entry] = []
    for scope, origin, entry in zip(listed[0::3], listed[1::3], listed[2::3], strict=False):  # the output ends in a NUL
        key, separator, value = entry.partition("\n")
        found.append((scope, origin, key, value if separator else None))
    return found


def _keep_global(repo: Path | str, env: dict[str, str], listed: list[Entry] | None = None) -> dict[str, str]:
    """Add to `env`, in git's order, the entries of the global config that `GLOBAL_KEPT` and the standard git-lfs filter
    name. They are read as git reads them for `repo`, so that an `includeIf` of the user still counts. They end up in
    command scope, which beats the repository's config: a key that the repository sets itself is left out. `listed`:
    the entries, when the caller has read them."""
    listed = _entries(repo, _with_user_config(env)) if listed is None else listed
    entries = [(scope, key, "true" if value is None else value) for scope, _, key, value in listed]
    # git reads `safe.directory` from no repository config, so none there can stand against the user's.
    own = {key for scope, key, _ in entries if scope in ("local", "worktree")} - {"safe.directory"}
    count = int(env.get("GIT_CONFIG_COUNT", "0"))  # `git_env` may have entries of its own
    for scope, key, value in entries:
        lfs = key.removeprefix("filter.lfs.") if key.startswith("filter.lfs.") else ""
        if scope == "global" and key not in own and (key in GLOBAL_KEPT or value in GIT_LFS.get(lfs, ()) or (
                lfs == "required" and value in ("true", "false"))):
            env[f"GIT_CONFIG_KEY_{count}"], env[f"GIT_CONFIG_VALUE_{count}"] = key, value
            count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
    return env


def host_env(repo: Path | str) -> dict[str, str]:
    """The env of a git call on a project repo or one of its worktrees: `git_env`, and the repo's own common git dir, so
    that no file inside the git dir picks it."""
    return _host_env(repo)[0]


def _host_env(repo: Path | str) -> tuple[dict[str, str], list[Entry]]:
    """`host_env`, and the config entries that git reads with it: both from one listing."""
    env = git_env()
    common = _common_dir(repo)
    if common:
        env["GIT_COMMON_DIR"] = str(common)
    listed = _entries(repo, _with_user_config(env))
    env = _keep_global(repo, env, listed)
    # Git does not read the global config with this env. A global config that git cannot read makes the whole listing
    # fail: the repo's own entries are then read without it, as they must still be checked.
    return env, [e for e in listed if e[0] != "global"] if listed else _entries(repo, env)


def no_programs(repo: Path | str, env: Mapping[str, str] | None = None) -> list[str]:
    """NO_PROGRAMS, and what depends on the repo: the switch-off of every hook that its config defines, and
    `ignore=dirty` for every submodule name that has an `ignore` setting, so that git stays out of the submodule. Git
    2.54 and later runs a config hook without a hook file. It goes off by its name: the switch of a whole event does not
    hold when the config also uses the event's name as a hook's name. `env` is that of the call (`host_env(repo)` by
    default). Raises GateError 409 for an entry of the repo's own config that moshpit does not accept."""
    if env is None:
        return _options(repo, *_host_env(repo))
    return _options(repo, env, _entries(repo, env))


def run_host(repo: Path | str, *args: str, before: Sequence[str] = (), **how: Any) -> subprocess.CompletedProcess:
    """`git <args>` on a project repo or one of its worktrees, output captured, with `no_programs` and `host_env` from
    one reading of the config. `before`: git options that go in front of the subcommand. `how` goes to `subprocess.run`."""
    env, entries = _host_env(repo)
    return subprocess.run(["git", "-C", str(repo), *_options(repo, env, entries), *before, *args], capture_output=True,
                          env=env, **how)


def _options(repo: Path | str, env: Mapping[str, str], entries: Sequence[Entry]) -> list[str]:
    """`no_programs`, from the config `entries` that git reads with `env`."""
    common = _common_dir(repo)
    here = Path(repo).resolve()
    root = common.parent if common and common.name == ".git" else here
    at = here.relative_to(root).as_posix() if here.is_relative_to(root) and here != root else ""
    hooks = _hook_names(Path(repo), entries, root, at)
    ignored = _ignore_names(Path(repo), env, entries)
    if len(ignored) > MAX_SUBMODULE_NAMES or sum(map(len, ignored)) > 100_000:  # one command line holds them all
        from moshpit.gates.errors import GateError
        raise GateError(409, "GIT_CONFIG_REFUSED", (
            f"moshpit does not run git here: more than {MAX_SUBMODULE_NAMES} submodule names have an `ignore` setting in "
            ".gitmodules and the git config, or the names are too long for one command."))
    # --config-env, not -c: a name may hold `=`, where -c would cut the key.
    return [*NO_PROGRAMS, *(f"--config-env=hook.{name}.enabled=MOSHPIT_OFF" for name in sorted(hooks)),
            *(f"--config-env=submodule.{name}.ignore=MOSHPIT_DIRTY" for name in sorted(ignored))]


MAX_SUBMODULE_NAMES = 500


def _read(repo: Path, env: Mapping[str, str], *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *NO_PROGRAMS, *args], capture_output=True, env=env)


def _listed(repo: Path, env: Mapping[str, str], *args: str) -> list[str]:
    r = _read(repo, env, *args)
    return os.fsdecode(r.stdout).split("\0") if r.returncode == 0 else []  # no key, no such file, or no repo yet


def _no_gitmodules_in_git(repo: Path, env: Mapping[str, str]) -> bool:
    """True when git says that neither the index nor HEAD has a `.gitmodules`; False also when it cannot tell (no commit
    yet, no repository). `:(top)` is the top of the tree wherever `repo` is in it, as `:.gitmodules` is."""
    r = _read(repo, {**env, "GIT_LITERAL_PATHSPECS": "0"}, "ls-files", "-z", "--with-tree=HEAD", "--",
              ":(top).gitmodules")
    return r.returncode == 0 and not r.stdout


def _ignore_names(repo: Path, env: Mapping[str, str], entries: Sequence[Entry]) -> set[str]:
    """Every submodule name with an `ignore` setting, wherever git may read one: the config (the user's too), and
    `.gitmodules` as a file, in the index and in HEAD. Refuses one in the index or HEAD that git cannot list: git
    still takes the names above the broken line."""
    def ignored(keys: Iterable[str]) -> set[str]:
        return {key[len("submodule."):-len(".ignore")] for key in keys
                if key.startswith("submodule.") and key.endswith(".ignore")}

    names = ignored(key for _, _, key, _ in entries)
    sources: list[tuple[str, ...]] = [("-f", ".gitmodules")] if os.path.lexists(repo / ".gitmodules") else []
    if not _no_gitmodules_in_git(repo, env):
        sources += [("--blob", ":.gitmodules"), ("--blob", "HEAD:.gitmodules")]
    for source in sources:
        r = _read(repo, env, "config", "-z", *source, "--list")
        if r.returncode != 0:
            if source[:1] == ("--blob",) and _read(repo, env, "rev-parse", "-q", "--verify", source[1]).returncode == 0:
                from moshpit.gates.errors import GateError
                raise GateError(409, "GIT_CONFIG_REFUSED", (
                    "moshpit does not run git here: git cannot read the `.gitmodules` in the "
                    f"{'index' if source[1].startswith(':') else 'last commit'}. Fix that file and commit it."))
            continue
        names |= ignored(entry.partition("\n")[0] for entry in os.fsdecode(r.stdout).split("\0"))
    return names


# The values of a filter that git-lfs itself writes. Any other filter, and any merge driver, is a program moshpit would
# start on the host.
GIT_LFS = {"clean": ("git-lfs clean -- %f",), "smudge": ("git-lfs smudge -- %f", "git-lfs smudge --skip -- %f"),
           "process": ("git-lfs filter-process", "git-lfs filter-process --skip")}
FOLDER_CONFIG_TIMEOUT = 20  # seconds to parse the config of an own task folder


def _refuse(code: str, why: str, at: str, scope: str, origin: str, key: str, value: str | None = None,
            advice: str = "") -> None:
    """Raise for the entry `key` of a repo's own config. `at` is the folder of that repo under the project, "" for the
    project itself. `value` picks the one entry of a key that has several. The message names no path but those of the
    entry and of that folder."""
    from moshpit.gates.errors import GateError
    file = Path(origin.removeprefix("file:"))
    pulled_in = not (file.name in ("config", "config.worktree") and ".git" in file.parts)
    note = f" The entry is in `{file.name}`, which an include.path pulls in." if pulled_in else ""
    if key.startswith("filter."):  # no removal command: without its filter a file that it encrypts is stored plain
        raise GateError(409, code, (
            f"moshpit does not support a project with this filter: the repository's own git config has {why}, "
            f"`{key}`{f', in the folder `{at}`' if at else ''}.{note} Only if the filter does not protect secrets: "
            "take it out of the attributes file, then remove its entries from the project's git config."))
    git = f"git -C {shlex.quote(at)} config" if at else "git config"
    if pulled_in:
        where = f"--file <path of {shlex.quote(file.name)}>"
    else:
        where = "--worktree" if scope == "worktree" else "--local"
    raise GateError(409, code, (
        f"moshpit does not run git here: the repository's own git config has {why}, `{key}`.{note} To remove it: "
        f"{git} {where} "
        + (f"--unset-all {shlex.quote(key)}" if value is None
           else f"--fixed-value --unset-all {shlex.quote(key)} {shlex.quote(value)}") + advice))


# Said with a merge driver. There is no other place to keep it: moshpit does not read the user's git config.
NO_DRIVER = ". Removed, it is off, and git uses its normal merge."


def _in_project_files(path: Path, root: Path) -> bool:
    """True when `path` is a file of the project at `root` that work in it can write: anything in the checkout, and in
    its git folder what belongs to a worktree or a submodule."""
    if not path.is_relative_to(root):
        return False
    parts = path.relative_to(root).parts
    return parts[:1] != (".git",) or parts[1:2] in (("worktrees",), ("modules",), ("info",))


def _check_entry(repo: Path, root: Path, at: str, scope: str, origin: str, key: str, value: str) -> None:
    def refuse(why: str, value: str | None = None, advice: str = "") -> None:
        _refuse("GIT_CONFIG_REFUSED", why, at, scope, origin, key, value, advice)

    if key.startswith("includeif."):
        _refuse("GIT_CONDITIONAL_INCLUDE", "a conditional include, which can give a task worktree other settings than "
                "the ones moshpit reads first", at, scope, origin, key)
    if key == "include.path":
        # Both as written and with its links followed: a link among the project's files can be pointed elsewhere.
        target = (repo / origin.removeprefix("file:")).parent / os.path.expanduser(value)
        if value.startswith("%(prefix)"):  # git expands it to its own install folder; moshpit does not
            refuse("an include that starts with `%(prefix)`", value)
        if any(_in_project_files(Path(p), root) for p in (os.path.normpath(target), os.path.realpath(target))):
            refuse("an include of a file among the project's files", value)
    kind, _, variable = key.rpartition(".")
    if kind.startswith("filter.") and variable in GIT_LFS and value not in GIT_LFS[variable]:
        refuse("a filter that is not git-lfs")
    if kind.startswith("merge.") and variable == "driver":
        refuse("a merge driver", advice=NO_DRIVER)
    # git-lfs, which moshpit lets run, starts the programs these name.
    lower = key.lower()
    if lower.startswith(("lfs.extension.", "lfs.customtransfer.")) or (
            lower.startswith("lfs.") and variable.lower() == "standalonetransferagent"):
        refuse("a git-lfs setting that names a program")


def _hook_names(repo: Path, entries: Sequence[Entry], root: Path, at: str) -> set[str]:
    """The names of the hooks in the config `entries` of `repo`. On the way each entry of its own config is checked
    (`_check_entry`); the user's own config is left alone."""
    names = set()
    for scope, origin, key, value in entries:
        if scope in ("local", "worktree"):
            _check_entry(repo, root, at, scope, origin, key, value or "")
        if key.startswith("hook.") and key.endswith(".event"):
            names.add(key[len("hook."):-len(".event")])
    return names


def _filters(text: str) -> Iterator[str]:
    """The filter names that the lines of an attributes file set, "" for `filter=`."""
    for line in text.removeprefix("\ufeff").split("\n"):
        line = line.strip(" \t\r")
        if not line.startswith("#"):
            # a quoted pattern may hold spaces, and git needs no blank after it
            line = re.sub(r'\A"(?:\\.|[^"\\])*"', "pattern ", line)
            yield from (word[7:] for word in re.split(r"[ \t\r]+", line)[1:] if word.startswith("filter="))


SYSTEM_ATTRIBUTES = Path("/etc/gitattributes")


def _own_attributes(repo: Path, env: Mapping[str, str]) -> Path | None:
    """The attributes file outside the tree, as git in `repo` picks it: `core.attributesFile` of the whole config (the
    project's too), else the XDG default."""
    r = _read(repo, env, "config", "--path", "--get", "core.attributesFile")
    if r.returncode == 1:  # not set
        config_home = env.get("XDG_CONFIG_HOME") or os.path.join(env.get("HOME", ""), ".config")
        value = os.path.join(config_home, "git", "attributes")
    else:
        r.check_returncode()
        value = os.fsdecode(r.stdout.removesuffix(b"\n"))
    path = repo / value  # git reads a relative value from the top of the checkout
    return None if not value or os.path.realpath(path) == os.devnull else path


def _system_attributes(repo: Path, env: Mapping[str, str]) -> Path:
    """The system's attributes file, as git names it (it depends on how git was built); an older git cannot."""
    r = _read(repo, env, "var", "GIT_ATTR_SYSTEM")
    return Path(os.fsdecode(r.stdout.removesuffix(b"\n"))) if r.returncode == 0 else SYSTEM_ATTRIBUTES


def _without_user_config(env: Mapping[str, str]) -> dict[str, str]:
    """`env` as an agent's git reads config: the user's and the system's are off, also the user's entries that
    `_keep_global` added after moshpit's own."""
    off = {**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    if "GIT_CONFIG_COUNT" in off:  # the push's env has no entries and stays without
        off["GIT_CONFIG_COUNT"] = NO_LFS_DOWNLOAD["GIT_CONFIG_COUNT"]
    return off


def _lfs_in_own_config(repo: Path, env: Mapping[str, str]) -> bool:
    """True when the repo's own config sets up git-lfs as `git lfs install --local` does, and no included file or
    worktree config turns `required` off. Without `required`, a git that cannot start git-lfs stores the file as it
    is."""
    def value(*args: str) -> bytes:
        r = _read(repo, env, "config", "--local", *args)
        return r.stdout.strip() if r.returncode == 0 else b""

    # the value git ends with for an agent
    effective = _read(repo, _without_user_config(env), "config", "--type=bool", "--get", "filter.lfs.required")
    return (value("--type=bool", "--get", "filter.lfs.required") == effective.stdout.strip() == b"true"
            and bool(value("--get", "filter.lfs.process") or value("--get", "filter.lfs.clean")))


def _lfs_env(repo: Path) -> dict[str, str]:
    """`host_env` for a read that decides about git-lfs, without the variables that would point git elsewhere."""
    env = {k: v for k, v in host_env(repo).items()
           if k not in _LOCATION_ENV and not k.startswith("GIT_TRACE")
           and k not in ("GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_EXEC_PATH")}
    common = _common_dir(repo)
    return {**env, "GIT_DIR": str(common)} if common else env


def lfs_set_up(repo: Path | str, env: Mapping[str, str] | None = None) -> bool:
    """True when the project's own config (with the files it includes and its worktree config) has a git-lfs filter
    entry. The user's config does not count. Raises ValueError when the config cannot be read."""
    repo = Path(repo)
    r = _read(repo, _without_user_config(env or _lfs_env(repo)), "config", "--get-regexp", r"^filter\.lfs\.")
    if r.returncode not in (0, 1):
        raise ValueError("the project's git config cannot be read")
    return r.returncode == 0


def uses_lfs(repo: Path | str, main_branch: str, commit: str | None = None,
             env: Mapping[str, str] | None = None) -> bool:
    """True when the project uses git-lfs, which moshpit does not push: it is set up (`lfs_set_up`), or an attributes
    file that the check at a run start reads names `lfs` (on `main_branch` and in `commit`, the one to be sent). Raises when
    it cannot tell. `env` is that of the git reads, for a caller with its own."""
    repo = Path(repo)
    if not os.path.lexists(repo / ".git"):  # no project repo here: the task push reads only the mirror
        return False
    if lfs_set_up(repo, env):
        return True
    env = env or _lfs_env(repo)
    tree = _read(repo, env, "config", "--show-scope", "--get-all", "attr.tree")
    if tree.returncode not in (0, 1) or any(line.startswith((b"local", b"worktree")) for line in tree.stdout.split(b"\n")):
        raise ValueError("the project's git attributes cannot be told")
    sources = _attribute_sources(repo, repo, env, main_branch, commit=commit)
    return any("lfs" in _filters(text) for _, text, _, _ in sources)


def _tree_files(repo: Path, branch: str, env: Mapping[str, str], *, shown: str | None = None, links: bool = False,
                limits: tuple[float, int] | None = None) -> Iterator[tuple[str, str]]:
    """(how to name it, text) of every `.gitattributes` committed on `branch`, which may be a full commit id; none
    when there is no such branch. With `shown`, `branch` is a full ref and `shown` names it. `links`: of a linked one
    too, its target the text, as git reads it once only the index holds it. `limits`: (seconds, bytes) for each git
    call that reads the tree."""
    def out(*args: str) -> bytes:  # plumbing that reads: no hook, filter or driver runs
        if limits:
            return run_bounded(repo, *args, timeout=limits[0], max_output=limits[1])
        r = _read(repo, env, *args)
        r.check_returncode()
        return r.stdout

    ref = branch
    if not _SHA_RE.fullmatch(branch):
        ref = branch if shown else f"refs/heads/{branch}"
        found = _read(repo, env, "show-ref", "--verify", "-q", ref)
        common = _common_dir(repo)
        if found.returncode == 1 and not (common and os.path.lexists(common / ref)):
            return  # no such branch; a ref that is there and cannot be read refuses
        found.check_returncode()
    for entry in out("ls-tree", "-r", "-z", "--full-tree", ref).split(b"\0"):
        meta, _, path = entry.partition(b"\t")
        # git reads no `.gitattributes` that is a link in the tree (mode 120000)
        if path.rpartition(b"/")[2] == b".gitattributes" and meta.startswith((b"100", b"120") if links else b"100"):
            yield (f"`{os.fsdecode(path)}` on `{shown or branch}`",
                   os.fsdecode(out("cat-file", "blob", os.fsdecode(meta.split()[2]))))


def _own_folder_files(top: Path) -> Iterator[tuple[str, str]]:
    """(how to name it, text) of every `.gitattributes` of the task folder `top` that has its own git dir, and of its
    `.git/info/attributes`. An agent can write that git dir, so no git runs in the folder: these are plain file reads
    that follow no link; a linked `.gitattributes` gives its target as the text, which git takes once it is staged. What
    only the folder's index holds is not seen here: the take-over checks the commit made from it. A repository inside
    the folder is read too."""
    if top.is_symlink():
        raise ReadError("the task folder is a link")

    def read(parts: Sequence[str], name: str) -> str:
        return read_bytes_under(top, parts, name, max_bytes=1_000_000).decode(errors="replace")

    def fail(error: OSError) -> None:  # without it `walk` passes over a folder it cannot list
        raise error

    for folder, dirs, files in os.walk(top, onerror=fail):
        dirs[:] = [d for d in dirs if d != ".git"]
        parts = Path(folder).relative_to(top).parts
        path = os.path.join(folder, ".gitattributes")
        shown = f"`{'/'.join((*parts, '.gitattributes'))}` in the task folder"
        if os.path.islink(path):  # one to a folder is listed in `dirs`
            yield shown, os.readlink(path)
        elif ".gitattributes" in files:
            yield shown, read(parts, ".gitattributes")
    with contextlib.suppress(FileMissing):
        yield "`.git/info/attributes` of the task folder", read((".git", "info"), "attributes")


def _folder_lfs_problem(repo: Path, top: Path) -> str | None:
    """Why the config of the task folder `top`, which has its own git dir, does not pass as holding the git-lfs entries
    of `LFS_ENTRIES`; None when it does. git gets the bytes of that one file, read following no link, and reads no other
    for it: a config that points to more config is refused."""
    data = read_bytes_under(top, (".git",), "config", max_bytes=1_000_000)
    try:
        r = subprocess.run(["git", "-C", str(repo), *NO_PROGRAMS, "config", "--file", "-", "--no-includes", "-z",
                            "--list"], input=data, capture_output=True, env=host_env(repo), check=True,
                           timeout=FOLDER_CONFIG_TIMEOUT)
    except subprocess.TimeoutExpired:
        return "where reading the task folder's git config takes too long."
    have = dict(entry.partition("\n")[::2] for entry in os.fsdecode(r.stdout).split("\0"))
    if any(key.startswith(("include.", "includeif.")) or key == "extensions.worktreeconfig" for key in have):
        return ("where the task folder's git config points to more config (`include`, `includeIf` or "
                "`extensions.worktreeConfig`), which moshpit does not read. The folder may hold work that is not yet in "
                "the project.")
    if (have.get("filter.lfs.required") == "true"
            and all(have.get(f"filter.lfs.{key}") in values for key, values in GIT_LFS.items())):
        return None
    return ("where the task folder has no git-lfs entries: agents would store large files without git-lfs and say "
            "nothing. It may have been made before the project set up git-lfs. The folder may hold work that is not "
            "yet in the project.")


def _is_repository(top: Path, env: Mapping[str, str], folder: str) -> bool:
    """True when `folder` holds a repository of its own, as git judges it; git does not enter one."""
    dot = os.path.join(folder, ".git")
    # without the task folder's own git dirs: with them git would judge `folder` by the project's objects and refs
    plain = {k: v for k, v in env.items() if k not in ("GIT_DIR", "GIT_COMMON_DIR")}
    return os.path.lexists(dot) and _read(top, plain, "rev-parse", "--resolve-git-dir", dot).returncode == 0


def _folder_files(top: Path, env: Mapping[str, str]) -> Iterator[tuple[str, str, str]]:
    """(how to name it, text, its folder) of every `.gitattributes` of the task folder `top`: the files in it,
    committed or not, and the staged one where the file is missing, which git then reads. As git, it follows no link
    and does not enter a repository inside."""
    seen = set()
    for folder, dirs, files in os.walk(top):
        if folder != str(top) and _is_repository(top, env, folder):
            dirs.clear()
            continue
        dirs[:] = [d for d in dirs if d != ".git"]
        path = Path(folder, ".gitattributes")
        if ".gitattributes" in files and stat.S_ISREG(path.lstat().st_mode):
            name = path.relative_to(top).as_posix()
            seen.add(name)
            yield (f"`{name}` in the task folder", read_text_safe(path, max_bytes=1_000_000, errors="replace"),
                   os.path.dirname(name))
    staged = _read(top, env, "ls-files", "-s", "-z")
    staged.check_returncode()
    for entry in staged.stdout.split(b"\0"):
        meta, _, raw = entry.partition(b"\t")
        name = os.fsdecode(raw)
        # unlike a tree's, a staged link is read too: git takes its target as the text
        if name.rpartition("/")[2] == ".gitattributes" and name not in seen:
            blob = _read(top, env, "cat-file", "blob", os.fsdecode(meta.split()[1]))
            blob.check_returncode()
            yield f"`{name}` staged in the task folder", os.fsdecode(blob.stdout), os.path.dirname(name)


def _never_added(top: Path, env: Mapping[str, str], folder: str) -> bool:
    """True when the agent's git adds nothing from `folder` of the task folder unless forced: it is ignored and holds
    nothing tracked (`check-ignore` calls a folder with a tracked file not ignored). The person's own exclude file
    does not count: the agent does not see it."""
    if not folder:
        return False
    plain = {k: v for k, v in _without_user_config(env).items() if k != "GIT_LITERAL_PATHSPECS"}  # check-ignore takes no literal mode
    ignored = _read(top, plain, "-c", f"core.excludesFile={os.devnull}", "check-ignore", "-q", f"./{folder}")
    if ignored.returncode == 1:  # not ignored
        return False
    ignored.check_returncode()
    return True


def _outside_file(path: Path) -> str:
    return read_text_safe(path, default="", max_bytes=1_000_000, errors="replace", follow_symlinks=True)


def _attribute_sources(repo: Path, folder: Path, env: Mapping[str, str], main_branch: str, branch: str | None = None,
                       commit: str | None = None, *, own_folder: Path | None = None,
                       incoming: tuple[str, str] | None = None,
                       limits: tuple[float, int] | None = None) -> Iterator[tuple[str, str, bool, str | None]]:
    """Every attributes file that counts for git in `folder` (the project `repo`, or a task folder of it): (how to name
    it, text, whether it is a file of this project, its folder when in the task folder, None for a file of an own task
    folder). `own_folder`: a task folder with its own git dir. `incoming`: (ref, shown name) of one more ref to read."""
    refs: list[tuple[str, str | None]] = [(one, None) for one in (main_branch, branch, commit) if one]
    if incoming:
        refs.append(incoming)
    for one, shown in refs:
        for name, text in _tree_files(repo, one, env, shown=shown, links=shown is not None, limits=limits):
            yield name, text, True, ""
    if own_folder:
        yield from ((name, text, True, None) for name, text in _own_folder_files(own_folder))
    if folder != repo:
        yield from ((name, text, True, sub) for name, text, sub in _folder_files(folder, env))
    common = _common_dir(repo)
    if common:  # git follows a link here, so this read does too
        yield "`.git/info/attributes`", _outside_file(common / "info" / "attributes"), True, ""
    own = _own_attributes(folder, env)
    if own:
        r = _read(folder, env, "config", "--show-scope", "--get", "core.attributesFile")
        whose = ("the file `core.attributesFile` names" if r.stdout.startswith((b"local", b"worktree"))
                 else "your own attributes file")
        yield f"`{scrub_paths(str(own))}` ({whose})", _outside_file(own), False, ""
    system = _system_attributes(folder, env)
    yield f"`{system}`", _outside_file(system), False, ""


def check_filters(repo: Path | str, main_branch: str, branch: str | None = None,
                  worktree: Path | str | None = None, *, own: bool = False,
                  incoming: tuple[str, str] | None = None, limits: tuple[float, int] | None = None) -> None:
    """Raise GateError 409 when an attributes file names a filter that an agent's git would skip without an error.
    The sandbox of agent Bash hides the user's config, and moshpit refuses a filter of the repo's own config other than
    git-lfs (`_check_entry`): so only git-lfs set up in the repo's own config is left. Read are `main_branch`, the
    task's `branch` and the files of its `worktree`, and what the config of the folder the agent works in adds.
    `own`: the worktree has its own git dir, which is not read with git (`_own_folder_files`); config is the project's,
    and in a project that sets up git-lfs the folder must have the entries too (`_folder_lfs_problem`).
    `incoming` is (ref, name) of commits not yet on a branch of the project. `limits` as in `_tree_files`."""
    from moshpit.gates.errors import GateError

    def refuse(why: str) -> None:
        why = why.encode(errors="replace").decode()  # a name or a text of the repo need not be UTF-8: the db needs it
        raise GateError(409, "GIT_FILTER_REFUSED", f"moshpit does not start in a project {why}")

    repo = Path(repo)
    try:
        folder, env = repo, host_env(repo)
        no_programs(repo, env)  # first: it refuses a config entry that moshpit does not run with
        if not own and worktree and os.path.isdir(worktree):
            folder, env = Path(worktree), pinned(repo, worktree)[1]
        r = _read(folder, env, "config", "-z", "--show-scope", "--get-all", "attr.tree")
        if r.returncode != 1:  # 1: not set
            r.check_returncode()
            if {b"local", b"worktree"} & set(r.stdout.split(b"\0")[0::2]):
                refuse("whose own git config sets `attr.tree`: git would read attributes from that tree, which moshpit "
                       "does not check. Remove `attr.tree` from the project's git config.")

        lfs_ready = _lfs_in_own_config(folder, env)
        for file, text, of_project, inside in _attribute_sources(
                repo, folder, env, main_branch, branch, incoming=incoming, limits=limits,
                own_folder=Path(worktree) if own and worktree and os.path.lexists(worktree) else None):
            for name in dict.fromkeys(_filters(text)):  # once each: a check may run git
                if name == "lfs":
                    # git-lfs only: a dependency in an ignored folder often ships such a file
                    if not lfs_ready and not _never_added(folder, env, inside or ""):
                        refuse(f"with a git filter it cannot run: `lfs`, named in {file}. The project's own git "
                               "config does not set up git-lfs, so agents would store these files without it and say "
                               "nothing. Run `git lfs install --local` in the project.")
                # `filter=` runs a filter only when the config has a section with the empty name
                elif name or _read(folder, _with_user_config(env), "config", "--get-regexp", r"^filter\.\.").returncode == 0:
                    scope = "" if of_project else " in any of your projects"
                    refuse(f"with a git filter it cannot run: `{name}`, named in {file}. Agents cannot run it, and "
                           f"git would skip it without an error. Only if the filter does not protect secrets{scope}: "
                           f"take `filter={name}` out of that file, then remove its entry from the project's own git "
                           "config, if there is one. Leave your user git config as it is. Only git-lfs works.")
        # whatever is named now: a run can add `lfs` attributes, and the folder would store those files as they are
        if own and lfs_ready and worktree and os.path.lexists(worktree):
            why = _folder_lfs_problem(repo, Path(worktree))
            if why:
                refuse(why)
    except (OSError, ValueError, subprocess.CalledProcessError):  # ValueError: a ReadError too
        refuse("whose git attributes it cannot read. Check the project's attributes files and `git fsck`.")


def check_add(repo: Path | str, env: Mapping[str, str], paths: Sequence[str]) -> None:
    """Raise GateError 409 when `git add -- <paths>` would take in a submodule: `add` looks into it, and no setting
    stops that."""
    listed = _listed(Path(repo), env, "ls-files", "-s", "-z", "--", *paths)
    taken = [e.partition("\t")[2] for e in listed if e.startswith("160000 ")]
    if taken:
        from moshpit.gates.errors import GateError
        raise GateError(409, "GIT_FAILED", (
            f"git add failed: `{taken[0]}` is a submodule, and moshpit does not add one. Commit it yourself."))


# ---------------------------------------------------------------- the older pinned calls


def _locate(repo: Path | str, cwd: Path | str | None = None) -> tuple[Path, Path]:
    """(git dir, common dir) of `cwd` (the main repo `repo` when None, else one of its worktrees), from the main repo's
    registry (`registered_gitdir`, which refuses a symlinked `.git` or registry and compares dirs by identity).
    Raises ValueError for a directory the repo does not list as one of its worktrees."""
    return registered_gitdir(repo, cwd), Path(repo).resolve() / ".git"


def pinned(repo: Path | str, cwd: Path | str | None = None) -> tuple[list[str], dict[str, str]]:
    """(leading git args, env) for a git call in `cwd` (the main repo `repo` when None, else one of its worktrees).
    Raises ValueError for a directory the repo does not list as one of its worktrees."""
    gitdir, common = _locate(repo, cwd)
    env = git_env()
    env.update(GIT_DIR=str(gitdir), GIT_COMMON_DIR=str(common))
    env = _keep_global(repo, env)
    return no_programs(cwd or repo, env), env


def registered_gitdir(repo: Path | str, cwd: Path | str | None = None) -> Path:
    """The git dir of `cwd` as the main repo `repo` records it: `<repo>/.git` for the main checkout (`cwd` None or the
    repo), else the `<repo>/.git/worktrees/<id>` whose `gitdir` file points back at `cwd`. Read from the main repo's
    registry, never from the worktree's own `.git` file; the dirs are compared by identity (device and inode), so
    another spelling of a path is no way round. A `.git`, a `worktrees` or a `worktrees/<id>` that is a symlink is never
    accepted: it could lead to another repo's git dir. Raises ValueError for a dir the repo does not list as a
    worktree."""
    repo = Path(repo).resolve()
    common = repo / ".git"
    if common.is_symlink() or not common.is_dir():
        raise ValueError(f"{repo} is not the main checkout of a repo")
    here = repo if cwd is None else Path(cwd).resolve()
    if here == repo:
        return common
    try:
        want = os.stat(here)
    except OSError:
        raise ValueError(f"{here} is not a worktree of {repo}") from None
    registry = common / "worktrees"
    if registry.is_symlink():  # a link could lend the project another repo's list of worktrees
        raise ValueError(f"{here} is not a worktree of {repo}")
    for d in sorted(registry.glob("*")):
        if d.is_symlink():
            continue
        try:
            recorded = read_text_safe(d / "gitdir", max_bytes=4096).strip()
            st = os.stat(Path(recorded).parent)
        except (OSError, ValueError):
            continue
        if (st.st_dev, st.st_ino) == (want.st_dev, want.st_ino):
            return d
    raise ValueError(f"{here} is not a worktree of {repo}")


def branch_sha(repo: Path | str, branch: str) -> str:
    """The commit `refs/heads/<branch>` of the main repo `repo` points at, as a full id, through a pinned call (never
    a git started in an agent's worktree). Raises GateError 409 for a bad name, a missing branch or a non-commit."""
    from moshpit.gates.errors import GateError
    if not branch or branch.startswith("-"):
        raise GateError(409, "GIT_FAILED", f"'{branch[:60]}' is not a branch name")
    r = run(repo, "show-ref", "--verify", "--hash", f"refs/heads/{branch}")
    sha = r.stdout.strip()
    if r.returncode != 0 or not sha:
        raise GateError(409, "GIT_FAILED", f"git show-ref failed: {(r.stderr or r.stdout).strip()}")
    if run(repo, "rev-parse", "--verify", f"{sha}^{{commit}}").stdout.strip() != sha:
        raise GateError(409, "GIT_FAILED", f"'{branch[:60]}' does not point at a commit")
    return sha


def run(repo: Path | str, *args: str, cwd: Path | str | None = None, text: bool = True,
        check: bool = False, input: str | None = None,
        env_extra: dict | None = None) -> subprocess.CompletedProcess:
    """`git <args>` in `cwd` (default: the repo), pinned as above. Output is captured. `env_extra` is moshpit's own, set
    over the pinned one (a scratch index)."""
    pre, env = pinned(repo, cwd)
    env = env | (env_extra or {})
    return subprocess.run(["git", "-C", str(cwd or repo), *pre, *args], capture_output=True, text=text, env=env,
                          check=check, input=input)


# What `git rev-parse --local-env-vars` lists and git_env keeps, and the namespace: inherited, they would point the
# calls of `run_new` at another index, object store or set of refs.
_LOCATION_ENV = frozenset({"GIT_CONFIG", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                           "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_GRAFT_FILE", "GIT_REPLACE_REF_BASE", "GIT_PREFIX",
                           "GIT_SHALLOW_FILE", "GIT_NAMESPACE"})


def run_new(git_dir: Path, *args: str, work_tree: Path | None = None,
            input: str | None = None, errors: str | None = None) -> subprocess.CompletedProcess:
    """`git <args>` on a git dir that moshpit is making and no agent can write yet: never call it on one later. The git
    dir is named, so git cannot go up to the project's when it is not there yet."""
    env = {k: v for k, v in git_env().items() if k not in _LOCATION_ENV}
    env.update(GIT_DIR=str(git_dir), GIT_COMMON_DIR=str(git_dir))
    if work_tree:
        env["GIT_WORK_TREE"] = str(work_tree)
    cwd = work_tree or git_dir.parent
    return subprocess.run(["git", "-C", str(cwd), *no_programs(cwd, env), *args], capture_output=True, text=True,
                          errors=errors, env=env, input=input)


# ---------------------------------------------------------------- git-lfs

# What `git lfs install --local` writes: the entries of a task folder.
LFS_ENTRIES = (*((key, values[0]) for key, values in GIT_LFS.items()), ("required", "true"))
# For a checkout on the host: git-lfs, also one of the user's own config, is not started and pointers stay. git-lfs
# links an object of the project into a new git dir, and a run of the task could then change the project's copy.
NO_LFS_FILTER = ("-c", "filter.lfs.clean=", "-c", "filter.lfs.smudge=", "-c", "filter.lfs.process=",
                 "-c", "filter.lfs.required=false")


def run_lfs(repo: Path, git_dir: Path, work_tree: Path, *args: str, timeout: float) -> "sandbox.RunResult":
    """`git lfs <args>` for a task folder that is being made, in the sandbox: no network, and of the project only its
    objects and LFS objects, read only. git-lfs finds the latter through the folder's alternates, and copies them."""
    common = repo / ".git"
    return sandbox.run_project_command(
        ["git", f"--git-dir={git_dir}", f"--work-tree={work_tree}", "lfs", *args], kind="git", cwd=work_tree,
        timeout=timeout, ro=[common / "objects", common / "lfs" / "objects"], rw=[git_dir])


# Not `\b`: it also matches after each `-`, and a long value then takes minutes. NUL ends an entry of `config -z`.
_USERINFO = re.compile(r"(?<![a-z0-9+-])([a-z][a-z0-9+-]*)://([^/\s\0]+)@", re.I)


def remote_token(repo: Path | str) -> bool:
    """Does an address in the repo's git config, in any key or value, hold a password or token? A user name alone is
    none, except a long one over HTTP: that is how a token without a user is written. False when the config cannot be
    read, or has a conditional include, where `run` refuses."""
    from moshpit.gates.errors import GateError
    try:
        r = run(repo, "config", "--local", "-z", "--list", text=False)
    except (OSError, ValueError, GateError):
        return False
    return any(user.partition(":")[2] or (scheme.lower() in ("http", "https") and len(user) >= 20)
               for scheme, user in _USERINFO.findall(os.fsdecode(r.stdout)))


# ---------------------------------------------------------------- the hardened runner

SSH = "/usr/bin/ssh"             # a test seam: only tests set it (a fake ssh)
EXTRA_PROTOCOLS: tuple[str, ...] = ()  # a test seam: only tests set it, to ("file",) for file:// remotes
MIN_GIT = (2, 43)                # the oldest git the tests run on
FIXED_PATH = "/usr/bin:/bin"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
KNOWN_PROTOCOLS = ("ssh", "file")
MODES = ("mirror", "remote", "agent")

# On every call, before the subcommand. A repo's own config cannot turn any of them back on: -c beats it.
FIXED_C = ("core.fsmonitor=", "core.hooksPath=/dev/null", "gc.auto=0", "maintenance.auto=false", "core.pager=cat",
           "credential.helper=", "core.attributesFile=/dev/null", "protocol.allow=never",
           # no helper program runs on bytes an agent wrote (a signature in a commit): git finds none to start
           "gpg.program=/bin/false", "gpg.ssh.program=/bin/false", "gpg.x509.program=/bin/false")

_SUBCOMMAND = re.compile(r"[a-z][a-z0-9-]*\Z")
_VERSION = re.compile(r"git version (\d+)\.(\d+)")


class RunnerError(Exception):
    """A call the runner refused to make."""


class ArgRefused(RunnerError):
    """A caller passed an argument the runner does not allow."""


class GitTooOld(RunnerError):
    """git is older than MIN_GIT, or its version cannot be read. The text is one of runner's own sentences: it holds a
    version number and nothing else, and `reason` is what to show."""

    @property
    def reason(self) -> str:
        return str(self.args[0])


class MirrorRefused(RunnerError):
    """The mirror fails its check: no host call runs on it. `category` is a fixed word (symlink, owner_or_mode,
    commondir, alternates, grafts, shallow, attributes, replace, missing, unreadable): callers use it and never parse
    the message."""

    def __init__(self, message: str, category: str | None = None):
        super().__init__(message)
        self.category = category


class SshPathRefused(RunnerError):
    """The known_hosts path or the key path holds a character that ssh cannot take."""
    TEXT = 'the data folder or deploy key path holds a double quote, a line break or "${", which ssh cannot take'

    def __init__(self) -> None:
        super().__init__(self.TEXT)


class KeyFileRefused(RunnerError):
    """The deploy key is not a file ssh can be given: no network call runs."""
    TEXT = "the deploy key must be a readable plain file that only its owner can reach, named by its absolute path"

    def __init__(self) -> None:
        super().__init__(self.TEXT)


class HostKeyNotTrusted(RunnerError):
    """No pinned known_hosts file for this remote: no network call runs."""

    category = "host_key"


class SandboxUnavailable(RunnerError):
    """No sandbox here, so no agent-mode call runs."""


# These texts are constants: an error never carries an argv, a URL, a path or git's output.
class RunnerTimeout(RunnerError):
    """A call ran past its time limit (the whole process group was killed)."""
    TEXT = "git ran longer than its time limit"

    def __init__(self) -> None:
        super().__init__(self.TEXT)


class OutputTooLarge(RunnerError):
    """A call wrote more output than its cap (the whole process group was killed)."""
    TEXT = "git wrote more output than the limit allows"

    def __init__(self) -> None:
        super().__init__(self.TEXT)


class AgentRepoRefused(RunnerError):
    """The agent repo is not a checkout, or the directory is no worktree the repo lists."""
    TEXT = "the agent repo or worktree is not one that moshpit knows"

    def __init__(self) -> None:
        super().__init__(self.TEXT)


class PackTooLarge(RunnerError):
    """An import sent more than IMPORT_MAX_BYTES: the upload was stopped."""
    TEXT = "the project repo's history is larger than the import limit"

    def __init__(self) -> None:
        super().__init__(self.TEXT)


class ScratchRefused(RunnerError):
    """A scratch dir the caller named is not an empty private directory of this user."""


def fixed_env(mode: str, git_dir: Path | str, scratch: Path | str, *, common_dir: Path | str | None = None,
              ssh_command: str | None = None) -> dict[str, str]:
    """The env of a git child, built from nothing. `scratch` is an empty moshpit dir: HOME and TMPDIR. Only `remote`
    gets `ssh_command`, only `agent` gets `common_dir`, and only the host modes get GIT_ATTR_SOURCE (the empty tree:
    no .gitattributes applies)."""
    if mode not in MODES:
        raise ValueError(f"unknown mode: {mode}")
    if (mode == "remote") != (ssh_command is not None):
        raise ValueError("an ssh command goes with remote mode and nothing else")
    env = {"PATH": FIXED_PATH, "LANG": "C.UTF-8", "LC_ALL": "C", "HOME": str(scratch), "TMPDIR": str(scratch),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1", "GIT_DIR": str(git_dir), **NO_LFS_DOWNLOAD}
    if mode == "agent":
        if common_dir is None:
            raise ValueError("agent mode pins the common dir too")
        env["GIT_COMMON_DIR"] = str(common_dir)
    else:
        env["GIT_ATTR_SOURCE"] = EMPTY_TREE
    if ssh_command is not None:
        env["GIT_SSH_COMMAND"] = ssh_command
    return env


def fixed_options(protocols: Sequence[str] = ()) -> list[str]:
    """The leading `-c` options of every call: the fixed ones, then every protocol is denied but the ones named."""
    for p in protocols:
        if p not in KNOWN_PROTOCOLS:
            raise ValueError(f"protocol {p!r} cannot be allowed")
    out: list[str] = []
    for o in (*FIXED_C, *(f"protocol.{p}.allow=always" for p in protocols)):
        out.extend(["-c", o])
    return out


# ---- the allow list. A call is allowed when its subcommand is in the mode's closed set and every token after it is
# listed for that subcommand: an exact flag, an exact `--name=value` or `-x value` whose value fits its pattern, or a
# positional word that fits its pattern. There is no "refuse these" set and no prefix rule: a token that is not listed
# is refused, so a new git option is refused until a row names it. Refs, paths, remote URLs and refspecs are placed by
# the runner and checked by their own rule per subcommand.

# Every pattern below is a grammar of what may appear (a name is dotted segments, a dot never first, last or doubled,
# and a name never starts with `-`): there is no "except" clause anywhere, so a spelling nobody thought of is refused.
_SHA = r"[0-9a-f]{40}"
_SEG = branchname.SEG                                                   # one name segment: a ref part, a task id
_PSEG = r"\.?[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*"                    # one path segment (`.git` fine, `..` no)
_WORD = rf"{_SEG}(?:/{_SEG})*/?"
_TASK_ID = _SEG
_NUM = re.compile(r"[0-9]{1,4}")
# A format value is literal text and a short list of placeholders. Placeholders that run a helper (`%G*`, signature
# verification), read a body, a note or a reflog, or take arguments are not listed, so they are refused.
_LITERAL = r"[A-Za-z0-9_,.:/ -]"
_LOG_PLACEHOLDER = r"%(?:H|h|T|P|s|an|ae|at|cn|ce|ct|d|D|n|x00)"
_REF_PLACEHOLDER = r"%\((?:refname|objectname|objecttype|upstream)\)"
_LOG_FORMAT = re.compile(rf"(?:{_LOG_PLACEHOLDER}|{_LITERAL}){{1,80}}")
_REF_FORMAT = re.compile(rf"(?:{_REF_PLACEHOLDER}|{_LITERAL}){{1,80}}")
_MESSAGE = re.compile(r"[ -,.-~][ -~]{0,199}")   # printable ASCII, not starting with `-`
_SHA_RE = re.compile(_SHA)
_RANGE = re.compile(rf"{_SHA}\.\.{_SHA}")
_REFNAME = re.compile(_WORD + r"(?:\^\{(?:commit|tree)\})?")
_LOCAL_REF = re.compile(r"refs/(?:heads|moshpit)/" + _WORD)
_INCOMING = re.compile(rf"refs/moshpit/incoming/{_SEG}")
_SCRATCH = re.compile(rf"refs/moshpit/(?:incoming/{_SEG}|holding/main|forge/main|compared/main)")  # the only refs ever deleted
_NOT_SHA = re.compile(rf"\^{_SHA}")
_FORGE_SPEC = re.compile(rf"refs/heads/{_SEG}(?:/{_SEG})*:refs/moshpit/forge/main")  # one branch, no `+`
_HEAD = re.compile(r"HEAD")
_PRUNE = re.compile(r"(?:now|[0-9]{1,3}\.(?:days?|hours?|minutes?)\.ago)")
_USER = r"[A-Za-z0-9_][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*"
_HOST = r"[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9-]+)*"
_USEG = r"[A-Za-z0-9_~-]+(?:\.[A-Za-z0-9_~-]+)*"
_SSH_URL = re.compile(rf"ssh://(?:{_USER}@)?{_HOST}(?::[0-9]{{1,5}})?(?:/{_USEG})+")
_SCP_URL = re.compile(rf"{_USER}@{_HOST}:{_SEG}(?:/{_SEG})*")
_FILE_URL = re.compile(rf"file://(?:/{_PSEG})+")
_TASK_PATTERN = re.compile(rf"refs/heads/task/(?:\*|{_TASK_ID})")
_PUSH_SPEC = re.compile(rf"(?:{_SHA}|refs/heads/task/{_TASK_ID}):refs/heads/task/{_TASK_ID}")
_PLAN_SPEC = re.compile(rf"{_SHA}:refs/heads/{branchname.PLAN}")  # from a commit id only
_BRANCH = re.compile(rf"task/{_TASK_ID}")
_ABS_PATH = re.compile(rf"(?:/{_PSEG})+")
_PATH = re.compile(rf"\.?[A-Za-z0-9_+][A-Za-z0-9_+-]*(?:\.[A-Za-z0-9_+-]+)*(?:/{_PSEG})*")  # first char never `-`
_MAX_TOKEN = 500


def _refs_names(refs: Sequence[str], protocols: Sequence[str]) -> None:
    for r in refs:
        if not _REFNAME.fullmatch(r):
            raise ArgRefused("a ref is not a plain ref name")


def _refs_log(refs: Sequence[str], protocols: Sequence[str]) -> None:
    """Plain names, or one range of two full shas: the commits of the second that the first does not have."""
    if not (len(refs) == 1 and _RANGE.fullmatch(refs[0])):
        _refs_names(refs, protocols)


def _refs_none(refs: Sequence[str], protocols: Sequence[str]) -> None:
    if refs:
        raise ArgRefused("this call takes no refs")


def _url_ok(url: str, protocols: Sequence[str]) -> bool:
    if _SSH_URL.fullmatch(url) or _SCP_URL.fullmatch(url):
        return "ssh" in protocols
    return "file" in protocols and bool(_FILE_URL.fullmatch(url))


def _refs_ls_remote(refs: Sequence[str], protocols: Sequence[str]) -> None:
    head, _, name = refs[1].partition("refs/heads/") if len(refs) == 2 else ("", "", "")
    one_main = len(refs) == 2 and not head and branchname.refusal(name) is None
    if not refs or not _url_ok(refs[0], protocols) or not (
            one_main or all(_TASK_PATTERN.fullmatch(p) for p in refs[1:])):
        raise ArgRefused("ls-remote takes an allowed remote URL and task branch patterns, or one main branch")


def _refs_push(refs: Sequence[str], protocols: Sequence[str]) -> None:
    if len(refs) < 2 or not _url_ok(refs[0], protocols) or not all(
            _PUSH_SPEC.fullmatch(s) or _PLAN_SPEC.fullmatch(s) for s in refs[1:]):
        raise ArgRefused("push takes an allowed remote URL and `<sha>:refs/heads/task/<id>` or `plan/<n>` refspecs")


def _refs_fetch(refs: Sequence[str], protocols: Sequence[str]) -> None:
    if len(refs) != 2 or not _url_ok(refs[0], protocols) or not _FORGE_SPEC.fullmatch(refs[1]):
        raise ArgRefused("fetch takes an allowed remote URL and the forge main refspec")


class _Sub:
    """What one subcommand accepts after its name. The refs slot is closed unless the row names a grammar for it."""

    def __init__(self, *, flags: Sequence[str] = (), eq: dict[str, re.Pattern] | None = None,
                 sep: dict[str, re.Pattern] | None = None, words: Sequence[re.Pattern] = (), need: Sequence[str] = (),
                 refs=_refs_none, paths: bool = False, shapes: Sequence[Sequence[re.Pattern]] = ()) -> None:
        self.flags, self.eq, self.sep = frozenset(flags), eq or {}, sep or {}
        self.words, self.need, self.refs, self.paths = tuple(words), frozenset(need), refs, paths
        self.shapes = tuple(tuple(s) for s in shapes)

    def check(self, rest: Sequence[str]) -> None:
        if self.shapes:  # a fixed token sequence: every token has its own pattern
            if not any(len(s) == len(rest) and all(p.fullmatch(t) for p, t in zip(s, rest, strict=True))
                       for s in self.shapes):
                raise ArgRefused("the arguments are not an allowed shape for this subcommand")
            return
        seen: set[str] = set()
        words = 0
        i = 0
        while i < len(rest):
            t = rest[i]
            i += 1
            if t in self.flags:
                seen.add(t)
            elif t in self.sep:
                if i >= len(rest) or not self.sep[t].fullmatch(rest[i]):
                    raise ArgRefused(f"{t} needs an allowed value")
                i += 1
            elif t.startswith("-"):
                name, eq, value = t.partition("=")
                if not eq or name not in self.eq or not self.eq[name].fullmatch(value):
                    raise ArgRefused("an option is not allowed here")
            elif words < len(self.words) and self.words[words].fullmatch(t):
                words += 1
            else:
                raise ArgRefused("an argument is not allowed here")
        if not self.need <= seen:
            raise ArgRefused(f"this call needs {', '.join(sorted(self.need - seen))}")


_FETCH_FLAGS = ("--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-gc",
                "--no-auto-maintenance")
_FSCK = ("-c", "transfer.fsckObjects=true", "-c", "fetch.fsckObjects=true", "-c", "submodule.recurse=false")
_DIFF_FLAGS = ("--stat", "--name-only", "--name-status", "--no-color", "-p")
_SUBS_MIRROR: dict[str, _Sub] = {
    "rev-parse": _Sub(flags=("--verify", "--quiet", "--is-bare-repository", "--abbrev-ref"), words=(_HEAD,),
                      refs=_refs_names),
    "cat-file": _Sub(flags=("-p", "-t", "-s", "-e"), refs=_refs_names),
    "log": _Sub(flags=("--oneline", "-p", "--no-color", "--name-only", "--name-status", "--stat",
                       "-m", "--text", "--no-renames", "-U0"),  # the last four: the push scan reads every added byte
                eq={"--format": _LOG_FORMAT, "--max-count": _NUM}, sep={"-n": _NUM}, paths=True, refs=_refs_log),
    "rev-list": _Sub(shapes=((re.compile("--count"), _SHA_RE), (re.compile("--count"), _SHA_RE, _NOT_SHA))),
    "merge-base": _Sub(shapes=((re.compile("--is-ancestor"), _SHA_RE, _SHA_RE),
                               (_SHA_RE, _SHA_RE))),  # the plain form: do two commits share history
    "show": _Sub(flags=("--stat", "-p", "--no-color", "--name-only", "--oneline"), eq={"--format": _LOG_FORMAT},
                 refs=_refs_names),
    "diff": _Sub(flags=_DIFF_FLAGS, paths=True, refs=_refs_names),
    "diff-tree": _Sub(flags=("-r", "--name-only", "--name-status", "--root"), refs=_refs_names),
    "hash-object": _Sub(flags=("--no-filters", "-w", "--stdin"), need=("--no-filters",), refs=_refs_none),
    "write-tree": _Sub(refs=_refs_none),
    "mktree": _Sub(refs=_refs_none),
    "commit-tree": _Sub(sep={"-m": _MESSAGE, "-p": _SHA_RE}, refs=_refs_names),
    "update-ref": _Sub(shapes=(  # these words only: no refs slot
        (_LOCAL_REF, _SHA_RE), (_LOCAL_REF, _SHA_RE, _SHA_RE),
        (re.compile("-d"), _SCRATCH),  # moshpit's own passing refs: never a branch
    )),
    "merge-tree": _Sub(flags=("--write-tree", "-z"), refs=_refs_names),
    "gc": _Sub(flags=("--quiet",), eq={"--prune": _PRUNE}),
    "for-each-ref": _Sub(eq={"--format": _REF_FORMAT}, refs=_refs_names),
    "symbolic-ref": _Sub(words=(_HEAD,)),
    "fsck": _Sub(flags=("--strict",)),
    # No fetch (the forge's is in remote mode), no clone, no pull: host git never reads an agent repo (an upload-pack on it follows its alternates).
    # Agent commits come in only through `fetch_import`, whose upload side runs in the sandbox.
}
_SUBS_REMOTE: dict[str, _Sub] = {
    "ls-remote": _Sub(flags=("--refs",), refs=_refs_ls_remote),
    "push": _Sub(refs=_refs_push),
    "fetch": _Sub(flags=_FETCH_FLAGS, need=_FETCH_FLAGS, refs=_refs_fetch),  # the forge's main into the mirror
}
# Agent mode: the operation (the spec 4.1 table) picks the subcommands, and below, the mounts.
_SUBS_AGENT: dict[str, dict[str, _Sub]] = {
    "read_head": {
        "rev-parse": _Sub(flags=("--verify", "--quiet", "--abbrev-ref"), words=(_HEAD,), refs=_refs_names),
    },
    "worktree": {
        "worktree": _Sub(shapes=(
            (re.compile("add"), re.compile("-b"), _BRANCH, _ABS_PATH, _REFNAME),
            (re.compile("remove"), _ABS_PATH),
        ), refs=_refs_none),
        "branch": _Sub(shapes=((re.compile("-D"), _BRANCH),), refs=_refs_none),
    },
    "upload": {  # the upload side of an import, on the clone's own git dir and no other
        "upload-pack": _Sub(shapes=((re.compile("--strict"), re.compile(r"\.git")),)),
    },
}
OPERATIONS = tuple(_SUBS_AGENT)


def allowed_subcommands(mode: str, operation: str | None = None) -> tuple[str, ...]:
    """The closed set of subcommands a mode (and, in agent mode, an operation) runs. Raises ArgRefused for an unknown
    mode or operation."""
    if mode == "mirror":
        return tuple(_SUBS_MIRROR)
    if mode == "remote":
        return tuple(_SUBS_REMOTE)
    if mode == "agent" and operation in _SUBS_AGENT:
        return tuple(_SUBS_AGENT[operation])
    raise ArgRefused("unknown mode or operation")


def guard_call(mode: str, args: Sequence[str], *, refs: Sequence[str] = (), paths: Sequence[str] = (),
               protocols: Sequence[str] = (), operation: str | None = None) -> None:
    """Allow a call or refuse it. `args` are the subcommand and its options; `refs` and `paths` are what the runner
    places after them. Anything not on the mode's list is refused (see the allow list above). Raises ArgRefused."""
    table = _SUBS_AGENT.get(operation or "") if mode == "agent" else {"mirror": _SUBS_MIRROR, "remote": _SUBS_REMOTE}.get(mode)
    if table is None:
        raise ArgRefused("unknown mode or operation")
    if not args or any(not isinstance(a, str) or len(a) > _MAX_TOKEN for a in (*args, *refs, *paths)):
        raise ArgRefused("an argument is not a plain string")
    sub = table.get(args[0]) if _SUBCOMMAND.fullmatch(args[0]) else None
    if sub is None:
        raise ArgRefused("this subcommand is not allowed here")
    if mode == "remote":
        protocols = ("ssh", *EXTRA_PROTOCOLS)
    if mode != "remote" and tuple(protocols):
        raise ArgRefused("this call takes no protocols")
    sub.check(args[1:])
    sub.refs(refs, protocols)
    if paths and not sub.paths:
        raise ArgRefused("this call takes no paths")
    if not all(_PATH.fullmatch(p) for p in paths):
        raise ArgRefused("a path is not a plain relative path")


def _build(prog: str, mode: str, args: Sequence[str], refs: Sequence[str], paths: Sequence[str],
           protocols: Sequence[str], operation: str | None = None) -> list[str]:
    guard_call(mode, args, refs=refs, paths=paths, protocols=protocols, operation=operation)
    sub, rest = args[0], list(args[1:])
    if sub in DIFF_LIKE:
        rest = ["--no-textconv", "--no-ext-diff", *rest]
    argv = [prog, *fixed_options(protocols), *(_FSCK if sub == "fetch" else ()), sub, *rest, *refs]
    if paths:
        argv += ["--", *paths]
    return argv


def _ssh_path(path: Path | str) -> str:
    """`path` as an ssh option value that ssh reads back unchanged. ssh parses the value again after the shell: it splits
    at spaces, reads backslash escapes, and expands `%` tokens and `${VAR}`. Raises SshPathRefused for what no escape
    covers."""
    text = str(path)
    if '"' in text or "\n" in text or "${" in text:
        raise SshPathRefused()
    return '"' + text.replace("\\", "\\\\").replace("%", "%%") + '"'


def ssh_command(key: Path | str, known_hosts: Path | str) -> str:
    """The value of GIT_SSH_COMMAND: ssh without a config file, with the deploy key only, no agent, no prompt, and the
    host key checked against one pinned known_hosts file. moshpit never reads the key.

    The key is `-o IdentityFile`, not `-i`: `-i` looks for the file before it reads `%%`, drops an option whose file it
    does not find, and ssh then offers the user's own keys."""
    words = [SSH, "-F", "/dev/null", "-o", f"IdentityFile={_ssh_path(key)}", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
             "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={_ssh_path(known_hosts)}",
             "-o", "GlobalKnownHostsFile=/dev/null"]
    return " ".join(shlex.quote(w) for w in words)


def ssh_env(key: Path | str, known_hosts: Path | str) -> dict[str, str]:
    """`ssh_command` as the env entry git reads, for a caller that builds its own env."""
    return {"GIT_SSH_COMMAND": ssh_command(key, known_hosts)}


def no_ssh_env() -> dict[str, str]:
    """For a git env that is not meant to reach the network: any ssh call fails instead of using the user's ssh."""
    return {"GIT_SSH_COMMAND": "/bin/false"}


def _git_version_text() -> str:
    try:
        r = subprocess.run(["git", "--version"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20,
                           cwd=neutral.folder(),
                           env={"PATH": FIXED_PATH, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                                "GIT_CONFIG_GLOBAL": "/dev/null"})
    except neutral.Refused as e:
        raise GitTooOld(e.reason) from None
    except (OSError, subprocess.TimeoutExpired):
        return ""  # unreadable: check_git_version refuses it
    return r.stdout


def check_git_version(text: str) -> tuple[int, int]:
    """(major, minor) from the output of `git --version`. Raises GitTooOld below MIN_GIT or when unreadable."""
    m = _VERSION.search(text or "")
    want = ".".join(map(str, MIN_GIT))
    if not m:
        raise GitTooOld(f"cannot read the git version; moshpit needs git {want} or newer")
    v = (int(m.group(1)), int(m.group(2)))
    if v < MIN_GIT:
        raise GitTooOld(f"git {v[0]}.{v[1]} is too old; moshpit needs git {want} or newer")
    return v


_version_ok: bool | None = None


def require_git() -> None:
    """Check once per process that the host git is new enough. Raises GitTooOld."""
    global _version_ok
    if _version_ok:
        return
    check_git_version(_git_version_text())
    _version_ok = True


_FORBIDDEN_IN_MIRROR = {"commondir": "commondir", "objects/info/alternates": "alternates", "info/grafts": "grafts",
                        "shallow": "shallow", "info/attributes": "attributes"}


def _own_private_dir(p: Path, what: str) -> None:
    st = os.lstat(p)
    if not stat.S_ISDIR(st.st_mode):
        raise MirrorRefused(f"{what} is not a directory", "unreadable")
    if st.st_uid != os.getuid():
        raise MirrorRefused(f"{what} has the wrong owner", "owner_or_mode")
    if stat.S_IMODE(st.st_mode) != 0o700:
        raise MirrorRefused(f"{what} has the wrong mode (0700 is required)", "owner_or_mode")


def _check_packed_refs(path: Path) -> None:
    """A replace ref can sit in packed-refs as well as under refs/replace: refuse it there too. The file must be a
    regular file (never a symlink); a missing one is fine."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise MirrorRefused("the mirror has a symlinked packed-refs", "symlink") from None
        raise
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise MirrorRefused("the mirror's packed-refs is not a regular file", "unreadable")
        for line in f:
            if line.split(b" ", 1)[-1].startswith(b"refs/replace/"):
                raise MirrorRefused("the mirror has refs/replace in packed-refs", "replace")


def check_mirror(mirror: Path | str) -> Path:
    """The mirror path, when it passes: every part of the path is a real dir (no symlink), the mirror and its parent
    are owned by this user and 0700, and it has no commondir, alternates, grafts, shallow file, info/attributes or
    replace ref. Raises MirrorRefused. (Its config hash is the mirror module's own check.)"""
    p = Path(mirror)
    if not p.is_absolute():
        raise MirrorRefused("the mirror path is not absolute", "unreadable")
    cur = Path(p.anchor)
    for part in p.parts[1:]:
        cur = cur / part
        try:
            if stat.S_ISLNK(os.lstat(cur).st_mode):
                raise MirrorRefused("the mirror path goes through a symlink", "symlink")
        except FileNotFoundError:
            raise MirrorRefused("the mirror does not exist", "missing") from None
        except OSError as e:
            raise MirrorRefused(f"the mirror cannot be read: {e.strerror}", "unreadable") from None
    try:
        _own_private_dir(p.parent, "the mirrors dir")
        _own_private_dir(p, "the mirror")
        for rel, category in _FORBIDDEN_IN_MIRROR.items():
            if os.path.lexists(p / rel):
                raise MirrorRefused(f"the mirror has {rel}", category)
        replace = p / "refs" / "replace"
        if os.path.lexists(replace):
            if not replace.is_dir() or replace.is_symlink():
                raise MirrorRefused("the mirror has refs/replace", "replace")
            for entry in os.scandir(replace):
                raise MirrorRefused(f"the mirror has refs/replace/{entry.name}", "replace")
        _check_packed_refs(p / "packed-refs")
    except OSError as e:
        raise MirrorRefused(f"the mirror cannot be read: {e.strerror}", "unreadable") from None
    return p


MAX_OUTPUT = 4_000_000  # bytes per stream, host calls: the sandbox's own default (a test pins it; sandbox imports us)


def _empty_dir(d: Path) -> None:
    for entry in os.scandir(d):
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                os.unlink(entry.path)


@contextlib.contextmanager
def _scratch_dir(scratch: Path | str | None) -> Iterator[Path]:
    """HOME and TMPDIR of one git call: a fresh private dir, removed afterwards (also after a failure or a timeout).
    A dir the caller names must already be an empty dir of this user, mode 0700 (never a symlink): it is emptied
    afterwards, and it stays."""
    if scratch is None:
        d = Path(tempfile.mkdtemp(prefix="moshpit-git-"))
        try:
            yield d
        finally:
            shutil.rmtree(d, ignore_errors=True)
        return
    d = Path(scratch)
    try:
        st = os.lstat(d)
        ok = (stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o700
              and not any(os.scandir(d)))
    except OSError:
        ok = False
    if not ok:
        raise ScratchRefused("the scratch dir is not an empty private directory")
    try:
        yield d
    finally:
        _empty_dir(d)


def _limits(timeout: float, max_output: int) -> None:
    """A host call has a finite time limit and an output cap; there is no way to run one without."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout < float("inf"):
        raise ArgRefused("a host call needs a time limit")
    if isinstance(max_output, bool) or not isinstance(max_output, int) or max_output <= 0:
        raise ArgRefused("a host call needs an output cap")


def _spawn(argv: list[str], env: dict[str, str], cwd: Path, input: str | bytes | None, timeout: float,
           max_output: int, pass_fds: Sequence[int] = (), encoding: str = "utf-8") -> subprocess.CompletedProcess:
    """Start `argv` in its own process group; at the timeout or the cap the whole group is killed. Raises
    RunnerTimeout, OutputTooLarge or RunnerError: constant text, never the argv or the output."""
    data = input.encode() if isinstance(input, str) else input
    try:
        r = sandbox.run_host_group(argv, cwd=cwd, env=env, timeout=timeout, max_output=max_output, input_data=data,
                                   pass_fds=pass_fds, encoding=encoding)
    except OSError:
        raise RunnerError("git could not be started") from None
    if r.limit == "timeout":
        raise RunnerTimeout
    if r.limit == "output":
        raise OutputTooLarge
    if r.returncode is None:
        raise RunnerError("git did not finish")
    return subprocess.CompletedProcess(argv, r.returncode, r.stdout, r.stderr)


# What the fetch of an existing project takes over from the person's global and system git config: their access and
# their object checks. A key counts when it starts with one of these.
PERSONS_KEYS = ("credential.", "url.", "http.", "core.sshcommand", "ssh.variant", "fetch.fsckobjects",
                "transfer.fsckobjects")


def run_as_person(args: Sequence[str], env: Mapping[str, str], cwd: Path, *, timeout: float, max_output: int,
                  input: bytes | None = None, encoding: str = "utf-8") -> subprocess.CompletedProcess:
    """`git <args>` on the host for the fetch of an existing project, with NO_PROGRAMS. Unlike the calls above, `env` is
    the caller's: the fetch uses the person's own access. Raises RunnerTimeout, OutputTooLarge or RunnerError."""
    _limits(timeout, max_output)
    return _spawn(["git", *NO_PROGRAMS, *args], dict(env), cwd, input, timeout, max_output, encoding=encoding)


def run_mirror(mirror: Path | str, *args: str, refs: Sequence[str] = (), paths: Sequence[str] = (),
               scratch: Path | str | None = None, input: str | bytes | None = None, timeout: float = 120,
               max_output: int = MAX_OUTPUT) -> subprocess.CompletedProcess:
    """`git <args> <refs> -- <paths>` on the moshpit mirror, on the host, with the fixed env and options. No protocol
    is open: host git never fetches, and never reads an agent repo. Raises ArgRefused, GitTooOld, MirrorRefused or
    ScratchRefused before anything starts, and RunnerTimeout or OutputTooLarge when it is killed."""
    _limits(timeout, max_output)
    argv = _build("git", "mirror", args, refs, paths, ())
    require_git()
    m = check_mirror(mirror)
    with _scratch_dir(scratch) as sc:
        return _spawn(argv, fixed_env("mirror", m, sc), sc, input, timeout, max_output)


@contextlib.contextmanager
def _own_gitdir() -> Iterator[Path]:
    """A new, empty git folder of moshpit's own, removed afterwards."""
    with _scratch_dir(None) as own:
        for name in ("objects", "refs"):
            make_dirs_under(own, (name,))
        write_new_under(own, (), "HEAD", b"ref: refs/heads/main\n")
        yield own


def run_objects(repo: Path | str, *args: str, refs: Sequence[str] = (), timeout: float = 120,
                max_output: int = MAX_OUTPUT) -> subprocess.CompletedProcess:
    """`git <args> <refs>` on the commits of a project's repo, on the host, with the allow list, env and limits of
    `run_mirror`. Of the repo's git folder only the objects are read, through a new, empty git folder of moshpit's own.
    So its config, grafts, shallow file, refs and hooks do not count, and a missing object is an error, never fetched.
    Refs must be full ids. Raises what `run_mirror` raises, and ValueError when `repo` is not a main checkout."""
    _limits(timeout, max_output)
    argv = _build("git", "mirror", args, refs, (), ())
    argv[1:1] = ["-c", "core.commitGraph=false"]  # that file lies beside the objects and can name other parents
    require_git()
    objects = str(registered_gitdir(repo) / "objects")
    quoted = objects.replace("\\", "\\\\").replace('"', '\\"')  # quoted: a colon would end the path
    with _scratch_dir(None) as sc, _own_gitdir() as own:
        env = {**fixed_env("mirror", own, sc), "GIT_ALTERNATE_OBJECT_DIRECTORIES": f'"{quoted}"'}
        return _spawn(argv, env, sc, None, timeout, max_output)


def run_bounded(repo: Path | str, *args: str, input: bytes | None = None, timeout: float,
                max_output: int) -> bytes:
    """`git <args>` on the project repo `repo`, pinned as `run`, with a time limit and an output cap: the bytes it wrote.
    Raises RunnerTimeout, OutputTooLarge, and RunnerError when git ends with an error."""
    pre, env = pinned(repo)
    r = _spawn(["git", "-C", str(repo), *pre, *args], env, Path(repo), input, timeout, max_output, encoding="latin-1")
    if r.returncode != 0:
        raise RunnerError("git failed")
    return r.stdout.encode("latin-1")  # latin-1 gives every byte back as it was


def check_known_hosts(known_hosts: Path | str) -> None:
    """The pinned known_hosts file must be a regular 0600 file of this user. Raises HostKeyNotTrusted."""
    try:
        st = os.lstat(known_hosts)
    except OSError:
        raise HostKeyNotTrusted("the forge host key is not trusted") from None
    if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid != os.getuid():
        raise HostKeyNotTrusted("the known_hosts file is not a private regular file")


def check_key_file(key: Path | str) -> None:
    """Refuse a deploy key that is missing, unreadable, not a plain file, or open to group or others (ssh would ignore
    it), before ssh starts. It is opened without
    following a symlink and closed at once: never read. The path must be absolute, because ssh runs in another
    directory. Raises KeyFileRefused."""
    try:
        if not os.path.isabs(key):
            raise KeyFileRefused()
        fd = os.open(key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except (OSError, ValueError, TypeError):  # ValueError: a NUL byte; TypeError: not a path
        raise KeyFileRefused() from None  # an OSError text names a path
    try:
        mode = os.fstat(fd).st_mode
    finally:
        os.close(fd)
    if not stat.S_ISREG(mode) or not mode & stat.S_IRUSR or mode & 0o077:
        raise KeyFileRefused()


def run_remote(mirror: Path | str, *args: str, key: Path | str, known_hosts: Path | str,
               refs: Sequence[str] = (), paths: Sequence[str] = (), scratch: Path | str | None = None,
               input: str | bytes | None = None, timeout: float = 300,
               max_output: int = MAX_OUTPUT) -> subprocess.CompletedProcess:
    """Like `run_mirror`, plus the network over the one pinned ssh (and the test seam's protocols). `known_hosts` must
    be a regular 0600 file that a human wrote; without it no call runs. Raises HostKeyNotTrusted, and KeyFileRefused
    for a key that is no readable plain file."""
    _limits(timeout, max_output)
    argv = _build("git", "remote", args, refs, paths, ("ssh", *EXTRA_PROTOCOLS))
    require_git()
    m = check_mirror(mirror)
    kh = Path(known_hosts)
    check_known_hosts(kh)
    check_key_file(key)
    with _scratch_dir(scratch) as sc:
        return _spawn(argv, fixed_env("remote", m, sc, ssh_command=ssh_command(key, kh)), sc, input, timeout,
                      max_output)


def agent_mounts(operation: str, repo: Path, borrowed_from: Path | str | None = None) -> dict:
    """What the sandbox shows for an agent-mode `operation` (spec 4.1 table): `cwd_rw`, and the `ro` and `rw` trees.
    The caller names the operation and nothing else: a read gets nothing writable. `borrowed_from` is the project repo
    whose objects a task folder reads through its alternates: they are shown to a read, read-only."""
    if operation in ("read_head", "upload"):
        lent = [] if borrowed_from is None else [Path(borrowed_from).resolve() / ".git" / "objects"]
        return {"cwd_rw": False, "ro": [repo, *lent], "rw": []}
    if operation == "worktree":
        return {"cwd_rw": True, "ro": [repo], "rw": [repo / ".git"]}
    raise ArgRefused("unknown mode or operation")


def run_agent(repo: Path | str, *args: str, operation: str, refs: Sequence[str] = (), paths: Sequence[str] = (),
              cwd: Path | str | None = None, data_dir: Path | str | None = None,
              timeout: float = 120, borrowed_from: Path | str | None = None) -> subprocess.CompletedProcess:
    """`git <args>` on the agent repo `repo` (or one of its worktrees, `cwd`), inside the project-command sandbox:
    no network, no secrets. `operation` (one of OPERATIONS) picks the subcommands that are allowed and the mounts
    (`agent_mounts`); a caller never names a mount. The git dir comes from the main repo's registry. Git runs under
    `env -i` with the fixed env, so what the sandbox sets is not what git sees.
    Raises ArgRefused, GitTooOld, SandboxUnavailable, AgentRepoRefused (a cwd that is no worktree of `repo`),
    RunnerTimeout and OutputTooLarge. Every message is constant: no path, URL or output."""
    _limits(timeout, MAX_OUTPUT)
    argv = _build("/usr/bin/git", "agent", args, refs, paths, (), operation)
    require_git()
    try:
        gitdir, common = _locate(repo, cwd)
    except ValueError:  # its text holds host paths
        raise AgentRepoRefused from None
    here = Path(repo if cwd is None else cwd).resolve()
    env = fixed_env("agent", gitdir, "/tmp", common_dir=common)
    cmd = ["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in env.items()), *argv]
    mounts = agent_mounts(operation, Path(repo).resolve(), borrowed_from)
    try:
        r = sandbox.run_project_command(cmd, kind="git", cwd=here, timeout=timeout, data_dir=data_dir,
                                        network="none", repo=Path(repo).resolve(),  # the `.git` a worktree names
                                        **mounts)
    except subprocess.TimeoutExpired:  # the sandbox probe's: its text holds the whole argv
        raise RunnerTimeout from None
    except ValueError:
        raise AgentRepoRefused from None
    if r.limit == "unavailable":
        raise SandboxUnavailable(r.reason)
    if r.limit == "timeout":
        raise RunnerTimeout
    if r.limit == "output":
        raise OutputTooLarge
    if r.limit or r.returncode is None:
        raise RunnerError("git did not finish")
    return subprocess.CompletedProcess(cmd, r.returncode, r.stdout, r.stderr)


# ---------------------------------------------------------------- the host key scan
# Asks a server for its public host keys. What it returns is a claim of whoever answered: nothing trusts it until a
# person compares the fingerprint with the one the forge publishes (`moshpit mirror trust-host`).

KEYSCAN = "/usr/bin/ssh-keyscan"  # a test seam: only tests set it (a fake ssh-keyscan)


def scan_host_keys(host: str, port: int, *, timeout: float = 30) -> str:
    """The known_hosts lines the server at `host`:`port` offers, as ssh-keyscan prints them. One fixed argv, an env
    built from nothing. Raises ArgRefused, RunnerError, RunnerTimeout and OutputTooLarge."""
    if not re.fullmatch(_HOST, host) or len(host) > 253 or not 0 < port < 65536:
        raise ArgRefused("the scan takes a plain host name and a port")
    argv = [KEYSCAN, "-T", "10", "-t", "ed25519,ecdsa,rsa", "-p", str(port), host]
    with _scratch_dir(None) as sc:
        env = {"PATH": FIXED_PATH, "LANG": "C.UTF-8", "LC_ALL": "C", "HOME": str(sc), "TMPDIR": str(sc)}
        return _spawn(argv, env, sc, None, timeout, 65536).stdout


# ---------------------------------------------------------------- the import from the agent repo

IMPORT_URL = "file:///moshpit-agent-repo"  # names no repo: what is read is decided by the upload command alone
_UPLOAD_WRAPPER = Path(__file__).resolve().with_name("upload_pack_wrapper.py")
IMPORT_MAX_BYTES = 2 * 1024**3  # what one import may send (compressed): the mirror is on moshpit's own disk


def fetch_import(mirror: Path | str, repo: Path | str, sha: str, dest: str, *, data_dir: Path | str,
                 timeout: float = 300, into_project: bool = False) -> subprocess.CompletedProcess:
    """Fetch exactly the commit `sha` of the agent repo `repo` into the mirror's `dest` (`refs/moshpit/incoming/<id>`).
    The only fetch from an agent repo; no caller chooses its URL or upload command. The upload side runs
    `upload-pack` inside the project-command sandbox (operation `upload`: the repo read-only, no network, the data dir
    hidden), so whatever the repo's links, alternates or config name, only what an agent could read itself comes out.
    Every received object is checked. A failed fetch is a non-zero return code, not an exception.
    With `into_project`, `mirror` is the project's main checkout, which receives the commit, and `repo` is a task folder
    that borrows its objects: the upload side also gets those, read-only.
    Raises ArgRefused, GitTooOld, MirrorRefused, SandboxUnavailable, AgentRepoRefused, RunnerTimeout,
    OutputTooLarge and PackTooLarge (the upload is over IMPORT_MAX_BYTES)."""
    _limits(timeout, MAX_OUTPUT)
    if not _SHA_RE.fullmatch(sha) or not _INCOMING.fullmatch(dest):
        raise ArgRefused("an import takes a full commit sha and an incoming ref")
    require_git()
    if into_project:
        try:
            m = registered_gitdir(mirror)
        except ValueError:
            raise AgentRepoRefused from None
        options = no_programs(mirror)  # the project's own config is read: none of its hooks may run
    else:
        m, options = check_mirror(mirror), []
    ok, why = sandbox.available()
    if not ok:
        raise SandboxUnavailable(why)
    try:
        gitdir, common = _locate(repo)
    except ValueError:  # its text holds host paths
        raise AgentRepoRefused from None
    root = Path(repo).resolve()
    upload = _build("/usr/bin/git", "agent", ["upload-pack", "--strict", ".git"], (), (), (), "upload")
    at = upload.index("upload-pack")
    upload[at:at] = ["-c", "uploadpack.allowAnySHA1InWant=true"]  # the one commit is asked for by its sha
    env = fixed_env("agent", gitdir, "/tmp", common_dir=common)
    inner = ["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in env.items()), *upload]
    fds: list[int] = []
    try:
        try:
            boxed = sandbox.build_bwrap(inner, cwd=root, kind="git", data_dir=Path(data_dir), fds=fds, repo=root,
                                        **agent_mounts("upload", root, mirror if into_project else None))
        except sandbox.SecretsUnknown as e:
            raise SandboxUnavailable(e.message) from None
        except (sandbox.BindRefused, ValueError):
            raise AgentRepoRefused from None
        with _scratch_dir(None) as sc, _scratch_dir(None) as plan:  # HOME stays empty; the command sits beside it
            over = plan / "over"  # the wrapper makes it when it stops an upload
            spec = {"command": boxed, "max_bytes": IMPORT_MAX_BYTES, "over": str(over)}
            write_new_under(plan, (), "upload.json", json.dumps(spec).encode())
            wrapper = shlex.join([sys.executable, "-I", str(_UPLOAD_WRAPPER), str(plan / "upload.json")])
            argv = ["git", *options, *fixed_options(("file",)), "-c", "transfer.fsckObjects=true", "-c", "fetch.fsckObjects=true",
                    "-c", "submodule.recurse=false", "fetch", "--no-tags", "--no-write-fetch-head",
                    "--no-recurse-submodules", "--no-auto-gc", "--no-auto-maintenance", f"--upload-pack={wrapper}",
                    IMPORT_URL, f"{sha}:{dest}"]
            env = fixed_env("mirror", m, sc)
            env.update(MOSHPIT_OFF="false", MOSHPIT_DIRTY="dirty")  # `no_programs` options read these
            done = _spawn(argv, env, sc, None, timeout, MAX_OUTPUT, pass_fds=fds)
            if over.exists():
                raise PackTooLarge
            return done
    finally:
        for fd in fds:
            os.close(fd)


def fetch_to_project(mirror: Path | str, repo: Path | str, sha: str, have: str, *,
                     timeout: float = 300) -> subprocess.CompletedProcess:
    """Copy the commit `sha`, with all it needs, from the moshpit mirror into the project's main checkout. The only way from
    the mirror to the project. `have` is a commit the project has: what it holds is not sent again. Only objects are
    written, each one checked: no ref, no FETCH_HEAD, no file of the checkout. Both sides run on the host: no agent can
    write in the mirror, and the project's side runs in an empty git folder of moshpit's own, with the project's objects.
    So the project's config does not count: it can neither start a program nor switch a check off. The caller holds the
    mirror's lock. A failed copy is a non-zero return code. Raises ArgRefused, GitTooOld, MirrorRefused,
    AgentRepoRefused (`repo` is not a main checkout), RunnerTimeout and OutputTooLarge."""
    _limits(timeout, MAX_OUTPUT)
    if not (_SHA_RE.fullmatch(sha) and _SHA_RE.fullmatch(have)):
        raise ArgRefused("a copy takes full commit shas")
    require_git()
    source = check_mirror(mirror)
    try:
        objects = registered_gitdir(repo) / "objects"
    except ValueError:  # its text holds host paths
        raise AgentRepoRefused from None
    argv = ["git", *fixed_options(("file",)), *_FSCK, "fetch", *_FETCH_FLAGS,
            "--upload-pack=git -c uploadpack.allowAnySHA1InWant=true upload-pack", str(source), sha]
    with _scratch_dir(None) as sc, _own_gitdir() as own:
        make_dirs_under(own, ("refs", "heads"))
        write_new_under(own, ("refs", "heads"), "main", f"{have}\n".encode())
        env = {**fixed_env("mirror", own, sc), "GIT_OBJECT_DIRECTORY": str(objects)}
        return _spawn(argv, env, sc, None, timeout, MAX_OUTPUT)
