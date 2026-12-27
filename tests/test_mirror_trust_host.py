"""`moshpit mirror trust-host <project id>`: a person pins the forge's ssh host key. Most tests use a stand-in
ssh-keyscan and typed answers; the last one runs the real command in a terminal against a real sshd on this host, and
is skipped where there is no sshd. Keys and tokens here are FAKE or made for the test."""

import asyncio
import base64
import contextlib
import getpass
import hashlib
import io
import json
import os
import pty
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from moshpit import cli, db, gitsafe, mirror, mirror_remote
from moshpit.api import create_app
from moshpit.workers.mcp import build_tools

PID = "toy"
HOST = "forge.example"
REMOTE = f"git@{HOST}:org/toy.git"
SSHD = shutil.which("sshd", path="/usr/sbin:/usr/bin:/sbin:/bin")


def _key(keytype: str = "ssh-ed25519", fill: int = 1) -> tuple[str, str]:
    """(base64 blob, fingerprint) of a FAKE public key."""
    t = keytype.encode()
    raw = len(t).to_bytes(4, "big") + t + (32).to_bytes(4, "big") + bytes([fill]) * 32
    return (base64.b64encode(raw).decode(),
            "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("="))


BLOB, FPR = _key()
LINE = f"{HOST} ssh-ed25519 {BLOB}"
BLOB2, FPR2 = _key(fill=2)
LINE2 = f"{HOST} ssh-ed25519 {BLOB2}"


class Forge:
    """A moshpit data dir with one project, and what the stand-in ssh-keyscan answers."""

    def __init__(self, tmp: Path, remote: str | None = REMOTE):
        self.data = tmp / "data"
        self.data.mkdir(mode=0o700)
        self.db = self.data / "moshpit.db"
        db.init_db(self.db)
        conn = db.connect(self.db)
        conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES (?,?,?,?,?)",
                     (PID, "u1", "Toy", str(tmp / "repo"), "2026-01-01T00:00:00Z"))
        conn.commit()
        conn.close()
        self.configure(remote)
        self.answer = tmp / "scan.out"
        self.log = tmp / "scan.log"
        self.scanner = tmp / "keyscan"
        self.scanner.write_text(f"#!/bin/sh\necho \"$@\" >> '{self.log}'\ncat '{self.answer}'\n")
        self.scanner.chmod(0o700)
        self.offers(LINE)

    def configure(self, remote: str | None) -> None:
        push = {} if remote is None else {PID: {"push": {"remote": remote}}}
        (self.data / "integrations.yaml").write_text(json.dumps(push))

    def offers(self, *lines: str) -> None:
        self.answer.write_text("".join(f"{line}\n" for line in lines))

    @property
    def pinned(self) -> Path:
        return self.data / "known_hosts" / PID

    def audit(self) -> list[tuple]:
        conn = db.connect(self.db)
        rows = conn.execute("SELECT project_id, action, object_type, object_id, actor_type, detail FROM audit_event "
                            "WHERE action = 'mirror trust-host' ORDER BY id").fetchall()
        conn.close()
        return [(*tuple(r)[:5], json.loads(r["detail"])) for r in rows]


class Typed(io.StringIO):
    """What a person types at a terminal."""

    def isatty(self) -> bool:
        return True


@pytest.fixture
def forge(tmp_path, monkeypatch) -> Forge:
    f = Forge(tmp_path)
    monkeypatch.setattr(gitsafe, "KEYSCAN", str(f.scanner))
    return f


def trust(forge: Forge, monkeypatch, *answers: str, pid: str = PID) -> int:
    monkeypatch.setattr(sys, "stdin", Typed("".join(f"{a}\n" for a in answers)))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    return cli.main(["mirror", "trust-host", pid, "--db", str(forge.db)])


def test_the_pasted_fingerprint_pins_the_key_privately_with_an_audit_row(forge, monkeypatch, capsys):
    assert trust(forge, monkeypatch, f"  {FPR}  ") == 0
    out = capsys.readouterr().out
    assert f"host: {HOST} port 22" in out and f"ssh-ed25519 {FPR}" in out
    assert forge.pinned.read_text() == LINE + "\n"
    assert stat.S_IMODE(os.lstat(forge.pinned).st_mode) == 0o600
    assert forge.audit() == [(PID, "mirror trust-host", "project", PID, "human", {"fingerprint": FPR})]
    assert forge.log.read_text() == f"-T 10 -t ed25519,ecdsa,rsa -p 22 {HOST}\n"


