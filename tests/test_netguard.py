"""Which hosts are this computer. A run gets no network connection to it, and nobody can approve one."""

import asyncio
import socket

import pytest

from moshpit import netguard

# documentation ranges (RFC 5737, RFC 3849): no machine has them
ELSEWHERE = "192.0.2.10"

OWN = ("localhost", "LocalHost.", "api.localhost", "*", "", "127.0.0.1", "127.0.0.2", "127.200.3.4", "127.1",
       "2130706433", "0x7f.1", "0.0.0.0", "0", "0.1.2.3", "::1", "[::1]", "::", "::ffff:127.0.0.1",
       "0:0:0:0:0:0:0:1", "localhost:8000", "127.0.0.1:80", "[::1]:80")


def answers(*addresses):
    """A resolver that gives these addresses for any name, or fails when there are none."""
    async def resolve(_host, _port):
        if not addresses:
            raise socket.gaierror("unknown name")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in addresses]

    return resolve


def refusal(host, resolve=None):
    return asyncio.run(netguard.refusal(host, resolve or answers(ELSEWHERE)))


@pytest.mark.parametrize("host", OWN)
def test_this_computer_is_refused_however_it_is_written(host):
    assert refusal(host) == netguard.OWN_HOST_DENY


# Test ids are fixed text: what this machine has is read inside a test, never while the module loads.
def network_address():
    return next(a for a in netguard.own_addresses() if "." in a and not a.startswith("127."))


@pytest.mark.parametrize("form", ["{}", "{}:80", "::ffff:{}", "[::ffff:{}]:443"])
def test_the_network_address_is_refused_however_it_is_written(form):
    assert refusal(form.format(network_address())) == netguard.OWN_HOST_DENY


def test_every_address_of_this_computer_is_refused_also_with_a_zone():
    for address in netguard.own_addresses():
        assert refusal(address) == netguard.OWN_HOST_DENY, address
        if ":" in address:
            assert refusal(f"[{address}%1]:80") == netguard.OWN_HOST_DENY, address


@pytest.mark.parametrize("address", ["127.0.0.1", "127.9.9.9", "::1", "0.0.0.0", "::ffff:127.0.0.1"])
def test_a_name_that_resolves_here_is_refused(address):
    assert refusal("dev.example", answers(ELSEWHERE, address)) == netguard.OWN_HOST_DENY


def test_a_name_that_resolves_to_the_network_address_is_refused():
    assert refusal("dev.example", answers(ELSEWHERE, network_address())) == netguard.OWN_HOST_DENY


@pytest.mark.parametrize("host", ["example.org", "example.org:443", "sub.localhost.example", ELSEWHERE,
                                  "2001:db8::1", "[2001:db8::1]:443"])
def test_another_computer_is_not_refused(host):
    assert refusal(host) is None


def test_a_name_that_does_not_resolve_is_refused_and_the_message_says_so():
    why = refusal("no-such.example", answers())
    assert why and "no-such.example" in why and "does not resolve" in why and why != netguard.OWN_HOST_DENY


def test_a_lookup_that_hangs_is_refused_as_not_resolved():
    async def never(_host, _port):
        await asyncio.Event().wait()

    why = asyncio.run(netguard.refusal("slow.example", never, seconds=0))
    assert why and "does not resolve" in why


def test_every_host_is_refused_when_the_addresses_cannot_be_read(monkeypatch):
    def unreadable():
        raise OSError("getifaddrs failed")

    monkeypatch.setattr(netguard, "own_addresses", unreadable)  # the operating system, at its boundary
    why = refusal(ELSEWHERE)
    assert why and "cannot read the addresses" in why


def test_an_address_the_kernel_binds_is_refused_also_when_no_interface_lists_it():
    group = "224.0.0.1"  # a multicast group: it can be bound, and no interface has it as its address
    assert group not in netguard.own_addresses() and refusal(group) == netguard.OWN_HOST_DENY


def test_the_addresses_of_this_computer_include_loopback_and_a_network_address():
    found = netguard.own_addresses()
    assert "127.0.0.1" in found and network_address() in found and len(found) == len(set(found))


@pytest.mark.parametrize("status, said", [(-1, "getifaddrs failed"), (0, "no loopback address")],
                         ids=["the-call-fails", "an-empty-answer"])
def test_an_unusable_answer_of_the_c_library_is_an_error(status, said):
    class Library:
        def getifaddrs(self, _first):
            return status

        def freeifaddrs(self, _first):
            pass

    with pytest.raises(OSError, match=said):
        netguard.own_addresses(Library())


# the socket address as Linux and as the BSDs (macOS) lay it out: family, then port, then the address
@pytest.mark.parametrize("raw, bsd, address", [
    (socket.AF_INET.to_bytes(2, "little") + b"\0\0" + bytes([192, 0, 2, 1]), False, "192.0.2.1"),
    (bytes([16, socket.AF_INET]) + b"\0\0" + bytes([192, 0, 2, 1]), True, "192.0.2.1"),
    (socket.AF_INET6.to_bytes(2, "little") + bytes(6) + socket.inet_pton(socket.AF_INET6, "2001:db8::2"), False,
     "2001:db8::2"),
    # the BSDs put the interface number inside a link-local address
    (bytes([28, socket.AF_INET6]) + bytes(6) + socket.inet_pton(socket.AF_INET6, "fe80:4::1"), True, "fe80::1"),
    ((17).to_bytes(2, "little") + bytes(22), False, None),
])
def test_a_socket_address_is_read(raw, bsd, address):
    assert netguard.sockaddr_ip(raw, bsd) == address
