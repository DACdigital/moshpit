"""What an agent's shell command was doing: tests and checks, waiting, or reading and other commands."""

import pytest

from moshpit.command_kind import command_kind

PROJECT = [["just", "verify"], ["sh", "-c", "bun ci && pnpm ci && bun test"], ["make", "ci"], ["npm", "run", "ci"], ["pnpm", "run", "e2e"], ["sh", "-c", "./ci/all && echo ok"],
           ["sh", "-c", "set -e && export A=1 && source env.sh && mkdir -p out && make build && ./ci/unit"],
           ["sh", "-c", "uv sync && uv run pytest"], ["sh", "-c", "cd ui && npm ci && npm run build && yarn && npm test"]]

TESTS = [
    "pytest -q", "python -m unittest", "python3 -m pytest tests", "uv run mypy src", "uv run --frozen ruff check .",
    "ruff format --check .", "cd ui && npm test", "npm run lint", "pnpm run test:unit", "yarn typecheck", "bun test",
    "deno lint", "npx playwright test", "pnpm exec vitest run", "npx cypress run", "eslint src", "biome check .",
    "prettier --check .", "pyright", "tox -e py", "nox", "pre-commit run --all-files", "go test ./...", "cargo test",
    "make check", "mvn -q test", "./gradlew test", "dotnet test", "ctest", "phpunit", "bundle exec rspec",
    "lint-imports", "scripts/test.sh -k x", "CI=1 timeout 60 pytest", "bash -c 'pytest -q'", "npm ci && npm test",
    "until pytest -q; do sleep 5; done", "just verify --fast", "./ci/all",
    "uv run --with pytest-xdist pytest -n 2",
    "bash scripts/test.sh", "sh -x scripts/prepush.sh", "npm --prefix ui test", "npm run --prefix ui lint",
    "pnpm -C ui test", "pnpm -w test", "yarn --cwd ui test", "yarn workspace ui test", "npm -w ui test",
    "pnpm --filter ui exec vitest run", "uv --directory api run pytest", "python3.12 -m pytest",
    ".venv/bin/python3.12 -m mypy", "cargo +nightly test", "./ci/unit", "make -w test", "make ci", "npm run ci", "pnpm -w run e2e",
]
WAITS = [
    "sleep 60", "gh pr checks 12", "gh run watch 5", "gh run view 5 | tail -20", "gh run list", "glab ci status",
    "until gh pr checks 1; do sleep 30; done", "while ! curl -s localhost:1; do sleep 1; done",
    "cd x && sleep 5 && gh pr checks", "/bin/sleep 60", "until gh pr view 1 | grep -q MERGED; do sleep 30; done",
]
COMMANDS = [
    "ls -la", "cat tests/test_a.py", "echo pytest", "grep -rn pytest .", "npm ci", "npm run build", "uv sync",
    "pip install pytest", "ruff format .", "prettier --write .", "playwright install", "gh pr view 3",
    "sleep 5 && git push", "make install", "while read f; do wc -l $f; done", "", "CI=1",
    # a wait loop's condition outside a loop, a test word that is not the subcommand, filler of a project command
    "sleep 5 && curl -s localhost:1", "deno run test", "echo ok",
    # the setup steps of a project command are not its tests
    "set -e", "source env.sh", "mkdir -p out", "make build", "yarn", "bash -x deploy.sh", "bash -c 'ls .venv/bin/pytest'",
    "until gh pr merge 1; do sleep 30; done", "tsc -b", "tsc --build", "bun ci", "pnpm ci", "sleep 30 && gh pr view 1",
]


@pytest.mark.parametrize("command", TESTS, ids=[f"test{n}" for n in range(len(TESTS))])
def test_tests_and_checks(command):
    assert command_kind(command, PROJECT) == "tests"


@pytest.mark.parametrize("command", WAITS, ids=[f"wait{n}" for n in range(len(WAITS))])
def test_waiting_commands(command):
    assert command_kind(command, PROJECT) == "wait_ci"


@pytest.mark.parametrize("command", COMMANDS, ids=[f"other{n}" for n in range(len(COMMANDS))])
def test_everything_else_is_reading_and_commands(command):
    assert command_kind(command, PROJECT) == "commands"


def test_a_command_too_long_to_read_is_a_plain_command():
    assert command_kind("pytest " + "a" * 9000) == "commands"