@pytest.mark.parametrize("typed", [(), ("",), ("yes",), (FPR2,), (FPR.removeprefix("SHA256:"),)],
                         ids=["closed", "empty", "yes", "another", "no-prefix"])
def test_anything_but_the_shown_fingerprint_changes_nothing(forge, monkeypatch, capsys, typed):
    assert trust(forge, monkeypatch, *typed) == 1
    assert "nothing was changed" in capsys.readouterr().err
    assert not forge.pinned.exists() and forge.audit() == []


class Interrupted(Typed):
    """A person who presses Ctrl-C at the prompt."""

    def readline(self, *args: int) -> str:
        raise KeyboardInterrupt


def test_ctrl_c_at_the_prompt_changes_nothing(forge, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", Interrupted())
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    assert cli.main(["mirror", "trust-host", PID, "--db", str(forge.db)]) == 1
    # the prompt's own answer for "no", not the text for an interrupt elsewhere
    assert capsys.readouterr().err == "error: the fingerprint does not match; nothing was changed\n"
    assert not forge.pinned.exists() and forge.audit() == []


@pytest.mark.parametrize("stdin_tty,stdout_tty", [(False, True), (True, False), (False, False)],
                         ids=["stdin-piped", "stdout-piped", "both"])
def test_without_a_terminal_nothing_is_scanned(forge, monkeypatch, capsys, stdin_tty, stdout_tty):
    monkeypatch.setattr(sys, "stdin", (Typed if stdin_tty else io.StringIO)(FPR + "\n"))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: stdout_tty, raising=False)
    assert cli.main(["mirror", "trust-host", PID, "--db", str(forge.db)]) == 1
    assert "needs a terminal" in capsys.readouterr().err
    assert not forge.log.exists() and not forge.pinned.exists()


@pytest.mark.parametrize("again", [(), ("yes",), (FPR,)], ids=["closed", "yes", "the-old-one"])
def test_a_different_pinned_key_is_shown_and_kept_without_a_second_paste(forge, monkeypatch, capsys, again):
    assert trust(forge, monkeypatch, FPR) == 0
    forge.offers(LINE2)
    capsys.readouterr()
    assert trust(forge, monkeypatch, FPR2, *again) == 1
    got = capsys.readouterr()
    assert f"old: {HOST} {FPR}" in got.out and f"new: {HOST} {FPR2}" in got.out
    assert "the pinned key was kept" in got.err
    assert forge.pinned.read_text() == LINE + "\n" and len(forge.audit()) == 1


def test_a_second_paste_replaces_the_pinned_key(forge, monkeypatch):
    assert trust(forge, monkeypatch, FPR) == 0
    forge.offers(LINE2)
    assert trust(forge, monkeypatch, FPR2, FPR2) == 0
    assert forge.pinned.read_text() == LINE2 + "\n"
    assert [r[5] for r in forge.audit()] == [{"fingerprint": FPR}, {"fingerprint": FPR2}]


def test_the_same_key_again_asks_once(forge, monkeypatch, capsys):
    assert trust(forge, monkeypatch, FPR) == 0
    capsys.readouterr()
    assert trust(forge, monkeypatch, FPR) == 0
    assert "WARNING" not in capsys.readouterr().out


@pytest.mark.parametrize("content", [b"not a key line\n", b"\xff\n"], ids=["garbage", "bytes"])
def test_an_unreadable_pinned_file_is_not_replaced_without_a_second_paste(forge, monkeypatch, capsys, content):
    forge.pinned.parent.mkdir(mode=0o700)
    forge.pinned.write_bytes(content)
    assert trust(forge, monkeypatch, FPR) == 1
    assert "old: the pinned file cannot be read" in capsys.readouterr().out
    assert forge.pinned.read_bytes() == content
    assert trust(forge, monkeypatch, FPR, FPR) == 0
    assert forge.pinned.read_text() == LINE + "\n"


