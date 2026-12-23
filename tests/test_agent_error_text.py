"""No absolute path, home folder or file content of an error reaches an agent or an audit row. All names are invented."""

import asyncio
import subprocess

import pytest
import yaml
from claude_agent_sdk import PermissionResultDeny

from moshpit.control_mcp import guarded
from moshpit.flow.gitio import git
from moshpit.flow.gitio import clean_error
from moshpit.gates.errors import GateError
from moshpit.privacy import agent_text, error_block, safe_text, short_reason
from moshpit.runs.manager import RunError
from moshpit.workers.mcp import build_tools
from moshpit.worktree import WorktreeError
from mcp.server.mcpserver.exceptions import ToolError
from tests.run_env import Env


@pytest.mark.parametrize("text, expected", [
    ("cannot open /home/alex/My Documents/plan.txt: Permission denied", "cannot open <path>: Permission denied"),
    ("cannot open /srv/My Projects/Secret Plan.txt", "cannot open <path>"),
    ("fatal: '/home/alex/my repo' is not a git repository", "fatal: '<path>' is not a git repository"),
    ('error: "/a b/c d.txt" and "/e f/g h" differ', 'error: "<path>" and "<path>" differ'),
    ("see /a b/c and /d e/f: gone", "see <path> and <path>: gone"),
    ("cp /x y/z /q r/s", "cp <path> <path>"),
    ("open '/home/alex/Bob's files/x y.txt' failed", "open '<path>' failed"),
    ("open /home/alex/Bob's files/x.txt: no", "open <path>: no"),
    ("at ~/My Stuff/a b: x", "at <path>: x"),
    ("url=file:///home/alex/My Docs/a.md; retry", "url=<path>; retry"),
    ("fatal: Unable to create '/srv/a b/.git/index.lock': File exists.",
     "fatal: Unable to create '<path>': File exists."),
    ("open '/srv/Notes: old; draft/a b.txt' failed", "open '<path>' failed"),  # in quotes, ": " is part of the name
])
def test_a_path_with_spaces_leaves_nothing_behind(text, expected):
    assert short_reason(text) == expected


class Tools:
    """One run tool (`status`) that fails with the given error."""

    def __init__(self, fail):
        self.fail = fail

    async def status(self, text):
        self.fail()


def reply(fail) -> str:
    """The text the agent gets when a worker MCP tool fails."""
    tool = next(t for t in build_tools(Tools(fail)) if t.name == "moshpit_status")
    out = asyncio.run(tool.handler({"text": "x"}))
    assert out["is_error"]
    return out["content"][0]["text"]


def raising(error):
    def fail():
        raise error
    return fail


@pytest.mark.parametrize("error, expected", [
    (GateError(409, "GIT_FAILED", "git commit failed: hook says: API_KEY=abc\nfatal: /srv/a b/c"),
     "GateError: git commit failed"),
    (GateError(409, "GIT_FAILED", "git worktree add failed: fatal: '/srv/a b' exists"),
     "GateError: git worktree add failed"),
    (GateError(409, "GIT_FAILED", "A-05: git merge failed: secret line"), "GateError: A-05: git merge failed"),
    (GateError(409, "GIT_FAILED", "'main' is not a branch name"), "GateError: 'main' is not a branch name"),
    (RunError(409, "WORKTREE_FAILED", "git worktree add /srv/a b -b t failed: fatal: x"),
     "RunError: git worktree add failed"),
    (WorktreeError("setup command failed (2): print of a file"), "WorktreeError: setup command failed (2)"),
    (FileNotFoundError(2, "No such file or directory", "/srv/a b/c"), "FileNotFoundError: No such file or directory"),
    (ValueError("cannot read /srv/My Data/x.txt: bad\nand '/opt/o p/q' too"),
     "ValueError: cannot read <path>: bad\nand '<path>' too"),
    (ValueError("cannot read /srv/My Data/a.txt\nnext line"), "ValueError: cannot read <path>\nnext line"),
    (ValueError("owns src/a.py and docs/b.md, see http://127.0.0.1:8000/x"),
     "ValueError: owns src/a.py and docs/b.md, see http://127.0.0.1:8000/x"),
])
def test_a_failing_worker_tool_gives_no_path_or_git_output(error, expected):
    assert reply(raising(error)) == expected


def test_a_path_glued_to_a_flag_is_hidden():
    assert reply(raising(ValueError("cc -I/home/alex/inc failed: x"))) == "ValueError: cc -I<path>: x"


def test_a_yaml_error_does_not_quote_the_file():
    def fail():
        try:
            yaml.safe_load("key: ok\nprivate line of the file: [")
        except yaml.YAMLError as e:
            raise GateError(422, "BAD_SOURCE_KINDS", f"sources.yaml does not parse: {e}") from None
    out = reply(fail)
    assert "private line" not in out and "sources.yaml does not parse" in out, out


