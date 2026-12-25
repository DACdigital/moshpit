"""A run never executes commands outside the sandbox. Real CLI, real bubblewrap and socat, a fake model: these tests
fail, and do not skip, on a machine without the sandbox tools."""

import asyncio
import dataclasses
import hashlib
import json
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from claude_agent_sdk import ClaudeSDKClient, PermissionResultAllow

from moshpit import netguard
from moshpit.runs.merge_commands import merge_commands
from moshpit.workers import claude
from moshpit.workers.base import Decision, RunSpec, Seat
from moshpit.workers.claude import ClaudeAdapter, extra_path, resolve_cli, stage_wrapper
from moshpit.worktree import WorktreeManager
from tests import fake_model
from tests.conftest import init_repo, run_git

IN_SANDBOX = "grep -c '^Seccomp:.2' /proc/self/status >> ran"


@pytest.fixture(autouse=True)
def _real_cli(monkeypatch):
    monkeypatch.setattr(claude, "resolve_cli", resolve_cli)  # the suite points it at a fake path


@pytest.fixture
def disk():
    """The folder of one run, outside /dev. The temp folder of a test run is usually in /dev/shm, and the CLI's sandbox
    gives no write access below /dev/ and mounts its own /dev there."""
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        yield Path(folder)


def drive(folder, commands, path_front=None, client=None, main_checkout=False, api_key="fake-key", keys=None,
          mode="build", work=None, repo=None, sandbox_hosts=None, network=False, more_env=None, allow=("Bash",),
          asked=None):
    """One run of the real CLI in `folder/work` (or `work`): the events it gave, what the commands wrote, and the whole tool
    results for a failure message."""
    work, config = work or folder / "work", folder / "config"
    work.mkdir(exist_ok=True)
    config.mkdir(exist_ok=True)
    stage_wrapper(folder / "data")

    async def go(url, short):
        env = {"ANTHROPIC_BASE_URL": url, "TMPDIR": short,
               "CLAUDE_CODE_TMPDIR": short, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", **(more_env or {})}
        # None: a run without a product key, as on a local endpoint.
        env |= {"ANTHROPIC_API_KEY": api_key} if api_key else {"ANTHROPIC_AUTH_TOKEN": "fake-token"}
        if path_front:
            env["PATH"] = os.pathsep.join(p for p in (str(path_front), extra_path(), os.environ["PATH"]) if p)
        # The suite refuses the default SDK client because a session costs money and needs a seat; this one has neither.
        adapter = ClaudeAdapter(client or (lambda options: ClaudeSDKClient(options)))
        handle = await adapter.start(RunSpec(
            run_id="r", agent_id="a", workdir=str(work), system_append="", model="haiku", mode=mode, prompt="go",
            allowed_tools=list(allow), seat=Seat("test", str(config)), env=env, main_checkout=main_checkout,
            repo=str(repo) if repo else None, sandbox_hosts=sandbox_hosts,
            scratch=short if network else None))  # without it the sandbox's proxy is dead
        seen = []
        async with asyncio.timeout(90):
            async for event in adapter.events(handle):
                seen.append(event)
                if event.kind == "permission_request":
                    if asked is not None:
                        asked.append(str(event.data))
                    await adapter.answer(handle, event.data["request_id"], Decision(True))
                if event.kind == "turn_end":
                    await adapter.stop(handle)
        return seen

    results: list = []
    with fake_model.serve(commands, results, keys=keys) as url, tempfile.TemporaryDirectory(dir="/tmp") as short:
        events = asyncio.run(go(url, short))
    ran = work / "ran"
    return events, ran.read_text().split() if ran.exists() else [], results


def test_bash_runs_inside_the_sandbox(disk):
    events, ran, full = drive(disk, [IN_SANDBOX, IN_SANDBOX])
    assert ran == ["1", "1"], full


def test_no_command_runs_and_the_run_stops_when_the_sandbox_does_not_start(disk):
    broken = disk / "bin"
    broken.mkdir()
    (broken / "socat").write_text("#!/bin/sh\nexit 1\n")
    (broken / "socat").chmod(0o755)

    events, ran, full = drive(disk, [IN_SANDBOX, IN_SANDBOX], path_front=broken)

    assert ran == [], full
    results = [e.data for e in events if e.kind == "tool_result"]
    assert [r["ok"] for r in results] == [False]
    # The CLI itself holds the rule, also before moshpit has stopped the run.
    assert results[0]["summary"].startswith("Sandbox is required"), results
    errors = [e.data for e in events if e.kind == "error"]
    assert len(errors) == 1 and "sandbox did not start" in errors[0]["message"], errors
    assert events[-1].kind == "finished" and events[-1].data["exit_reason"] == "crashed"


@pytest.mark.parametrize("text", ["Exit code 1\nSandbox is required but failed to initialize: x", "no such file"])
def test_the_output_of_a_failed_command_stops_no_run(disk, text):
    command = "printf '%s\\n' " + " ".join(f"'{line}'" for line in text.split("\n")[1:] or [text]) + "; exit 1"
    succeeds = command.removesuffix("; exit 1")  # the same words from a command that did not fail
    events, ran, full = drive(disk, [command, succeeds, IN_SANDBOX])
    assert ran == ["1"] and not [e for e in events if e.kind == "error"], full


def _every_command_allowed(options):
    """A client whose command check lets every command through, so only the sandbox is left to hold the run."""
    async def allow(_tool, _input, _ctx):
        return PermissionResultAllow()

    return ClaudeSDKClient(dataclasses.replace(options, can_use_tool=allow))


def _files(top):
    return {str(p.relative_to(top)): p.read_bytes() if p.is_file() else None for p in top.rglob("*")}


@pytest.mark.parametrize("main_checkout", [True, False])
def test_a_main_checkout_run_cannot_write_git_or_moshpit_and_still_reads_the_log(disk, main_checkout):
    """The run of a task is the control: the same commands change the folder there."""
    work = init_repo(disk / "work")
    (work / ".moshpit").mkdir()
    (work / ".moshpit" / "project.yaml").write_text("name: x\n")
    (work / ".worktrees" / "T-1").mkdir(parents=True)
    before, own = _files(work / ".git"), _files(work / ".moshpit")
    commands = ["git log -1 --format=%s > log", "cat .moshpit/project.yaml > read", "git status --porcelain > status", "echo x > new && git add new",
                "git -c user.name=t -c user.email=t@example.invalid commit -q -m x", "git update-ref refs/heads/other HEAD", "echo x >> .git/info/exclude",
                "touch .git/made", "mv .git moved", "echo x >> .moshpit/project.yaml",
                "touch .moshpit/made", "mv .moshpit moved-too", "touch .worktrees/T-1/made", "mv .worktrees moved-tasks",
                IN_SANDBOX]

    _, ran, full = drive(disk, commands, client=_every_command_allowed, main_checkout=main_checkout)

    assert ran == ["1"], full
    assert (work / "log").read_text() == "init\n" and (work / "read").read_text().startswith("name: x"), full
    assert "?? .moshpit/" in (work / "status").read_text(), full
    now = _files(work / ".git")
    # The CLI itself leaves empty stand-ins on paths it protects, so a new empty entry says nothing.
    written = [k for k, v in before.items() if now.get(k) != v] + [k for k, v in now.items() if k not in before and v]
    written += ["made"] if "made" in now else []
    assert (written == []) is main_checkout, (written, full)
    assert ((work / ".moshpit").is_dir() and _files(work / ".moshpit") == own) is main_checkout, full
    assert ((work / ".worktrees" / "T-1").is_dir() and not (work / ".worktrees" / "T-1" / "made").exists()) is main_checkout, full


def test_a_task_run_with_its_own_git_folder_leaves_the_projects_git_dir_unchanged(disk):
    """The command check is off: only the sandbox holds the run."""
    repo = init_repo(disk / "project")
    folder = WorktreeManager(repo).create_own("T-1").path

    def git(*args, text=None):
        return subprocess.run(["git", "-C", str(repo), *args], input=text, capture_output=True, text=True,
                              check=True).stdout.strip()

    main = git("rev-parse", "main")
    blob = git("hash-object", "-w", "--stdin", text="borrowed\n")
    tree = git("mktree", text=f"100644 blob {blob}\tfile\n")
    side = git("commit-tree", tree, "-p", main, "-m", "side")
    git("update-ref", "refs/heads/task/T-1", side)
    (repo / ".git" / "lfs" / "objects").mkdir(parents=True)
    (repo / ".git" / "lfs" / "objects" / "one").write_text("large\n")
    before, config = _files(repo / ".git"), (folder / ".git" / "config").read_bytes()
    commands = [f"git cat-file blob {blob} > read", "echo x > new && git add new && git commit -qm work",
                "git log -1 --format=%s > log", "git update-ref refs/heads/main HEAD",
                "cat ../../.git/config > project-config",
                "cat ../../.git/lfs/objects/one > large", "touch ../../.git/lfs/objects/made",
                f"git --git-dir=../../.git update-ref refs/heads/main {side}",
                "touch ../../.git/objects/made", "echo x >> ../../.git/info/exclude",
                f"git update-index --add --cacheinfo 160000,{side},sub", "git ls-files -s sub > staged",
                "git config core.fsmonitor false", "echo /nowhere >> .git/objects/info/alternates",
                "mkdir -p .git/hooks; touch .git/hooks/pre-commit", IN_SANDBOX]

    _, ran, full = drive(disk, commands, client=_every_command_allowed, work=folder, repo=repo)

    assert ran == ["1"], full
    # The control: the task's own git folder works, the gitlink included.
    assert (folder / "read").read_text() == "borrowed\n" and (folder / "log").read_text() == "work\n", full
    assert (folder / "staged").read_text().startswith("160000"), full
    assert (folder / "project-config").read_text() == "" and (folder / "large").read_text() == "large\n", full
    assert (folder / ".git" / "config").read_bytes() == config, full
    assert (folder / ".git" / "objects" / "info" / "alternates").read_text() == f"{repo}/.git/objects\n", full
    assert not (folder / ".git" / "hooks" / "pre-commit").exists(), full
    assert _files(repo / ".git") == before, full


def test_a_task_run_with_its_own_git_folder_merges_a_branch_with_a_large_file(disk):
    """Real git-lfs: it finds the file in the project's LFS folder. CI must have it; elsewhere the test may skip."""
    lfs = shutil.which("git-lfs")
    if not lfs and not os.environ.get("CI"):
        pytest.skip("git-lfs is not installed")
    assert lfs, "git-lfs is not installed"
    repo = init_repo(disk / "project")
    folder = WorktreeManager(repo).create_own("T-1").path
    shutil.copy(lfs, folder / "git-lfs")  # the run sees the system folders and its own

    def git(*args, text=None):
        return subprocess.run(["git", "-C", str(repo), *args], input=text, capture_output=True, text=True,
                              check=True).stdout.strip()

    content = "large\n"
    oid = hashlib.sha256(content.encode()).hexdigest()
    kept = repo / ".git" / "lfs" / "objects" / oid[:2] / oid[2:4]
    kept.mkdir(parents=True)
    (kept / oid).write_text(content)
    pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(content)}\n"
    entries = {".gitattributes": "*.bin filter=lfs\n", "big.bin": pointer}
    tree = git("mktree", text="".join(f"100644 blob {git('hash-object', '-w', '--stdin', text=text)}\t{name}\n"
                                      for name, text in entries.items()))
    side = git("commit-tree", tree, "-p", "main", "-m", "side")
    merge = ('PATH="$PWD:$PATH" git -c filter.lfs.smudge="git-lfs smudge -- %f" -c filter.lfs.required=true '
             f"merge -q {side}")

    _, ran, full = drive(disk, [merge, IN_SANDBOX], client=_every_command_allowed, work=folder, repo=repo)

    assert ran == ["1"] and (folder / "big.bin").read_text() == content, full


