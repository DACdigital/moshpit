"""Which hosts and addresses a command that may reach package registries is let out to. It opens no connection: the one
that does connects only to what `addresses` returned, so the address it uses is the address judged here."""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Sequence

from moshpit import netguard

# The hosts of a project that has accepted no list of its own; agent Bash uses the same.
DEFAULT_HOSTS = ("pypi.org", "files.pythonhosted.org", "registry.npmjs.org", "github.com",
                 "objects.githubusercontent.com")
# Where clouds serve a machine its credentials, outside the link-local range.
_METADATA = tuple(map(ipaddress.ip_address, (
    "fd00:ec2::254", "fd00:ec2::23", "fd20:ce::254", "fd00:c1::a9fe:a9fe", "fd00:42::42", "100.100.100.200",
    "168.63.129.16")))
MIRROR_HINT = "add it to the project's allowed hosts if it is your own mirror"

Resolve = Callable[..., Awaitable[list]]


def listed(host: str, hosts: Sequence[str]) -> bool:
    """An entry is a whole host name; `*.name` is every name below `name`. An entry with another port than 443 lets
    nothing out."""
    host = host.lower()
    for entry in hosts:
        name, _, port = entry.lower().partition(":")
        below = name[1:] if name.startswith("*.") else ""
        if port in ("", "443") and (host == name or (below and host.endswith(below) and len(host) > len(below))):
            return True
    return False


async def _may_reach(address: str, accepted: bool) -> bool:
    """May this address be let out? Never this computer or the unspecified address (netguard), a link-local,
    site-local, metadata, multicast or reserved one, nor a 6to4 or Teredo one (they carry an IPv4 address inside). A
    mapped address is judged as the IPv4 address the kernel connects to. A private one only for a host of a list a
    person accepted."""
    ip = ipaddress.ip_address(address.partition("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if (getattr(ip, "sixtofour", None) or getattr(ip, "teredo", None) or getattr(ip, "is_site_local", False)
            or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip in _METADATA):
        return False
    return (accepted or ip.is_global) and await netguard.refusal(str(ip)) is None


async def addresses(host: str, accepted: bool, resolve: Resolve | None = None) -> list[str]:
    """The addresses of `host` that may be reached, none when it may not. `accepted`: the host is on a list a person
    accepted. A name is looked up once. A name that does not resolve gives none, as does a computer whose own addresses
    cannot be read."""
    try:
        if netguard.written_as_own(host):
            return []
        try:  # an address as written needs no lookup
            infos = socket.getaddrinfo(host.strip("[]"), None, flags=socket.AI_NUMERICHOST)
        except (OSError, UnicodeError):
            lookup = resolve or asyncio.get_running_loop().getaddrinfo
            infos = await asyncio.wait_for(lookup(host, None), netguard.RESOLVE_SECONDS)
    except (OSError, UnicodeError):  # a timeout is an OSError too
        return []
    return [a for a in dict.fromkeys(str(i[4][0]) for i in infos) if await _may_reach(a, accepted)]


def refusal_text(host: str, on_list: bool, accepted: bool) -> str:
    """What the person reads when setup was not let out to `host`. The host is what setup asked for: it is escaped
    when it holds anything that is not plain text."""
    if not (host.isascii() and host.isprintable()):
        host = ascii(host)
    if not on_list:
        return f"setup may not reach {host}, which is not an allowed host: {MIRROR_HINT}"
    if not accepted:
        return (f"setup may not reach {host}: no public address was found for it (check that the name resolves here); "
                f"{MIRROR_HINT}")
    return f"setup may not reach {host}: it does not resolve here, or only to addresses that moshpit never lets out"
