"""The proxy that is the only way out for a setup command. The lookup and the far side of a connection are fakes: they
are the network. Which hosts and addresses pass is tested in test_netpolicy.py."""

import contextlib
import logging
import os
import socket
import stat

import pytest

from moshpit import netproxy
from tests.test_netguard import answers

FIRST, SECOND = "93.184.216.34", "93.184.216.35"  # nothing connects to them


class Net:
    """The network: every connection the proxy opens, and the far end of each."""

    def __init__(self, dead=()):
        self.opened, self.far, self.dead = [], [], dead

    def connect(self, address):
        if address[0] in self.dead:
            raise OSError("unreachable")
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
    return netproxy.serving(hosts, resolve=resolve or answers(FIRST), connect=net.connect, **limits)


@contextlib.contextmanager
def asking(path, line="CONNECT files.example:443 HTTP/1.1", then=b""):
    """(the client socket, the status code) after sending one request line."""
    with socket.socket(socket.AF_UNIX) as c:
        c.settimeout(10)
        c.connect(path)
        c.sendall(f"{line}\r\nHost: x\r\n\r\n".encode("latin-1") + then)
        head = b""
        while b"\r\n\r\n" not in head and (chunk := c.recv(1)):
            head += chunk
        yield c, head.split(b" ")[1].decode() if head else ""


def status(path, target="files.example:443", verb="CONNECT"):
    with asking(path, f"{verb} {target} HTTP/1.1") as (_, code):
        return code


def test_a_listed_host_is_tunnelled_both_ways(net):
    with proxy(net) as path, asking(path, then=b"early") as (c, code):
        assert code == "200" and net.opened == [(FIRST, 443)]
        assert net.far[0].recv(5) == b"early"
        c.sendall(b"hello")
        assert net.far[0].recv(5) == b"hello"
        net.far[0].sendall(b"there")
        assert c.recv(5) == b"there"


@pytest.mark.parametrize("verb, target", [
    ("CONNECT", "files.example:80"), ("CONNECT", "files.example:8443"), ("CONNECT", "files.example"),
    ("CONNECT", "name@files.example:443"), ("CONNECT", "other.example:443"), ("GET", "http://files.example/a"),
    ("POST", "https://files.example/a"), ("GET", "files.example:443")])
def test_only_https_to_a_listed_host_is_let_out(net, verb, target):
    with proxy(net) as path:
        assert status(path, target, verb) == "403"
    assert net.opened == []


@pytest.mark.parametrize("target", ["evil.test/.files.example:443", "evil.test\0.files.example:443"])
def test_a_host_that_is_not_a_plain_name_is_refused_also_under_a_wildcard(net, target):
    with proxy(net, hosts=("*.files.example",)) as path:
        assert status(path, target) == "403"
    assert net.opened == []


def test_no_list_means_the_built_in_one_and_its_refusals_are_kept(net):
    said = []
    with proxy(net, hosts=None, resolve=answers("10.99.99.99"), refusals=said) as path:
        assert [status(path, "pypi.org:443") for _ in range(2)] == ["403", "403"]
        with asking(path, "CONNECT mirror.example:443 HTTP/1.1") as (c, _):
            assert b"mirror.example" in c.recv(300)
    assert [("pypi.org" in said[0]), ("mirror.example" in said[1]), len(said)] == [True, True, 2]
    with proxy(net, hosts=None) as path:
        assert status(path, "pypi.org:443") == "200"
    with proxy(net, hosts=()) as path:  # an accepted empty list lets nothing out
        assert status(path, "pypi.org:443") == "403"


@pytest.mark.parametrize("sent, half_closed, answer", [(b"CONNECT files.ex", True, b""),
                                                       (b"CONNECT " + b"x" * 9000, False, b"HTTP/1.1 403")],
                         ids=["gone", "too-long"])
def test_a_request_that_never_ends_is_given_up(net, sent, half_closed, answer):
    with proxy(net) as path, socket.socket(socket.AF_UNIX) as c:
        c.settimeout(10)
        c.connect(path)
        c.sendall(sent)
        if half_closed:
            c.shutdown(socket.SHUT_WR)
        assert c.recv(100)[:12] == answer


def test_only_a_host_a_person_wrote_on_the_list_may_lead_to_a_private_address(net):
    private = answers("10.99.99.99")
    with proxy(net, hosts=None, resolve=private) as path:
        assert status(path, "pypi.org:443") == "403"
    with proxy(net, hosts=("mirror.example",), resolve=private) as path:  # pypi.org is not on it
        assert [status(path, f"{h}:443") for h in ("mirror.example", "pypi.org")] == ["200", "403"]
    with proxy(net, hosts=("mirror.example", "pypi.org"), resolve=private) as path:
        assert status(path, "pypi.org:443") == "200"


def test_the_next_address_is_tried_when_one_cannot_be_reached(net):
    net.dead = (FIRST,)
    with proxy(net, resolve=answers(FIRST, SECOND)) as path:
        assert status(path) == "200"
    with proxy(net) as path:
        assert status(path) == "502"
    assert net.opened == [(SECOND, 443)]


def test_the_socket_is_private_and_nothing_is_left_afterwards(net):
    with proxy(net) as path:
        assert stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode) == 0o700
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
        assert [status(path) for _ in range(3)] == ["200", "200", "503"]


@pytest.mark.parametrize("from_far", [False, True], ids=["out", "in"])
def test_bytes_over_the_limit_end_the_tunnel(net, from_far):
    with proxy(net, max_bytes=10) as path, asking(path) as (c, _):
        src, dst = (net.far[0], c) if from_far else (c, net.far[0])
        src.sendall(b"x" * 100)
        got = b""
        while chunk := dst.recv(200):
            got += chunk
        assert got == b"x" * 10


def test_a_quiet_tunnel_and_a_quiet_client_are_ended(net):
    with proxy(net, idle_seconds=0.2) as path:
        with asking(path) as (c, _):
            assert c.recv(100) == b""
        with socket.socket(socket.AF_UNIX) as c:
            c.settimeout(10)
            c.connect(path)
            c.sendall(b"CONNECT files.ex")
            assert c.recv(100) == b""


def test_the_log_names_hosts_and_nothing_else(net, caplog):
    caplog.set_level(logging.DEBUG, logger="moshpit.netproxy")
    with proxy(net) as path:
        status(path, "blocked.example:443")
        status(path, "http://other.example/private/path?key=abc", "GET")
        with asking(path) as (c, _):
            c.sendall(b"private-content")
            net.far[0].recv(100)
    assert "blocked.example" in caplog.text and "files.example" in caplog.text
    for hidden in ("private", "key=abc", "http://", FIRST):
        assert hidden not in caplog.text