def test_a_pinned_symlink_to_nothing_is_not_replaced_without_a_second_paste(forge, monkeypatch, capsys, tmp_path):
    forge.pinned.parent.mkdir(mode=0o700)
    forge.pinned.symlink_to(tmp_path / "nowhere")
    assert trust(forge, monkeypatch, FPR) == 1
    assert "old: the pinned file cannot be read" in capsys.readouterr().out
    assert forge.pinned.is_symlink() and forge.audit() == []
    assert trust(forge, monkeypatch, FPR, FPR) == 0
    assert not forge.pinned.is_symlink() and forge.pinned.read_text() == LINE + "\n"
    assert not (tmp_path / "nowhere").exists()


def test_ed25519_is_taken_first_and_lines_for_another_host_are_ignored(forge, monkeypatch):
    rsa, _ = _key("ssh-rsa")
    other, _ = _key(fill=3)
    forge.offers(f"other.example ssh-ed25519 {other}", f"{HOST} ssh-rsa {rsa}", LINE)
    assert trust(forge, monkeypatch, FPR) == 0
    assert forge.pinned.read_text() == LINE + "\n"


def test_a_port_is_scanned_and_pinned_with_the_host_in_lower_case(forge, monkeypatch):
    forge.configure("ssh://git@Forge.Example:2222/org/toy.git")
    forge.offers(f"[{HOST}]:2222 ssh-ed25519 {BLOB}")
    assert trust(forge, monkeypatch, FPR) == 0
    assert forge.pinned.read_text() == f"[{HOST}]:2222 ssh-ed25519 {BLOB}\n"
    assert forge.log.read_text().endswith(f"-p 2222 {HOST}\n")


@pytest.mark.parametrize("offered", [(), (f"other.example ssh-ed25519 {BLOB}",), (f"{HOST} ssh-ed25519 AAAA",)],
                         ids=["nothing", "another-host", "broken-key"])
def test_no_usable_key_is_a_plain_note_about_host_aliases(forge, monkeypatch, capsys, offered):
    forge.offers(*offered)
    assert trust(forge, monkeypatch, FPR) == 1
    err = capsys.readouterr().err
    assert f"no host key came back from {HOST} port 22" in err and "Host alias" in err
    assert not forge.pinned.exists() and forge.audit() == []


def test_a_scan_with_no_usable_key_is_refused_as_a_host_key_problem(forge):
    forge.offers(f"other.example ssh-ed25519 {BLOB}")
    with pytest.raises(mirror_remote.RemoteUnavailable) as e:
        mirror_remote.scan_host_key(HOST, 22)
    assert e.value.category == "host_key"


def test_a_scan_that_cannot_run_is_the_same_note(forge, monkeypatch, capsys):
    forge.scanner.unlink()
    assert trust(forge, monkeypatch, FPR) == 1
    assert "no host key came back" in capsys.readouterr().err


@pytest.mark.parametrize("remote", ["forge-alias:org/toy.git", "https://forge.example/org/toy.git",
                                    "ssh://git@forge.example:0/org/toy.git", "ssh://git@forge.example:70000/a.git",
                                    "git@forge.example:../toy.git", "-oProxyCommand=x@forge.example:a"],
                         ids=["alias", "https", "port-0", "port-high", "dots", "option"])
def test_a_remote_that_names_no_real_host_is_refused_before_any_scan(forge, monkeypatch, capsys, remote):
    forge.configure(remote)
    assert trust(forge, monkeypatch, FPR) == 1
    assert "push.remote must be" in capsys.readouterr().err
    assert not forge.log.exists() and not forge.pinned.exists()


def test_a_missing_remote_project_database_or_a_broken_config_say_so(forge, monkeypatch, capsys, tmp_path):
    assert trust(forge, monkeypatch, FPR, pid="other") == 1
    assert "no such project" in capsys.readouterr().err
    forge.configure(None)
    assert trust(forge, monkeypatch, FPR) == 1
    assert "no push.remote" in capsys.readouterr().err
    (forge.data / "integrations.yaml").write_text("{")
    assert trust(forge, monkeypatch, FPR) == 1
    assert "integrations.yaml cannot be read" in capsys.readouterr().err
    missing = tmp_path / "none" / "moshpit.db"
    assert cli.main(["mirror", "trust-host", PID, "--db", str(missing)]) == 1
    assert "no moshpit database" in capsys.readouterr().err and not missing.parent.exists()
    assert not forge.log.exists()


