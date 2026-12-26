"""Which hosts and addresses setup is let out to. The lookup is a fake: it is the network."""

import asyncio

import pytest

from moshpit import netguard, netpolicy
from tests.test_netguard import LAN4, answers

PUBLIC = "93.184.216.34"  # nothing connects to it
# Never let out, whoever listed the host: one row per class of address.
NEVER = {"loopback": "127.0.0.1", "loopback-v6": "::1", "mapped": "::ffff:127.0.0.1", "network": LAN4,
         "unspecified": "0.0.0.0", "unspecified-v6": "::", "link-local": "169.254.169.254", "link-local-v6": "fe80::1%2",
         "mapped-link-local": "::ffff:169.254.1.1", "metadata": "fd00:ec2::254", "metadata-gce": "fd20:ce::254",
         "metadata-shared": "100.100.100.200", "multicast": "224.0.0.1", "multicast-v6": "ff02::1",
         "reserved": "240.0.0.1", "broadcast": "255.255.255.255", "nat64": "64:ff9b::7f00:1",
         "mapped-metadata": "::ffff:100.100.100.200", "6to4": "2002:a9fe:a9fe::1", "teredo": "2001:0:7f00:1::1",
         "site-local": "fec0::1", "metadata-zone": "fd00:ec2::254%2", "metadata-eks": "fd00:ec2::23",
         "metadata-oracle": "fd00:c1::a9fe:a9fe", "metadata-scaleway": "fd00:42::42",
         "metadata-azure": "168.63.129.16"}
# Let out only for a host of an accepted list.
PRIVATE = {"private": "10.99.99.99", "private-192": "192.168.99.99", "unique-local": "fd12::99", "shared": "100.64.0.9"}
BOTH = pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "default"])


def reached(host="pypi.org", accepted=True, resolve=None):
    return asyncio.run(netpolicy.addresses(host, accepted, resolve or answers(PUBLIC)))


@BOTH
@pytest.mark.parametrize("address", NEVER.values(), ids=NEVER.keys())
def test_an_address_of_a_refused_class_is_never_let_out(accepted, address):
    assert reached(accepted=accepted, resolve=answers(address)) == []


@pytest.mark.parametrize("address", PRIVATE.values(), ids=PRIVATE.keys())
def test_a_private_address_is_let_out_only_for_an_accepted_host(address):
    assert reached(accepted=False, resolve=answers(address)) == []
    assert reached(accepted=True, resolve=answers(address)) == [address]


@BOTH
def test_of_several_addresses_only_those_that_passed_are_given(accepted):
    assert reached(accepted=accepted, resolve=answers("127.0.0.1", "169.254.1.1", PUBLIC, PUBLIC)) == [PUBLIC]


def test_a_name_is_looked_up_once():
    looked = []

    async def changes(host, port):
        looked.append(host)
        return await answers(PUBLIC if len(looked) == 1 else "127.0.0.1")(host, port)

    assert reached(resolve=changes) == [PUBLIC] and looked == ["pypi.org"]


@pytest.mark.parametrize("host", ["localhost", "api.localhost", "127.0.0.1", "127.1", "[::1]", LAN4],
                         ids=["localhost", "subdomain", "loopback", "short", "loopback-v6", "network"])
def test_this_computer_as_written_is_refused_whatever_the_lookup_says(host):
    assert reached(host) == []


def test_an_address_as_written_is_judged_without_a_lookup():
    assert reached("169.254.169.254") == [] == reached("10.99.99.99", accepted=False)
    assert reached("10.99.99.99") == ["10.99.99.99"]


def test_a_name_that_does_not_resolve_gives_nothing():
    assert reached(resolve=answers()) == []


def test_a_lookup_that_never_answers_gives_nothing(monkeypatch):
    async def never(_host, _port):
        await asyncio.Event().wait()

    monkeypatch.setattr(netguard, "RESOLVE_SECONDS", 0)
    assert reached(resolve=never) == []


def test_an_address_in_brackets_is_the_address():
    assert reached("[2606:4700::1]") == ["2606:4700::1"]


def test_nothing_is_let_out_when_own_addresses_cannot_be_read(monkeypatch):
    def unreadable():
        raise OSError("getifaddrs failed")

    monkeypatch.setattr(netguard, "own_addresses", unreadable)  # the operating system, at its boundary
    assert reached() == []


@pytest.mark.parametrize("entry, host, out", [
    ("files.example", "FILES.example", True), ("Files.Example", "files.example", True),
    ("files.example:443", "files.example", True),
    ("files.example", "a.files.example", False), ("files.example", "evilfiles.example", False),
    ("files.example", "files.example.evil.test", False), ("files.example:8443", "files.example", False),
    ("*.files.example", "a.files.example", True), ("*.files.example", "a.b.files.example", True),
    ("*.files.example", "files.example", False), ("*.files.example", "evilfiles.example", False),
    ("*.files.example", ".files.example", False)])
def test_an_entry_matches_a_whole_host_name_and_a_wildcard_only_names_below_it(entry, host, out):
    assert netpolicy.listed(host, (entry,)) is out


@pytest.mark.parametrize("on_list, accepted, hint", [(False, True, True), (False, False, True), (True, False, True),
                                                     (True, True, False)])
def test_a_refusal_names_the_host_and_says_what_can_be_done(on_list, accepted, hint):
    text = netpolicy.refusal_text("mirror.example", on_list, accepted)
    assert "mirror.example" in text
    assert ("add it to the project's allowed hosts if it is your own mirror" in text) is hint
    assert ("resolve" in text) is on_list  # a name that does not resolve ends up here too


@pytest.mark.parametrize("host", ["a\n\x1b[2Jb.example", "p\u0443pi.b.example"], ids=["control", "lookalike"])
def test_a_refusal_shows_only_plain_characters_of_the_host(host):
    text = netpolicy.refusal_text(host, False, False)
    assert text.isprintable() and text.isascii() and "b.example" in text
