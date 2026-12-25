"""Which hosts are this computer. A run gets no network connection to it, and nobody can approve one."""

import asyncio
import socket

import pytest

from moshpit import netguard

# "" when there is none, so the module still loads and the test of the addresses says what is missing
LAN4 = next((a for a in netguard.own_addresses() if "." in a and not a.startswith("127.")), "")
# documentation ranges (RFC 5737, RFC 3849): no machine has them
ELSEWHERE = "192.0.2.10"

OWN = ("localhost", "LocalHost.", "api.localhost", "*", "", "127.0.0.1", "127.0.0.2", "127.200.3.4", "127.1",
       "2130706433", "0x7f.1", "0.0.0.0", "0", "0.1.2.3", "::1", "[::1]", "::", "::ffff:127.0.0.1",
       "0:0:0:0:0:0:0:1", "localhost:8000", "127.0.0.1:80", "[::1]:80", LAN4, f"{LAN4}:80", f"::ffff:{LAN4}",
       f"[::ffff:{LAN4}]:443")


def answers(*addresses):
    """A resolver that gives these addresses for any name, or fails when there are none."""
    async def resolve(_host, _port):
        if not addresses:
            raise socket.gaierror("unknown name")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in addresses]

    return resolve


def refusal(host, resolve=None):
    return asyncio.run(netguard.refusal(host, resolve or answers(ELSEWHERE)))


@pytest.mark.parametrize("host", OWN, ids=[f"form-{i}" for i in range(len(OWN))])
def test_this_computer_is_refused_however_it_is_written(host):
    assert refusal(host) == netguard.OWN_HOST_DENY


# one test for all: each CI machine has other addresses, and every part must collect the same tests
def test_every_address_of_this_computer_is_refused_also_with_a_zone():
    for address in netguard.own_addresses():
        assert refusal(address) == netguard.OWN_HOST_DENY, address
        if ":" in address:
            assert refusal(f"[{address}%1]:80") == netguard.OWN_HOST_DENY, address


@pytest.mark.parametrize("address", ["127.0.0.1", "127.9.9.9", "::1", "0.0.0.0", "::ffff:127.0.0.1", LAN4],
                         ids=["loopback", "loopback-range", "loopback-v6", "unspecified", "mapped", "network"])
def test_a_name_that_resolves_here_is_refused(address):
    assert refusal("dev.example", answers(ELSEWHERE, address)) == netguard.OWN_HOST_DENY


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
    assert "127.0.0.1" in found and LAN4 in found and len(found) == len(set(found))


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


# a URL ----------------------------------------------------------------------------------------

def url_refusal(url, resolve=None):
    return asyncio.run(netguard.url_refusal(url, resolve or answers(ELSEWHERE)))


OWN_URLS = ["http://127.0.0.1/", "https://127.0.0.1:8797/a?b=1", "HTTPS://LocalHost./", "https://api.localhost/",
            "https://127.1/", "https://2130706433/", "https://0x7f.1/", "https://0177.0.0.1/", "https://0.0.0.0/",
            "https://[::1]:8/", "https://[::ffff:127.0.0.1]/", "https://name@127.0.0.1/"]
# URLs that two readers could take to name different hosts, or that name none
UNCLEAR_URLS = ["", "127.0.0.1", "ftp://example.org/", "https:///a", "https:127.0.0.1", "https:\\\\127.0.0.1",
                "https://127.0.0.1\\@example.org/", "https://%31%32%37.0.0.1/", "https://１２７.0.0.1/",
                "https://127。0。0。1/", "https://example .org/", "https://[::1", "https://example.org:x/",
                # a last part that is a number makes it an address, never a name to look up
                "https://127.0x.0x.1/", "https://0x/", "https://0x7f.0x.0x./", f"https://{'a' * 70}.1/"]
OTHER_URLS = ["https://example.org", "http://dev.example:8443/a%31?b=\\#c", "https://www.example.org/",
              "https://name@example.org/", f"https://{ELSEWHERE}/", "https://[2001:db8::1]:443/",
              "https://xn--mnchen-3ya.example/", " https://example.org/ "]


@pytest.mark.parametrize("url", OWN_URLS)
def test_a_url_for_this_computer_is_refused(url):
    assert url_refusal(url) == netguard.OWN_HOST_DENY


@pytest.mark.parametrize("url", UNCLEAR_URLS)
def test_a_url_whose_host_is_not_plain_is_refused_and_the_agent_is_told_why(url):
    assert url_refusal(url) == netguard.URL_UNCLEAR


@pytest.mark.parametrize("url", OTHER_URLS)
def test_a_url_for_another_computer_is_not_refused(url):
    assert url_refusal(url) is None


def test_a_url_with_an_address_is_told_without_a_lookup():
    asked = []

    async def resolve(host, port):
        asked.append(host)
        return await answers(ELSEWHERE)(host, port)

    hosts = (ELSEWHERE, f"{ELSEWHERE}.", "[2001:db8::1]")
    assert [url_refusal(f"https://{host}/", resolve) for host in hosts] == [None, None, None]
    assert asked == []


@pytest.mark.parametrize("asked, twin", [("dev.example", "www.dev.example"), ("www.dev.example", "dev.example"),
                                         ("WWW.dev.example", "dev.example")])
def test_a_url_is_refused_when_the_name_with_or_without_www_is_this_computer(asked, twin):
    """WebFetch follows a redirect between the two without a new call."""
    async def resolve(host, port):
        return await answers("127.0.0.1" if host == twin else ELSEWHERE)(host, port)

    async def only_the_asked(host, port):
        if host != asked.lower():
            raise socket.gaierror(socket.EAI_NONAME, "unknown")
        return await answers(ELSEWHERE)(host, port)

    assert url_refusal(f"https://{asked}/", resolve) == netguard.OWN_HOST_DENY
    assert url_refusal(f"https://{asked}/", only_the_asked) is None


# the second has the number of "no such name" but is not an answer of the lookup
@pytest.mark.parametrize("error", [socket.gaierror(socket.EAI_AGAIN, "try again"), OSError(socket.EAI_NONAME, "other")],
                         ids=["for-now", "another-error"])
def test_a_url_is_refused_when_the_www_twin_cannot_be_looked_up(error):
    async def resolve(host, port):
        if host == "www.dev.example":
            raise error
        return await answers(ELSEWHERE)(host, port)

    why = url_refusal("https://dev.example/", resolve)
    assert why and "www.dev.example" in why and why != netguard.OWN_HOST_DENY
