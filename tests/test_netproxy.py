"""The proxy that is the only way out for a setup command: https to listed hosts, never to this computer. The lookup and
the far side of a connection are fakes: they are the network."""

import contextlib
import logging
import os
import socket
import stat

import pytest

from moshpit import netproxy
from tests.test_netguard import ELSEWHERE, LAN4, answers

OTHER = "192.0.2.20"


class Net:
    """The network: every connection the proxy opens, and the far end of each."""

    def __init__(self):
        self.opened, self.far = [], []

    def connect(self, address):
        near, far = socket.socketpair()
        far.settimeout(10)
        self.opened.append(address)
        self.far.append(far)
        return near


@pytest.fixture
def net():
    n = Net()
    yield n
    for s in n.far:
        s.close()


def proxy(net, hosts=("files.example",), resolve=None, **limits):
    return netproxy.serving(hosts, resolve=resolve or answers(ELSEWHERE), connect=net.connect, **limits)


@contextlib.contextmanager
def asking(path, line):
    """(the client socket, the status code) after sending one request line."""
    with socket.socket(socket.AF_UNIX) as c:
        c.settimeout(10)
        c.connect(path)
        c.sendall(f"{line}\r\nHost: x\r\n\r\n".encode("latin-1"))
        head = b""
        while b"\r\n\r\n" not in head and (chunk := c.recv(1)):
            head += chunk
        yield c, head.split(b" ")[1].decode() if head else ""


def status(path, target, verb="CONNECT"):
    with asking(path, f"{verb} {target} HTTP/1.1") as (_, code):
        return code


def test_a_listed_host_is_tunnelled_both_ways(net):
    with proxy(net) as path, asking(path, "CONNECT files.example:443 HTTP/1.1") as (c, code):
        assert code == "200" and net.opened == [(ELSEWHERE, 443)]
        c.sendall(b"hello")
        assert net.far[0].recv(5) == b"hello"
        net.far[0].sendall(b"there")
        assert c.recv(5) == b"there"


def test_it_connects_to_the_address_it_checked_and_looks_a_name_up_once(net):
    looked = []

    async def changes(host, port):
        looked.append(host)
        return await answers(ELSEWHERE if len(looked) == 1 else "127.0.0.1")(host, port)

    with proxy(net, resolve=changes) as path:
        assert status(path, "files.example:443") == "200"
    assert looked == ["files.example"] and net.opened == [(ELSEWHERE, 443)]


@pytest.mark.parametrize("address", ["127.0.0.1", "::1", "0.0.0.0", "::ffff:127.0.0.1", LAN4],
                         ids=["loopback", "v6", "unspecified", "mapped", "network"])
def test_a_listed_name_that_leads_to_this_computer_is_refused(net, address):
    with proxy(net, resolve=answers(OTHER, address)) as path:
        assert status(path, "files.example:443") == "403"
    assert net.opened == []


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "127.1", "[::1]", LAN4])
def test_this_computer_is_refused_even_when_listed(net, host):
    with proxy(net, hosts=(host.strip("[]"), host)) as path:
        assert status(path, f"{host}:443") == "403"
    assert net.opened == []


@pytest.mark.parametrize("verb, target", [
    ("CONNECT", "files.example:80"), ("CONNECT", "files.example:8443"), ("CONNECT", "files.example"),
    ("CONNECT", "name@files.example:443"), ("GET", "http://files.example/a"), ("POST", "https://files.example/a")])
def test_only_https_is_let_out(net, verb, target):
    with proxy(net) as path:
        assert status(path, target, verb) == "403"
    assert net.opened == []


@pytest.mark.parametrize("entry, host, code", [
    ("files.example", "FILES.example", "200"), ("files.example:443", "files.example", "200"),
    ("files.example", "a.files.example", "403"), ("files.example", "evilfiles.example", "403"),
    ("files.example", "files.example.evil.test", "403"), ("files.example:8443", "files.example", "403"),
    ("*.files.example", "a.files.example", "200"), ("*.files.example", "a.b.files.example", "200"),
    ("*.files.example", "files.example", "403"), ("*.files.example", "evilfiles.example", "403")])
def test_an_entry_matches_a_whole_host_name_and_a_wildcard_only_names_below_it(net, entry, host, code):
    with proxy(net, hosts=(entry,)) as path:
        assert status(path, f"{host}:443") == code


@pytest.mark.parametrize("hosts, code", [(None, "200"), ((), "403")])
def test_no_list_means_the_default_one_and_an_empty_list_means_none(net, hosts, code):
    with proxy(net, hosts=hosts) as path:
        assert status(path, "pypi.org:443") == code


def test_the_socket_is_private_and_nothing_is_left_afterwards(net):
    with proxy(net) as path:
        assert stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode) == 0o700
        with asking(path, "CONNECT files.example:443 HTTP/1.1") as (c, _):
            pass
        held = socket.socket(socket.AF_UNIX)
        held.settimeout(10)
        held.connect(path)
        held.sendall(b"CONNECT files.example:443 HTTP/1.1\r\n\r\n")
        assert b"200" in held.recv(100)
    with held:
        assert held.recv(100) == b""  # an open tunnel ends with the proxy
    assert not os.path.exists(os.path.dirname(path))


def test_two_proxies_never_share_a_socket(net):
    with proxy(net, hosts=("a.example",)) as one, proxy(net, hosts=("b.example",)) as two:
        assert one != two
        assert status(one, "b.example:443") == "403" and status(two, "a.example:443") == "403"


def test_connections_over_the_limit_are_refused(net):
    with proxy(net, max_connections=2) as path:
        assert [status(path, "files.example:443") for _ in range(3)] == ["200", "200", "503"]


@pytest.mark.parametrize("from_far", [False, True], ids=["out", "in"])
def test_bytes_over_the_limit_end_the_tunnel(net, from_far):
    with proxy(net, max_bytes=10) as path, asking(path, "CONNECT files.example:443 HTTP/1.1") as (c, _):
        src, dst = (net.far[0], c) if from_far else (c, net.far[0])
        src.sendall(b"x" * 100)
        got = b""
        while chunk := dst.recv(200):
            got += chunk
        assert len(got) <= 10


def test_a_quiet_tunnel_and_a_quiet_client_are_ended(net):
    with proxy(net, idle_seconds=0.2) as path:
        with asking(path, "CONNECT files.example:443 HTTP/1.1") as (c, _):
            assert c.recv(100) == b""
        with socket.socket(socket.AF_UNIX) as c:
            c.settimeout(10)
            c.connect(path)
            c.sendall(b"CONNECT files.ex")
            assert b"200" not in c.recv(100)


def test_the_log_names_hosts_and_nothing_else(net, caplog):
    caplog.set_level(logging.DEBUG, logger="moshpit.netproxy")
    with proxy(net) as path:
        status(path, "blocked.example:443")
        status(path, "http://other.example/private/path?key=abc", "GET")
        with asking(path, "CONNECT files.example:443 HTTP/1.1") as (c, _):
            c.sendall(b"private-content")
            net.far[0].recv(100)
    assert "blocked.example" in caplog.text and "files.example" in caplog.text
    for hidden in ("private", "key=abc", "http://", ELSEWHERE):
        assert hidden not in caplog.text