def test_a_real_git_failure_in_a_folder_with_spaces(tmp_path):
    repo = tmp_path / "My Projects" / "demo repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    out = reply(lambda: git(repo, "show", "no-such-ref"))
    assert out == "GateError: git show failed"


def test_the_control_mcp_hides_git_output_and_paths():
    @guarded
    async def tool():
        raise GateError(409, "GIT_FAILED", "git show failed: fatal: '/srv/a b/c' is bad")

    with pytest.raises(ToolError) as e:
        asyncio.run(tool())
    assert str(e.value) == "GIT_FAILED: git show failed"


def test_a_gate_that_crashes_denies_without_a_path(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)

    async def crash(*args):
        raise OSError(13, "Permission denied", "/srv/My Data/x")

    env.gate.request_decision = crash

    async def go():
        run = await env.mgr.start_run("demo", "A-05", env.task())
        await env.until(lambda: env.sdk.clients, what="client")
        out = await env.client().call_tool_gate("Bash", {"command": "git push origin HEAD"})
        await env.mgr.stop("demo", run["id"])
        return out

    try:
        out = asyncio.run(go())
    finally:
        env.close()
    assert isinstance(out, PermissionResultDeny) and out.message == "gate error: PermissionError: Permission denied", out


@pytest.mark.parametrize("text, options, expected", [
    # unwrap before the paths are hidden
    ('cannot read "/srv/My Data/secret\n  │ plans/a b.toml"', {"wrapped": True}, 'cannot read "<path>"'),
    ("first: one\n\nsecond\n  ╰─▶ third", {"wrapped": True}, "first: one\n\nsecond\n╰─▶ third"),
    # tokens of every known shape, and the query of a URL
    ("a glpat-abc b sk-ant-api03-xyz c xoxb-1-2 d ghp_abc", {}, "a <secret> b <secret> c <secret> d <secret>"),
    ("get https://host.example/simple/?key=abc123 failed", {}, "get https://host.example/simple/ failed"),
    # a long run is a secret only where the caller asks: a tool error keeps file and tool names
    ("run moshpit_advisor_report", {}, "run moshpit_advisor_report"),
    ("key " + "A1" * 20, {"long_tokens": True}, "key <secret>"),
    # paths are hidden before the cut, so no tail of one is left
    ("open /srv/leak/" + "a" * 90, {"last": 20}, "open <path>"),
    ("abcdefghij", {"last": 3}, "hij"),
    # a long input is cut before it is cleaned: `last` keeps its end
    ("a " * 30_000 + "end", {"last": 3}, "end"),
    ("a short text keeps its end \n", {}, "a short text keeps its end \n"),
])
def test_safe_text_unwraps_hides_and_then_cuts(text, options, expected):
    assert safe_text(text, **options) == expected


def test_a_tool_error_hides_a_token_and_a_url_query():
    error = ValueError("push to https://host.example/r.git?private_token=abc with glpat-abc failed")
    assert reply(raising(error)) == "ValueError: push to https://host.example/r.git with <secret> failed"


def test_a_flow_result_hides_a_token_and_a_url_query():
    error = GateError(422, "SOURCE_UNREADABLE", "cannot fetch https://host.example/a?key=abc with glpat-abc")
    assert clean_error(error, "/srv/repo") == "cannot fetch https://host.example/a with <secret>"


# The sandbox hands on up to 4 MB of output per stream and the server cleans it on its event loop. Each input is so
# large that a pattern whose cost grows with the square of it cannot finish within the per-test timeout.
def test_many_wrapped_lines_are_joined_in_linear_time():
    assert error_block("error:\n" + "a\n" * 3_000_000) == ("error:" + " a" * 150)[:300]


def test_only_the_start_of_a_long_error_block_is_cleaned():
    assert error_block("error: " + '"file:///a ' * 400_000).startswith('error: "<path> "<path>')


def flow_result(text):
    return clean_error(GateError(422, "SOURCE_UNREADABLE", text), "/srv/repo")


# Inputs that are slow to clean, each at the sandbox's 4 MB: only the start of a long text is cleaned.
SLOW = {"quoted paths": '"file:///a ' * 360_000, "dots": "." * 4_000_000, "git words": "git a " * 660_000,
        "line break and spaces": "x\n" + " " * 4_000_000 + "x"}


@pytest.mark.parametrize("clean", [agent_text, short_reason, error_block, flow_result])
@pytest.mark.parametrize("text", SLOW.values(), ids=SLOW)
def test_a_slow_input_is_cut_before_it_is_cleaned(clean, text):
    assert len(clean(text)) <= 20_000


def test_a_short_reason_cleans_no_more_than_the_start_of_its_line():
    assert short_reason("see http://host/a?" + "q" * 3_000 + " tail") == "see <path>"


def test_many_url_starts_without_an_end_are_read_in_linear_time():
    assert agent_text("error: " + "a://" * 500_000).startswith("error: a://a://")
