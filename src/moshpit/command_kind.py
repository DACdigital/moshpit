"""What a shell command of an agent was doing, for time statistics. Matched by the program that runs, never by text
in the line. This is the one list of what counts as tests and checks."""

import re
from collections.abc import Sequence

from moshpit.shellwords import CommandTooLong, _unwrap, simple_commands

# Programs that test or check whatever their arguments are.
_PROGRAMS = {"pytest", "mypy", "pyright", "eslint", "tsc", "vitest", "jest", "tox", "nox", "ctest", "phpunit", "rspec",
             "lint-imports"}
# Programs that do so only with one of these first arguments.
_SUBCOMMANDS = {"ruff": {"check"}, "biome": {"check", "lint", "ci"}, "playwright": {"test"}, "cypress": {"run"},
                "pre-commit": {"run"}, "go": {"test"}, "cargo": {"test"}, "make": {"test", "check", "lint"},
                "mvn": {"test"}, "gradle": {"test"}, "gradlew": {"test"}, "dotnet": {"test"}, "deno": {"test", "lint"}}
_PACKAGE_MANAGERS = {"npm", "pnpm", "yarn", "bun"}
_SCRIPTS = ("test", "lint", "typecheck")
_SCRIPT_FILES = ("scripts/test.sh", "scripts/prepush.sh")
_SHELLS = {"bash", "sh", "zsh"}
_PYTHON = re.compile(r"python(\d+(\.\d+)?)?")
_FOLDER_OPTIONS = {"--prefix", "-C", "--dir", "--cwd", "--filter", "-F", "-w", "--workspace", "--directory"}
_RUNNERS = {("uv", "run"), ("poetry", "run"), ("bundle", "exec"), ("pnpm", "exec"), ("yarn", "exec")}
_VALUE_OPTIONS = {"--with", "--python", "--group", "--extra", "--project", "--directory"}  # of the runners above
_CI = {("gh", "pr", "checks"), ("gh", "run", "watch"), ("gh", "run", "view"), ("gh", "run", "list")}
# Never the test itself in a project command: shell setup, and installs and builds.
_SETUP = {"set", "export", "source", ".", "mkdir", "rm", "pushd", "popd", "exit"}
_BUILD_TOOLS = _PACKAGE_MANAGERS | {"uv", "pip", "pip3", "poetry", "bundle", "composer", "cargo", "go", "make", "mvn",
                                    "gradle", "gradlew", "dotnet"}
_BUILD_WORDS = set("install i sync add build download fetch restore compile package".split())  # arguments, no call
# May stand beside a wait without making it work; the second set may also be what a wait loop looks at.
_FILLER = {"cd", "echo", "true", "done", "fi", "break", "date", "tail", "head", "grep", "jq"}
_CONDITIONS = {"[", "test", "curl", "ls", "cat", "pgrep"}


def _without_folder(words: list[str]) -> list[str]:
    """`npm --prefix ui test` -> `npm test`: where a package manager runs does not change what it runs."""
    name = words[0].rsplit("/", 1)[-1] if words else ""
    if name not in _PACKAGE_MANAGERS and name != "uv":
        return words
    if words[1:2] == ["workspace"]:
        words = words[:1] + words[3:]
    valued = _FOLDER_OPTIONS - ({"-w"} if name == "pnpm" else set())  # pnpm's -w takes no value
    out = [w for i, w in enumerate(words) if w not in valued and not (i and words[i - 1] in valued)]
    return [w for i, w in enumerate(out) if not (i == 1 and w == "-w")]


