"""Default project template: writes .moshpit/ into a repo and commits it."""

import contextlib
import logging
import re
import subprocess
import tempfile
from importlib import resources
from pathlib import Path

import yaml

from moshpit import branchname
from moshpit.gitsafe import check_add, host_env, no_programs, run_host
from moshpit.loader import Definition, load_definition
from moshpit.privacy import NO_PROGRAMS, git_env, git_identity_args
from moshpit.project_types import as_list
from moshpit.safe_read import ReadError, read_bytes_under, read_text_safe, write_new_under


log = logging.getLogger(__name__)


class TemplateError(Exception):
    pass


class CommitFailed(Exception):
    """`git add` or `git commit` failed after the files were written. Not a TemplateError: the API keeps its
    answer for it. The text holds no path and no git output. `gitignore` as in `not_committed`."""

    def __init__(self, gitignore: bool):
        super().__init__(not_committed(gitignore))
        self.gitignore = gitignore


def not_committed(gitignore: bool) -> str:
    """What a CommitFailed says. `gitignore`: moshpit's own .gitignore waits for the commit too, so it is named."""
    what, them = (".moshpit/ and .gitignore were", "them") if gitignore else (".moshpit/ was", "it")
    return f"{what} written but not committed; commit {them} yourself, or remove .moshpit/ and run init again"


class NoBranch(TemplateError):
    """`init` has no usable branch to record as the main branch."""


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug:
        raise TemplateError(f"cannot make a project id from name {name!r}")
    return slug


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return run_host(repo, *args, text=True, check=check)


def identity_args(repo: Path) -> list[str]:
    """Never commit as the global git user: keep a neutral local identity, else pass the moshpit one."""
    def local(key: str) -> str:
        return git(repo, "config", "--local", "--get", key, check=False).stdout.strip()
    return git_identity_args(local("user.name"), local("user.email"))


def head_commit(repo: Path) -> str | None:
    r = git(repo, "rev-parse", "--verify", "HEAD", check=False)
    return r.stdout.strip() if r.returncode == 0 else None


DETACHED = "no branch is checked out (detached HEAD); check out a branch, then try again"
NO_BRANCH = "moshpit init needs a repo with at least one commit on a branch; make a first commit, then run init again"
_BRANCH_CHARS = re.compile(r"[A-Za-z0-9._/-]+")


def init_branch(repo: Path) -> str:
    """The branch `init` records as the main branch: main when it exists, else the branch HEAD is on.
    Raises TemplateError (before anything is written) for a detached or unborn HEAD, another branch than an existing
    main, or a name moshpit refuses. The definition is committed on the checked out branch, so it has to be that one."""
    if not (repo / ".git").exists():
        raise TemplateError(f"{repo} is not a git repository")
    name = _checked_out(repo)
    if not name:
        raise NoBranch(DETACHED)
    if _has_main(repo):
        if name != "main":
            raise NoBranch(f"main is the main branch of this repository, but {name} is checked out; "
                           "check out main, then try again")
        return name
    if head_commit(repo) is None:
        raise NoBranch(NO_BRANCH)
    check_branch_name(repo, name)
    return name


def register_branch(repo: Path) -> str:
    """`init_branch` for the API and MCP, which also take a repository with no commit yet: there it is the branch HEAD
    names, and the definition becomes its first commit."""
    if head_commit(repo) is not None or _has_main(repo):
        return init_branch(repo)
    name = _checked_out(repo)
    check_branch_name(repo, name)
    return name


def _checked_out(repo: Path) -> str:
    """The branch HEAD names, empty for a detached HEAD. Raises NoBranch for a name that is not UTF-8."""
    try:
        r = git(repo, "symbolic-ref", "--short", "-q", "HEAD", check=False)
    except UnicodeDecodeError:
        raise NoBranch("the name of the checked out branch is not UTF-8 text; switch to another branch") from None
    return r.stdout.strip() if r.returncode == 0 else ""


def _has_main(repo: Path) -> bool:
    return git(repo, "show-ref", "--verify", "--quiet", "refs/heads/main", check=False).returncode == 0


