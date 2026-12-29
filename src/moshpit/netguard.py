"""Which hosts are this computer. A run gets no network connection to it: the sandbox denies these hosts where the
connection is made, and the permission callback refuses them before it asks anybody."""

import asyncio
import ctypes
import ipaddress
import re
import socket
import sys
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

# The CLI's name for a network request of the sandbox in the permission callback.
NETWORK_TOOL = "SandboxNetworkAccess"
RESOLVE_SECONDS = 5.0
# A lookup answer that says there is no such name; any other failure leaves the question open.
_NO_SUCH_NAME = (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME))
# The last part of a host that a URL parser takes as an IPv4 number.
_NUMBER = re.compile(r"[0-9]+|0x[0-9a-f]*")
# What the sandbox denies next to the addresses of the machine.
ALWAYS_DENIED = ("localhost", "*.localhost", "127.0.0.1", "::1", "0.0.0.0", "::")
OWN_HOST_DENY = ("moshpit gives a run no network access to this computer, and nobody can approve it. "
                 "Do not try another name or address for it.")
URL_UNCLEAR = ("moshpit cannot tell which host this URL names, so it refuses it. Write an http or https URL with a plain "
               "host; write a name with other than ASCII letters in its punycode form.")
# The part of a URL between `//` and the path that every parser reads alike: name@, host, :port.
_AUTHORITY = re.compile(r"(?:[^@\\]*@)?(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+)(?::[0-9]*)?")


class _Ifaddrs(ctypes.Structure):
    """The first fields of `struct ifaddrs`, the same on Linux and the BSDs."""


_Ifaddrs._fields_ = [("next", ctypes.POINTER(_Ifaddrs)), ("name", ctypes.c_char_p), ("flags", ctypes.c_uint),
                     ("addr", ctypes.c_void_p)]


def sockaddr_ip(raw: bytes, bsd: bool) -> str | None:
    """The IP address in the bytes of a `struct sockaddr`, or None for another family. The BSDs (macOS) keep a length
    byte before the family."""
    family = raw[1] if bsd else int.from_bytes(raw[:2], sys.byteorder)
    if family == socket.AF_INET:
        return socket.inet_ntop(socket.AF_INET, raw[4:8])
    if family != socket.AF_INET6:
        return None
    address = bytearray(raw[8:24])
    if bsd and address[0] == 0xFE and address[1] & 0xC0 == 0x80:
        address[2:4] = b"\0\0"  # their kernel puts the interface number there
    return socket.inet_ntop(socket.AF_INET6, bytes(address))


def own_addresses(libc: Any = None) -> tuple[str, ...]:
    """Every IPv4 and IPv6 address of this machine's interfaces, as they are now. Raises OSError when they cannot be
    read, or when the answer has no loopback address and so cannot be right."""
    libc = libc or ctypes.CDLL(None, use_errno=True)
    first = ctypes.POINTER(_Ifaddrs)()
    if libc.getifaddrs(ctypes.byref(first)) != 0:
        raise OSError(ctypes.get_errno(), "getifaddrs failed")
    bsd = not sys.platform.startswith("linux")
    found: dict[str, None] = {}
    try:
        entry = first
        while entry:
            where = entry.contents.addr
            if where:
                head = ctypes.string_at(where, 2)
                family = head[1] if bsd else int.from_bytes(head, sys.byteorder)
                size = 8 if family == socket.AF_INET else 24 if family == socket.AF_INET6 else 0
                if size and (address := sockaddr_ip(ctypes.string_at(where, size), bsd)):
                    found[address] = None
            entry = entry.contents.next
    finally:
        libc.freeifaddrs(first)
    if not any(ipaddress.ip_address(a).is_loopback for a in found):
        raise OSError("no loopback address among the addresses of this machine")
    return tuple(found)


def _bare(host: str) -> str:
    """The host without port, brackets and final dot."""
    h = host.strip().lower()
    if h.startswith("["):
        h = h[1:].partition("]")[0]
    elif h.count(":") == 1:
        h = h.partition(":")[0]
    return h.rstrip(".")


def _binds(address: str) -> bool:
    """Does the kernel take this as an address of this machine?"""
    try:
        with socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind((address, 0))
    except OSError:
        return False
    return True


def _is_own(address: str, own: set) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_unspecified or (ip.version == 4 and ip.packed[0] == 0) or ip in own or _binds(str(ip))


def _as_written(host: str, own: set) -> bool | None:
    """Is a bare host this computer, told without a lookup? None for a name that has to be resolved."""
    if host in ("", "*", "localhost") or host.endswith(".localhost"):
        return True
    try:  # also the short and numeric forms of an address, such as 127.1
        found = socket.getaddrinfo(host, None, flags=socket.AI_NUMERICHOST)
    except (OSError, UnicodeError):
        return None
    return any(_is_own(str(info[4][0]), own) for info in found)


def _own() -> set:
    return {ipaddress.ip_address(a) for a in own_addresses()}


def written_as_own(host: str) -> bool:
    """True when the text of a host names this computer. A name is not looked up: the sandbox checks the address."""
    return _as_written(_bare(host), _own()) is True


async def refusal(host: str, resolve: Callable[..., Awaitable[list]] | None = None,
                  seconds: float = RESOLVE_SECONDS, absent_ok: bool = False) -> str | None:
    """Why a run may not reach this host, or None when it is another computer. A name is looked up off the event loop;
    one that does not resolve is refused, unless `absent_ok` and there is no such name."""
    bare = _bare(host)
    try:
        own = _own()
        known = _as_written(bare, own)
        if known is None:
            try:
                found = await asyncio.wait_for((resolve or asyncio.get_running_loop().getaddrinfo)(bare, None), seconds)
            except (OSError, UnicodeError) as e:  # a timeout is an OSError too
                if absent_ok and isinstance(e, socket.gaierror) and e.errno in _NO_SUCH_NAME:
                    return None
                return f"The name {bare} does not resolve, so moshpit refuses it. Check how it is written."
            known = any(_is_own(info[4][0], own) for info in found)
    except OSError:
        return "moshpit cannot read the addresses of this computer, so it refuses every network request."
    return OWN_HOST_DENY if known else None


async def url_refusal(url: str, resolve: Callable[..., Awaitable[list]] | None = None) -> str | None:
    """Why WebFetch may not ask for this URL, or None. WebFetch follows a redirect between a name and its `www.` form
    without a new call, so both are checked."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return URL_UNCLEAR
    authority = _AUTHORITY.fullmatch(parts.netloc)
    if parts.scheme not in ("http", "https") or not authority:
        return URL_UNCLEAR
    host = authority[1].lower().rstrip(".")
    numbered = _NUMBER.fullmatch(host.rsplit(".", 1)[-1])
    if numbered:  # the CLI reads it as an address, so it is never looked up as a name
        try:
            socket.getaddrinfo(host, None, flags=socket.AI_NUMERICHOST)
        except (OSError, UnicodeError):
            return URL_UNCLEAR
    if why := await refusal(host, resolve):
        return why
    if numbered or host.startswith("["):  # an address has no `www.` form
        return None
    name = host.removeprefix("www.")
    twin = name if host != name else f"www.{name}"
    return await refusal(twin, resolve, absent_ok=True)