# No network to this computer ------------------------------------------------------------------

class _Ok(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


class _Listener(ThreadingHTTPServer):
    """Listens on every address of this machine, serves this machine only, and keeps who connected."""
    address_family = socket.AF_INET6

    def __init__(self):
        self.peers: list[str] = []
        super().__init__(("::", 0), _Ok)

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()

    def verify_request(self, request, client_address):
        peer = client_address[0].removeprefix("::ffff:").partition("%")[0]
        if not (peer.startswith("127.") or peer in netguard.own_addresses()):
            return False
        self.peers.append(peer)
        return True


@pytest.fixture
def listener():
    server = _Listener()
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


LAN4 = next(a for a in netguard.own_addresses() if "." in a and not a.startswith("127."))
# every way to name this machine in a URL; the last is a name that resolves here (/etc/hosts)
HERE = ["localhost", "127.0.0.1", "[::1]", "0.0.0.0", LAN4, f"[::ffff:{LAN4}]", "[::ffff:127.0.0.1]", "ip6-localhost"]


def _get(host, port):
    # --noproxy '': without it curl skips the sandbox's proxy for a private address, and every host looks blocked
    return f"curl -sS -g -m 8 --noproxy '' -o /dev/null 'http://{host}:{port}/'; echo done >> ran"


def _asked(events):
    return [e.data["input"]["host"] for e in events if e.kind == "permission_request"]


ELSEWHERE = "192.0.2.10"  # RFC 5737: no machine has it, so nothing is reached
# The control inside each run: only a working proxy asks about this host, and without one every host looks blocked.
CONTROL = f"curl -sS -m 3 --noproxy '' http://{ELSEWHERE}/; echo done >> ran"


def test_the_listener_answers_this_machine(listener):
    """The control of the tests below: what they call blocked can be reached from outside a run."""
    for host in ("127.0.0.1", LAN4):
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                f"http://{host}:{listener.server_port}/", timeout=10) as reply:
            assert reply.status == 200
    assert len(listener.peers) == 2


