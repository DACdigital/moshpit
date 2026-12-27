"""The kernel rule for a setup command, with the real kernel: each probe runs in a child process behind the guard.
The servers are this test's own, on free loopback ports. No bwrap and no internet."""

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from moshpit import setup_guard

pytestmark = pytest.mark.skipif(setup_guard.refusal() is not None, reason=str(setup_guard.refusal()))

PROBE = """
import ctypes, errno, os, socket, sys
def show(act):
    try:
        act()
        print("ok")
    except OSError as e:
        print(errno.errorcode[e.errno])
def connect(host, port, family=socket.AF_INET):
    s = socket.socket(family)
    s.settimeout(10)
    s.connect((host, port))
def raw(number, *args):
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    if libc.syscall(ctypes.c_long(number), *map(ctypes.c_long, args)) < 0:
        raise OSError(ctypes.get_errno(), "")
"""


def guarded(act: str, ports: str = "443", *, guard: bool = True) -> str:
    probe = [sys.executable, "-I", "-c", f"{PROBE}\nshow(lambda: {act})"]
    if guard:
        probe = [sys.executable, "-I", "-c", Path(setup_guard.__file__).read_text(), ports, *probe]
    r = subprocess.run(probe, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.fixture
def server():
    with socket.create_server(("127.0.0.1", 0)) as s:
        yield s.getsockname()[1]


@pytest.fixture
def server6():
    with socket.create_server(("::1", 0), family=socket.AF_INET6) as s:
        yield s.getsockname()[1]


@pytest.mark.parametrize("host,family", [("127.0.0.1", "AF_INET"), ("0.0.0.0", "AF_INET"), ("localhost", "AF_INET"),
                                         ("::ffff:127.0.0.1", "AF_INET6")])
def test_a_port_off_the_list_is_refused_under_every_name_of_this_computer(server, host, family):
    act = f"connect({host!r}, {server}, socket.{family})"
    assert guarded(act, guard=False) == "ok"
    assert guarded(act) == "EACCES"
    assert guarded(act, f"443,{server}") == "ok"


def test_a_port_off_the_list_is_refused_on_ipv6_loopback(server6):
    act = f"connect('::1', {server6}, socket.AF_INET6)"
    assert guarded(act, guard=False) == "ok"
    assert guarded(act) == "EACCES"


@pytest.mark.parametrize("act", [
    "socket.socket().sendto(b'x', socket.MSG_FASTOPEN, ('127.0.0.1', {port}))",
    "socket.socket().sendmsg([b'x'], [], socket.MSG_FASTOPEN, ('127.0.0.1', {port}))",
])
def test_a_fast_open_send_cannot_skip_the_port_list(server, act):
    act = act.format(port=server)
    assert guarded(act) == "EPERM"


def test_fast_open_is_refused_for_many_messages_at_once():
    act = "raw(307, socket.socket().detach(), 0, 0, socket.MSG_FASTOPEN)"  # sendmmsg, no message
    assert guarded(act, guard=False) == "ok"
    assert guarded(act) == "EPERM"


@pytest.mark.parametrize("args", [
    "socket.AF_INET, socket.SOCK_STREAM, 262",  # MPTCP: the kernel rule does not see it
    "socket.AF_INET6, socket.SOCK_STREAM, 262",
    "socket.AF_INET, socket.SOCK_SEQPACKET, 0",  # protocol 0 here means SCTP
    "socket.AF_INET, socket.SOCK_DGRAM, 136",  # UDP-Lite
    "40, socket.SOCK_STREAM, 0",  # vsock
    "socket.AF_NETLINK, socket.SOCK_RAW, 9",  # audit
])
def test_an_unusual_socket_is_refused(args):
    assert guarded(f"socket.socket({args})") == "EPERM"


@pytest.mark.parametrize("args", [
    "socket.AF_UNIX, socket.SOCK_STREAM, 0",
    "socket.AF_UNIX, socket.SOCK_SEQPACKET, 0",
    "socket.AF_INET, socket.SOCK_STREAM, 0",
    "socket.AF_INET, socket.SOCK_STREAM | socket.SOCK_NONBLOCK, socket.IPPROTO_TCP",
    "socket.AF_INET6, socket.SOCK_DGRAM, 0",
    "socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP",
    "socket.AF_NETLINK, socket.SOCK_RAW, 0",  # name lookups ask it for the addresses
])
def test_the_sockets_an_install_needs_open(args):
    assert guarded(f"socket.socket({args})") == "ok"


@pytest.mark.parametrize("act", ["socket.socketpair()", "socket.socket().setsockopt(6, 1, 1)"])
def test_the_socket_calls_an_install_needs_still_work(act):
    assert guarded(act) == "ok"


def test_a_tcp_socket_cannot_be_turned_into_another_kind():
    assert guarded("socket.socket().setsockopt(6, 31, b'x')") == "EPERM"


def test_a_pair_of_another_family_is_refused():
    act = "raw(53, 43, 1, 0, 0)"  # a null result pointer: without the guard it stops before a socket is made
    assert guarded(act, guard=False) == "EFAULT"
    assert guarded(act) == "EPERM"


def test_io_uring_is_refused():
    assert guarded("raw(425, 1, 0)") == "EPERM"


def test_an_x32_call_is_refused():
    assert guarded("raw(0x40000000 + 41, 2, 1, 0)") == "EPERM"


def test_a_32_bit_call_is_refused():
    # socket(AF_INET, SOCK_STREAM, 0) by `int 0x80`: push rbx; eax=359; ebx=2; ecx=1; edx=0; int 0x80; pop rbx; ret
    code = "53b867010000bb02000000b901000000ba00000000cd805bc3"
    act = ("exec('''import mmap\n"
           f"m = mmap.mmap(-1, 4096, prot=7); m.write(bytes.fromhex(\"{code}\"))\n"
           "got = ctypes.CFUNCTYPE(ctypes.c_int)(ctypes.addressof(ctypes.c_char.from_buffer(m)))()\n"
           "if got < 0: raise OSError(-got, \"\")''')")
    if guarded(act, guard=False) != "ok":
        pytest.skip("this kernel runs no 32-bit calls")
    assert guarded(act) == "EPERM"


def test_an_abstract_socket_from_outside_is_refused():
    name = f"\0moshpit-test-{os.getpid()}"
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(name)
        s.listen()
        act = f"socket.socket(socket.AF_UNIX).connect({name!r})"
        assert guarded(act, guard=False) == "ok"
        assert guarded(act) == "EPERM"


def test_a_child_of_the_command_is_guarded_too(server):
    child = f"import socket; socket.create_connection(('127.0.0.1', {server}), 10)"
    r = subprocess.run([sys.executable, "-I", "-c", Path(setup_guard.__file__).read_text(), "443",
                        "sh", "-c", '"$0" -I -c "$1"', sys.executable, child],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and "PermissionError" in r.stderr


@pytest.mark.parametrize("command,code", [(["sh", "-c", "exit 3"], 3), (["no-such-command"], 127)])
def test_the_exit_code_is_the_commands_own(command, code):
    r = subprocess.run([sys.executable, "-I", "-c", Path(setup_guard.__file__).read_text(), "443", *command],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == code


@pytest.mark.parametrize("ports", ["no-port", "70000"])  # not a number; a number the kernel refuses
def test_nothing_runs_when_the_rule_cannot_be_set(tmp_path, ports):
    ran = tmp_path / "ran"
    r = subprocess.run([sys.executable, "-I", "-c", Path(setup_guard.__file__).read_text(), ports, "touch", str(ran)],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode != 0 and not ran.exists()


@pytest.mark.parametrize("host,family", [("127.0.0.1", "AF_INET"), ("0.0.0.0", "AF_INET"), ("::1", "AF_INET6")])
def test_the_command_cannot_be_a_server_on_this_computer(host, family):
    act = f"socket.socket(socket.{family}).bind(({host!r}, 0))"
    assert guarded(act, guard=False) == "ok"
    assert guarded(act) == "EACCES"


def test_a_port_the_command_may_connect_to_cannot_be_bound():
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]  # free once closed
    act = f"socket.socket().bind(('127.0.0.1', {port}))"
    assert guarded(act, guard=False) == "ok"
    assert guarded(act, f"443,{port}") == "EACCES"
