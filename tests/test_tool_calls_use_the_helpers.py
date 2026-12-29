"""moshpit's own git calls carry the shared settings and env, and gh and glab command lines are built for
`forge.run_tool` only. `tests/test_project_command_guard.py` says which files may start a tool at all, and
`tests/test_forge_target.py` checks the folder and the repository of each gh and glab call."""

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "moshpit"
SETTINGS = {"no_programs", "NO_PROGRAMS", "fixed_options"}
ENVS = {"host_env", "git_env"}
# The functions that take the env as a parameter: (file, function). Only there a bare `env` is the shared one.
TAKES_ENV = {("gitsafe.py", "_read"), ("gates/autonomy.py", "_run")}
# Calls that build their settings another way: (file, function).
GIT_OWN_WAY = {
    ("gitsafe.py", "run"),  # `pinned` gives the settings and the env
    ("gitsafe.py", "run_host"),  # the shared way itself: options and env from one reading of the config
    ("gitsafe.py", "run_bounded"),  # `pinned` gives the settings and the env
    ("gitsafe.py", "run_as_person"),  # adds NO_PROGRAMS itself; the env is the person's, as the shared one has no ssh
    ("gitsafe.py", "_git_version_text"),  # `git --version` reads no repository
    ("gitsafe.py", "run_new"),  # a git dir being made: its env is `git_env` less the location variables, then its own
    ("gitsafe.py", "run_lfs"),  # runs in the sandbox, on a folder being made: config and env are the sandbox's
    ("integrations/push.py", "_git"),  # pins both git dirs and names its own settings on each call
}
TOOL_OWN_WAY = {("integrations/gitlab.py", "_glab")}  # the argv goes to `run_tool` without its first word


def name_of(node) -> str:
    node = node.func if isinstance(node, ast.Call) else node
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""


def shared_env(node, takes_env: bool) -> bool:
    """True when the expression `node` is the shared env, with nothing laid over it but keys written out."""
    if isinstance(node, ast.Call):
        return name_of(node) in ENVS
    if isinstance(node, ast.Name):
        return takes_env and node.id == "env"
    if isinstance(node, ast.BoolOp):
        return all(shared_env(value, takes_env) for value in node.values)
    if isinstance(node, ast.Dict):
        return bool(node.keys) and node.keys[0] is None and shared_env(node.values[0], takes_env) and all(
            isinstance(key, ast.Constant) for key in node.keys[1:])
    return False


def bare_calls(source: str, rel: str) -> list[str]:
    """Each command line of git, gh or glab written in `source` that does not go the shared way: "rel:line"."""
    tree = ast.parse(source)
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    bad = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.List) and node.elts and isinstance(node.elts[0], ast.Constant)
                and node.elts[0].value in ("git", "gh", "glab")):
            continue
        at = node
        while at in parent and not isinstance(at, ast.FunctionDef):
            at = parent[at]
        where = (rel, at.name if isinstance(at, ast.FunctionDef) else "")
        if node.elts[0].value != "git":
            ok = where in TOOL_OWN_WAY
        else:
            call = parent[node]
            env = [k.value for k in getattr(call, "keywords", []) if k.arg == "env"]
            ok = where in GIT_OWN_WAY or (
                any(isinstance(e, ast.Starred) and name_of(e.value) in SETTINGS for e in node.elts)
                and (not isinstance(call, ast.Call) or any(shared_env(e, where in TAKES_ENV) for e in env)))
        if not ok:
            bad.append(f"{rel}:{node.lineno}")
    return bad


def test_every_git_gh_and_glab_call_goes_the_shared_way():
    found = [line for path in sorted(SRC.rglob("*.py"))
             for line in bare_calls(path.read_text(encoding="utf-8"), path.relative_to(SRC).as_posix())]
    assert found == []


@pytest.mark.parametrize("line", ['subprocess.run(["git", "-C", repo, "status"], env=host_env(repo))',
                                  'subprocess.run(["git", *no_programs(repo), "status"])',
                                  'subprocess.run(["git", *no_programs(repo), "status"], env=os.environ.copy())',
                                  'env = dict(os.environ); subprocess.run(["git", *no_programs(repo), "status"], env=env)',
                                  'subprocess.run(["git", *no_programs(repo)], env={**host_env(repo), **os.environ})',
                                  'subprocess.run(["git", *no_programs(repo)], env=host_env(repo) | os.environ)',
                                  'argv = ["git", "fetch"]', 'subprocess.run(["gh", "pr", "list"])',
                                  'argv = ["glab", "api", "x"]'])
def test_the_guard_sees_a_bare_call(line):
    assert bare_calls(f"def f(repo):\n    {line}\n", "x.py") == ["x.py:2"]