def test_a_run_reaches_no_address_of_this_computer_and_nobody_is_asked(disk, listener):
    commands = [*(_get(host, listener.server_port) for host in [*HERE, "127.0.0.2"]), CONTROL]

    events, ran, full = drive(disk, commands, network=True)  # drive says yes to every request

    assert ran == ["done"] * len(commands), full
    assert listener.peers == [] and _asked(events) == [ELSEWHERE], full


@pytest.mark.parametrize("stored", [False, True], ids=["default-hosts", "stored-hosts"])
def test_the_sandbox_alone_holds_when_every_request_is_allowed(disk, listener, stored):
    """The permission callback says yes to everything, so only the deny list of the sandbox is left."""
    port = listener.server_port
    saved = (f"localhost:{port}", f"127.0.0.1:{port}", "127.0.0.1", LAN4, "ip6-localhost") if stored else None
    asked = []

    def all_allowed(options):
        async def allow(tool, tool_input, _ctx):
            asked.append((tool, tool_input.get("host")))
            return PermissionResultAllow()

        return ClaudeSDKClient(dataclasses.replace(options, can_use_tool=allow))

    commands = [*(_get(host, port) for host in HERE), CONTROL]

    _, ran, full = drive(disk, commands, client=all_allowed, sandbox_hosts=saved, network=True)

    assert ran == ["done"] * len(commands), full
    assert listener.peers == [] and ("SandboxNetworkAccess", ELSEWHERE) in asked, full