def test_a_database_that_cannot_be_read_is_a_plain_error(forge, monkeypatch, capsys):
    forge.db.write_bytes(b"this is not a database, only FAKE bytes " * 30)
    assert trust(forge, monkeypatch, FPR) == 1
    assert capsys.readouterr().err == "error: the moshpit database cannot be read or written\n"
    assert not forge.pinned.exists()


def test_a_write_that_fails_leaves_no_audit_row(forge, monkeypatch, capsys):
    forge.pinned.parent.mkdir(mode=0o755)
    forge.pinned.parent.chmod(0o755)  # not private: trust_host refuses it
    assert trust(forge, monkeypatch, FPR) == 1
    assert "not trusted" in capsys.readouterr().err
    assert not forge.pinned.exists() and forge.audit() == []


class Stopped(io.StringIO):
    """A terminal where Ctrl-C arrives while the last line is printed, after the pin and its row are written."""

    def isatty(self) -> bool:
        return True

    def write(self, text: str) -> int:
        if "pinned" in text:
            raise KeyboardInterrupt
        return super().write(text)


def test_ctrl_c_after_the_write_does_not_say_nothing_was_changed(forge, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", Typed(FPR + "\n"))
    monkeypatch.setattr(sys, "stdout", Stopped())
    assert cli.main(["mirror", "trust-host", PID, "--db", str(forge.db)]) == 1
    assert capsys.readouterr().err == "error: stopped; run the command again to check\n"
    assert forge.pinned.read_text() == LINE + "\n" and len(forge.audit()) == 1


@pytest.mark.parametrize("host,port", [("-f", 22), ("a b", 22), ("forge.example;x", 22), ("a" * 254, 22),
                                       (HOST, 0), (HOST, 65536)])
def test_the_runner_scans_only_a_plain_host_and_port(forge, host, port):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.scan_host_keys(host, port)
    assert not forge.log.exists()


def test_only_the_command_line_can_trust_a_host(tmp_path):
    args = cli.build_parser().parse_args(["mirror", "trust-host", PID])
    assert (args.mirror_cmd, args.project_id) == ("trust-host", PID)
    app = create_app(tmp_path / "data" / "moshpit.db")
    tools = [t.name for t in asyncio.run(app.state.control_mcp.list_tools())]
    tools += [t.name for t in build_tools(None, True)] + [t.name for t in build_tools(None, False, "po")]
    assert len(tools) > 20
    assert not [t for t in tools if any(word in t for word in ("trust", "mirror", "host_key", "known_host"))]
    paths = [r.path for r in app.routes if hasattr(r, "path")]
    assert not [p for p in paths if "trust" in p or "mirror" in p]


# ---------------------------------------------------------------- a real sshd


def _keygen(path: Path) -> str:
    """A throwaway ed25519 key at `path`; returns its fingerprint as ssh-keygen prints it (what a forge publishes)."""
    subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    out = subprocess.run(["/usr/bin/ssh-keygen", "-l", "-E", "sha256", "-f", f"{path}.pub"], check=True,
                         capture_output=True, text=True).stdout
    return out.split()[1]


class Sshd:
    """A real sshd behind a socket that the test holds: the port is bound once, by port 0, and read back, so nothing
    else can take it, also not between two host keys. Each connection gets its own `sshd -i`."""

    def __init__(self, tmp: Path, user_key_pub: Path):
        self.dir = tmp / "sshd"
        self.dir.mkdir(mode=0o700)
        self.conf = self.dir / "sshd_config"
        shutil.copy(user_key_pub, self.dir / "authorized_keys")
        self.procs: list[subprocess.Popen] = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self._serve)

    def start(self, host_key: str) -> str:
        """Serve with a new host key from the next connection on, and return its fingerprint."""
        fingerprint = _keygen(self.dir / host_key)
        self.conf.write_text(f"HostKey {self.dir / host_key}\nAuthorizedKeysFile {self.dir / 'authorized_keys'}\n"
                             "StrictModes no\nUsePAM no\nPasswordAuthentication no\n")
        if not self.thread.is_alive():
            self.thread.start()
        return fingerprint

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:  # stop() shut the listener down
                return
            with conn:
                self.procs.append(subprocess.Popen([SSHD, "-i", "-e", "-f", str(self.conf)], stdin=conn, stdout=conn,
                                                   stderr=subprocess.DEVNULL))

    def stop(self) -> None:
        with contextlib.suppress(OSError):  # macOS refuses it on a listening socket; there close() wakes accept()
            self.listener.shutdown(socket.SHUT_RDWR)  # on Linux only this wakes accept()
        self.listener.close()
        if self.thread.ident:
            self.thread.join()
        for proc in self.procs:
            proc.terminate()
            proc.wait(timeout=20)