def _program(words: list[str]) -> list[str]:
    """The words from the program that really runs: past env settings, timeout, a shell before a script, `uv run`,
    `npx`, `python -m`."""
    words = _unwrap(words)
    while words:
        words = _without_folder(words)
        name = words[0].rsplit("/", 1)[-1]
        if name in _SHELLS and not any(w.startswith("-") and "c" in w for w in words[1:2]):  # `-c` is read elsewhere
            skip = 1
        elif name in ("npx", "bunx", "uvx"):
            skip = 1
        elif len(words) > 1 and (name, words[1]) in _RUNNERS:
            skip = 2
        elif _PYTHON.fullmatch(name) and words[1:2] == ["-m"]:
            skip = 2
        else:
            break
        words = words[skip:]
        while words and words[0].startswith("-"):
            words = words[2 if words[0] in _VALUE_OPTIONS else 1:]
    return words


def _is_test(words: list[str]) -> bool:
    if not words:
        return False
    name, args = words[0].rsplit("/", 1)[-1], words[1:]
    plain = [a for a in args if not a.startswith(("-", "+"))]  # `cargo +nightly test`
    if name == "tsc" and {"-b", "--build"} & set(args):
        return False
    if name in _PROGRAMS or words[0].removeprefix("./") in _SCRIPT_FILES:
        return True
    if name == "unittest":  # reached through `python -m`
        return True
    if name == "prettier":
        return bool({"--check", "-c", "-l", "--list-different"} & set(args))
    if name == "ruff" and plain[:1] == ["format"]:
        return "--check" in args
    if name in _PACKAGE_MANAGERS:
        script = plain[1:2] if plain[:1] == ["run"] else plain[:1]
        return bool(script) and (script[0] == "t" or script[0].split(":")[0] in _SCRIPTS)
    wanted = _SUBCOMMANDS.get(name, set())
    return bool(wanted & set(plain if name in ("make", "mvn", "gradle", "gradlew") else plain[:1]))


def _is_wait(words: list[str]) -> bool:
    name = words[0].rsplit("/", 1)[-1] if words else ""
    return name == "sleep" or tuple(words[:3]) in _CI or tuple(words[:2]) == ("glab", "ci")


def _sets_up(words: list[str]) -> bool:
    """A shell setting, an install or a build."""
    name = words[0].rsplit("/", 1)[-1]
    if name in _SETUP or name == "build" or (name == "tsc" and not _is_test(words)):  # `python -m build`
        return True
    plain = [a for a in words[1:] if not a.startswith(("-", "+"))]
    if not plain:
        return name in _PACKAGE_MANAGERS or name == "make"  # a bare `yarn` installs, a bare `make` builds
    if name in ("npm", "pnpm", "bun") and plain[:1] == ["ci"]:  # their own install; `make ci` and `npm run ci` are checks
        return True
    return name in _BUILD_TOOLS and any(a.split(":")[0] in _BUILD_WORDS for a in plain[:3])


def _project_prefixes(commands: Sequence[list[str]]) -> list[list[str]]:
    """The project's accepted commands as word lists; a `sh -c` one counts by the commands inside it."""
    out: list[list[str]] = []
    for argv in commands:
        if len(argv) == 3 and argv[1] == "-c":
            out += [p for c in simple_commands(argv[2]) if (p := _program(c)) and p[0] not in _FILLER]
        elif argv:
            out.append(_program(argv))
    return [p for p in out if p and not _sets_up(p)]


def command_kind(command: str, project_commands: Sequence[list[str]] = ()) -> str:
    """"tests", "wait_ci" or "commands". A line with a test in it is a test; a line that only waits is a wait."""
    try:
        parts = simple_commands(command)
        own = _project_prefixes(project_commands)
    except CommandTooLong:
        return "commands"
    programs = [_program(p) for p in parts]
    if any(_is_test(p) or any(p[:len(o)] == o for o in own) for p in programs):
        return "tests"
    loop = any(p[0] in ("while", "until") for p in parts if p)
    waits = any(_is_wait(p) for p in programs)
    idle = _FILLER | (_CONDITIONS if loop else set())
    if waits and all(not p or _is_wait(p) or p[0] in idle or loop and tuple(p[:3]) == ("gh", "pr", "view") for p in programs):
        return "wait_ci"
    return "commands"