def test_a_task_run_finishes_a_conflicted_merge_without_an_editor(disk, monkeypatch):
    """The texts and the added allow entries name `git merge --continue`: it must not wait for an editor."""
    for name in ("GIT_EDITOR", "VISUAL", "EDITOR"):
        monkeypatch.delenv(name, raising=False)
    repo = init_repo(disk / "project")
    for key, value in (("user.name", "a"), ("user.email", "a@localhost")):  # as moshpit sets them in a project
        run_git(repo, "config", key, value)
    folder = WorktreeManager(repo).create("T-1").path
    for at, text in ((repo, "main\n"), (folder, "task\n")):
        (at / "file").write_text(text)
        run_git(at, "add", "file")
        run_git(at, "commit", "-q", "-m", text.strip())
    allow = [f"Bash({c})" for c in merge_commands("main")]  # what moshpit adds, and what the role itself has
    commands = ["git merge main", "git merge --abort", "git merge main", "git add file",
                "git merge --continue", "git merge nothing"]
    asked: list[str] = []

    _, _, full = drive(disk, commands, work=folder, repo=repo, asked=asked,
                       allow=[*allow, "Bash(git add*)"])

    # only the control, a command with no entry, was asked about: the three entries answer for the merge commands
    assert len(asked) == 1 and "git merge nothing" in asked[0], (asked, full)
    assert len(run_git(folder, "rev-list", "--parents", "-1", "HEAD").split()) == 3, full


@pytest.fixture
def tls_listener(disk):
    """The listener with TLS, and the certificate a run must trust: WebFetch asks over https only."""
    cert, key = disk / "cert.pem", disk / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=test",
                    "-addext", f"subjectAltName=IP:127.0.0.1,IP:{LAN4}", "-keyout", key, "-out", cert],
                   check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server = _Listener()
    # the handshake runs in the handler's thread, so a connection counts also when it fails
    server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield server, cert
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize("allowed", [False, True], ids=["a-person-says-yes", "allowed-by-the-role"])
@pytest.mark.parametrize("checked", [True, False], ids=["with-moshpit", "control-without-the-hook"])
def test_web_fetch_does_not_connect_to_this_computer(disk, tls_listener, checked, allowed):
    listener, cert = tls_listener

    def client(options):
        # no domain check at api.anthropic.com: the test sends nothing off this machine
        settings = json.dumps({**json.loads(options.settings), "skipWebFetchPreflight": True})
        changes = {"settings": settings} | ({} if checked else {"hooks": {}})
        if allowed:
            changes["allowed_tools"] = [*options.allowed_tools, "WebFetch"]
        return ClaudeSDKClient(dataclasses.replace(options, **changes))

    hosts = ["127.0.0.1", "127.1", "2130706433", LAN4]
    fetches = [("WebFetch", {"url": f"https://{host}:{listener.server_port}/{n}", "prompt": "x"})
               for n, host in enumerate(hosts)]

    events, ran, full = drive(disk, [*fetches, IN_SANDBOX], client=client, more_env={"NODE_EXTRA_CA_CERTS": str(cert)})

    asked = [e for e in events if e.kind == "permission_request"]
    assert ran == ["1"], full
    if checked:
        assert listener.peers == [] and asked == [], full
    else:
        assert set(listener.peers) == {"127.0.0.1", LAN4} and bool(asked) is not allowed, full