def _in_terminal(forge: Forge, *answers: str, keyscan: Path | None = None) -> tuple[int, str]:
    """The real command in a pseudo-terminal, answering each prompt as a person would. `keyscan` stands in for
    ssh-keyscan."""
    seam = f"from moshpit import gitsafe; gitsafe.KEYSCAN = {str(keyscan)!r}; " if keyscan else ""
    # a test run started as a background job ignores SIGINT, and a child inherits that
    seam = "import signal; signal.signal(signal.SIGINT, signal.default_int_handler); " + seam
    master, slave = pty.openpty()
    proc = subprocess.Popen([sys.executable, "-c", f"import sys; {seam}from moshpit.cli import main; sys.exit(main())",
                             "mirror", "trust-host", PID, "--db", str(forge.db)],
                            stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    os.write(master, "".join(f"{a}\n" for a in answers).encode())
    out = b""
    while True:
        try:
            chunk = os.read(master, 4096)
        except OSError:  # the child closed its end
            break
        if not chunk:
            break
        out += chunk
    os.close(master)
    return proc.wait(timeout=60), out.decode()


def test_ctrl_c_during_the_scan_is_a_fixed_text_and_changes_nothing(tmp_path):
    forge = Forge(tmp_path)
    # the stand-in scan interrupts the command that waits for it, as Ctrl-C in its terminal would
    forge.scanner.write_text("#!/bin/sh\nkill -INT $PPID\nsleep 1\n")
    code, out = _in_terminal(forge, keyscan=forge.scanner)
    assert code == 1 and out.strip() == "error: stopped; run the command again to check", out
    assert not forge.pinned.exists() and forge.audit() == []


@pytest.mark.skipif(SSHD is None, reason="no sshd on this host")
def test_real_sshd_the_pinned_key_works_and_a_changed_key_is_refused(tmp_path):
    key = tmp_path / "deploy-key"
    _keygen(key)
    # its own short folder: the runner refuses a URL path with a dot folder, and a test's tmp dir may lie under one
    served = Path(tempfile.mkdtemp(prefix="moshpit-forge-", dir="/tmp"))
    bare = served / "forge.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    server = Sshd(tmp_path, Path(f"{key}.pub"))
    try:
        first = server.start("host_key_1")
        remote = f"ssh://{getpass.getuser()}@127.0.0.1:{server.port}{bare}"
        forge = Forge(tmp_path, remote)
        code, out = _in_terminal(forge, first)
        assert code == 0 and f"ssh-ed25519 {first}" in out and "host key pinned" in out, out
        pinned = forge.pinned.read_bytes()
        mirror.create(forge.data, PID, "main", repo_path=None)
        assert mirror_remote.ls_remote(forge.data, PID, "main", remote=remote, key=key) == {}

        second = server.start("host_key_2")
        with pytest.raises(mirror_remote.RemoteFailed):
            mirror_remote.ls_remote(forge.data, PID, "main", remote=remote, key=key)
        code, out = _in_terminal(forge, second, "no")
        assert code == 1 and f"old: [127.0.0.1]:{server.port} {first}" in out and second in out, out
        assert "the pinned key was kept" in out and forge.pinned.read_bytes() == pinned
    finally:
        server.stop()
        shutil.rmtree(served, ignore_errors=True)