def check_committed(repo: Path, main_branch: str) -> None:
    """Raise unless the checked out commit and the main branch both hold .moshpit/project.yaml. CommitFailed when the
    checked out commit lacks it: a commit that failed leaves it so."""
    if not _in_head(repo, ".moshpit/project.yaml"):
        raise CommitFailed(_waiting_gitignore(repo))
    if not _holds(repo, f"refs/heads/{main_branch}", ".moshpit/project.yaml"):
        raise TemplateError(f".moshpit/project.yaml is not committed on {main_branch}, the main branch; commit it "
                            f"there, for example by merging this branch into {main_branch}, then try again")


def _in_head(repo: Path, path: str) -> bool:
    return _holds(repo, "HEAD", path)


def _holds(repo: Path, commit: str, path: str) -> bool:
    return bool(git(repo, "ls-tree", "--name-only", commit, "--", path, check=False).stdout.strip())


def check_not_removed(repo: Path) -> None:
    """Raise TemplateError when the last commit holds a `.moshpit/` that the folder lacks: a new one would replace it."""
    if _in_head(repo, ".moshpit"):
        raise TemplateError(".moshpit/ is in the last commit but not in the folder; restore it with "
                            "`git checkout HEAD -- .moshpit`, or commit its removal, then try again")


def _default_gitignore(repo: Path) -> bool:
    """Write the default .gitignore where the repository has none. True when the file is moshpit's to commit: written
    now, or left uncommitted by a commit that failed. One in the last commit is the person's, also when the folder
    lacks it, and one that is there with another text stays as it is, a link too."""
    if not _in_head(repo, ".gitignore"):
        with contextlib.suppress(FileExistsError):
            write_new_under(repo, (), ".gitignore", GITIGNORE.encode())
    return _waiting_gitignore(repo)


def _waiting_gitignore(repo: Path) -> bool:
    """True when the folder holds moshpit's own .gitignore and the last commit holds none."""
    if _in_head(repo, ".gitignore"):
        return False
    try:
        return read_bytes_under(repo, (), ".gitignore") == GITIGNORE.encode()
    except ReadError:  # a link or a folder
        return False


def check_branch_name(repo: Path, name: str) -> None:
    """Raise NoBranch unless `name` can be a main branch (`branchname.refusal`) and `git check-ref-format --branch`
    accepts it (that check runs last)."""
    why = branchname.refusal(name)
    if why == "long":
        raise NoBranch(f"moshpit init cannot use a branch name longer than {branchname.MAX_LENGTH} characters; "
                       "switch to another branch")
    if why == "task":
        raise NoBranch("moshpit init cannot use a main branch named task or under task/: those names are for task "
                       "branches; switch to another branch")
    if why or git(repo, "check-ref-format", "--branch", name, check=False).returncode != 0:
        raise NoBranch("moshpit init cannot use this branch name; each part between slashes and dots must start with "
                       "a letter or digit, and may hold letters, digits, _ and -")


def _quoted(text: str) -> str:
    """`text` as one quoted YAML line, with every character escaped that a plain file or the database cannot take:
    `json.dumps` would write a character above U+FFFF as two halves."""
    return yaml.safe_dump(text, default_style='"', width=float("inf")).strip()


def _copy(src, dest: Path, subst: dict[str, str]) -> None:
    if src.is_dir():
        dest.mkdir(parents=True, exist_ok=True)
        for child in src.iterdir():
            _copy(child, dest / child.name, subst)
    else:
        text = read_text_safe(src, follow_symlinks=True)  # the package's template files, may be linked
        for k, v in subst.items():
            text = text.replace(k, v)
        dest.write_text(text)


def _set_options(project_yaml: Path, project_type: list[str] | None, share: float | None,
                 max_agents: int | None = None) -> None:
    """Minimal text edit of project.yaml: `discovery.type`, `limits.share` and `limits.max_parallel_agents`."""
    text = read_text_safe(project_yaml)
    if project_type:
        value = project_type[0] if len(project_type) == 1 else "[" + ", ".join(project_type) + "]"
        if re.search(r"^discovery:", text, re.M):
            if re.search(r"^  type:", text, re.M):
                text = re.sub(r"^(  type:).*$", rf"\1 {value}", text, count=1, flags=re.M)
            else:
                text = re.sub(r"^discovery:.*$", f"discovery:\n  type: {value}", text, count=1, flags=re.M)
        else:
            text = text.rstrip("\n") + f"\ndiscovery:\n  type: {value}\n"
    if max_agents is not None:
        if re.search(r"^  max_parallel_agents:", text, re.M):
            text = re.sub(r"^(  max_parallel_agents:).*$", rf"\1 {max_agents}", text, count=1, flags=re.M)
        elif re.search(r"^limits:", text, re.M):
            text = re.sub(r"^limits:.*$", f"limits:\n  max_parallel_agents: {max_agents}", text, count=1, flags=re.M)
        else:
            text = text.rstrip("\n") + f"\nlimits:\n  max_parallel_agents: {max_agents}\n"
    if share is not None:
        if re.search(r"^  share:", text, re.M):
            text = re.sub(r"^(  share:).*$", rf"\1 {share}", text, count=1, flags=re.M)
        elif re.search(r"^limits:", text, re.M):
            text = re.sub(r"^limits:.*$", f"limits:\n  share: {share}", text, count=1, flags=re.M)
        else:
            text = text.rstrip("\n") + f"\nlimits:\n  share: {share}\n"
    project_yaml.write_text(text)


def _is_repo_top(repo: Path) -> bool:
    """True when `repo` is the top directory of a git repository that owns its config: not a subdirectory of one,
    and not a linked worktree (its `git config --local` writes the config shared with the main repo). The parent
    is a ceiling, so git cannot look above `repo` for an enclosing repo."""
    real = Path(repo).resolve()
    r = subprocess.run(["git", "-C", str(real), *no_programs(real), "rev-parse", "--path-format=absolute", "--show-toplevel",
                        "--git-dir", "--git-common-dir"], capture_output=True, text=True,
                       env={**host_env(real), "GIT_CEILING_DIRECTORIES": str(real.parent)})
    lines = r.stdout.splitlines()
    if r.returncode != 0 or len(lines) != 3:
        return False
    top, git_dir, common = (Path(x).resolve() for x in lines)
    return top == real and git_dir == common


def ensure_identity(repo: Path, project_id: str) -> bool:
    """Give the repo a neutral local git name and email where it has none. Claude Code shows the repo's git user to every
    agent, so a person's name there reaches the crew and its output, and the global git config is hidden from agents. A
    value from a file that the repo's config includes is copied: that file is hidden too.
    True when something was set.
    Only a path that is itself the top of a repo gets an identity: a plain directory inside another repo would
    otherwise write into that repo's config."""
    if not _is_repo_top(repo):
        return False
    def local(key: str, *more: str) -> str:
        return git(repo, "config", "--local", *more, "--get", key, check=False).stdout.strip()

    missing = {k: local(k, "--includes") or v for k, v in (
        ("user.name", f"{project_id}-po"), ("user.email", f"{project_id}-po@noreply.invalid")) if not local(k)}
    for key, value in missing.items():
        git(repo, "config", "--local", key, value)
    return bool(missing)


def give_identity(repo: Path, project_id: str) -> None:
    """ensure_identity at a run start: an agent cannot read the global git config, so its commits need an identity in
    the repo. A failed write is only logged: another run may hold the config at this moment, and it sets the same.
    Raises GateError for a repo whose config has a conditional include: moshpit runs no git there, so no run starts."""
    try:
        ensure_identity(repo, project_id)
    except (OSError, subprocess.CalledProcessError) as ex:
        log.warning("the git identity of the repo could not be set: %s", type(ex).__name__)


def git_init(repo: Path, project_id: str | None = None) -> None:
    """Make `repo` a git repository on main with an empty first commit (local identity only if none is set)."""
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", *NO_PROGRAMS, "init", "-q", "-b", "main", str(repo)], capture_output=True, text=True, check=True, env=git_env())
    if project_id:
        ensure_identity(repo, project_id)
    git(repo, *identity_args(repo), "commit", "-q", "--allow-empty", "-m", "Initial commit")


GITIGNORE = """__pycache__/
*.py[co]
.venv/
.pytest_cache/
.mypy_cache/
.ruff_cache/
node_modules/
"""


def _fill_template(target: Path, name: str, pid: str, main_branch: str, phase: str | None,
                   types: list[str] | None, share: float | None, max_agents: int | None) -> None:
    """The default template in the folder `target`, filled in with the project's values."""
    src = resources.files("moshpit").joinpath("template", "default")
    fill = {"__PROJECT_ID__": _quoted(pid), "__PROJECT_NAME__": _quoted(name), "__MAIN_BRANCH__": main_branch}
    if phase:
        fill["current_phase: discovery"] = f"current_phase: {phase}"
    _copy(src, target, fill)
    if types or share is not None or max_agents is not None:
        _set_options(target / "project.yaml", types, share, max_agents)


def template_definition(name: str, project_id: str, main_branch: str, phase: str | None = None,
                        project_type: list[str] | None = None, share: float | None = None,
                        max_agents: int | None = None) -> Definition:
    """What `write_template` would give a project, as loaded, with nothing written into any repository."""
    with tempfile.TemporaryDirectory() as folder:
        _fill_template(Path(folder) / ".moshpit", name, project_id, main_branch, phase, project_type, share,
                       max_agents)
        return load_definition(folder)


def write_template(repo: Path | str, name: str, project_id: str | None = None, commit: bool = True,
                   project_type: str | list[str] | None = None, share: float | None = None,
                   max_agents: int | None = None, main_branch: str = "main", brief: str | None = None,
                   phase: str | None = None, built: str | None = None) -> str:
    """Write the default template into <repo>/.moshpit. Returns the project id.
    `main_branch` is the repository's main branch, named in project.yaml and in the process rule. A name that is
    empty, starts with "-" or uses a character outside letters, digits, . _ - / is a TemplateError (the same
    characters init_branch accepts; init_branch checks names further and asks git).

    Refuses to overwrite an existing .moshpit folder. Commits the files when asked.
    `project_type` is one type id or a list of them (ValueError for an unknown one).
    `brief` is the text of the project's first discovery/brief.md, committed with the rest.
    `phase` is the phase the project starts in, when not the template's first.
    `built` is the text of whats-built.md, the signed copy of "What's built".
    """
    if not main_branch or not _BRANCH_CHARS.fullmatch(main_branch) or main_branch.startswith("-"):
        raise TemplateError("the main branch name must not be empty or start with '-' and may use only "
                            "letters, digits, . _ - /")
    types = as_list(project_type) if project_type is not None else None
    repo = Path(repo).resolve()
    if not (repo / ".git").exists():
        raise TemplateError(f"{repo} is not a git repository")
    target = repo / ".moshpit"
    if target.exists() or target.is_symlink():  # a link that leads nowhere does not "exist"
        raise TemplateError(f"{target} already exists")
    check_not_removed(repo)
    pid = project_id or slugify(name)
    _fill_template(target, name, pid, main_branch, phase, types, share, max_agents)
    if brief is not None:
        write_new_under(repo, (".moshpit", "discovery"), "brief.md", brief.encode())
    if built is not None:
        write_new_under(repo, (".moshpit",), "whats-built.md", built.encode())
    # D-30: build output never reaches a commit (an agent committed .pyc files)
    ours = [".moshpit", ".gitignore"] if _default_gitignore(repo) else [".moshpit"]
    if commit:
        try:
            check_add(repo, host_env(repo), [".moshpit", ".gitignore"])  # .gitignore also when it is not added
            git(repo, "add", *ours)
            msg = "Add moshpit project definition"
            git(repo, *identity_args(repo), "commit", "-q", "-m", msg, "--", *ours)
        except subprocess.CalledProcessError:
            git(repo, "reset", "-q", "--", *ours, check=False)  # the files stay, nothing of them stays staged
            raise CommitFailed(".gitignore" in ours) from None
    return pid
