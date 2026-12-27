"""The kernel rule for a setup command, which shares this computer's network: TCP only to the listed ports, on any
address, no TCP bind, and no abstract unix socket from outside. It is what keeps setup away from moshpit's own server.

Run as `python -I -c <this file> <port,port> command...` inside the sandbox: the rule is set on this process, then the
command takes its place. Standard library only, so that nothing of moshpit is bound into the sandbox."""

import ctypes
import os
import platform
import struct
import sys

# x86_64 system call numbers: no other processor is supported
SOCKET, SENDTO, SENDMSG, SOCKETPAIR, SETSOCKOPT, SENDMMSG, IO_URING_SETUP = 41, 44, 46, 53, 54, 307, 425
CREATE_RULESET, ADD_RULE, RESTRICT_SELF = 444, 445, 446
_libc = ctypes.CDLL(None, use_errno=True)
_libc.syscall.restype = ctypes.c_long


def _call(number: int, *args: int | bytes) -> int:
    got = _libc.syscall(ctypes.c_long(number), *(ctypes.c_long(a) if isinstance(a, int) else a for a in args))
    if got < 0:
        raise OSError(ctypes.get_errno(), "the kernel refused the rule for setup")
    return got


def refusal(abi: int | None = None, machine: str | None = None) -> str | None:
    """Why no setup command can run on this computer, else None."""
    if sys.platform != "linux" or (machine or platform.machine()) != "x86_64":
        return "setup with internet needs Linux on an x86_64 processor"
    if abi is None:  # asked on Linux x86_64 only: the number means another call elsewhere
        abi = _libc.syscall(ctypes.c_long(CREATE_RULESET), None, ctypes.c_long(0), ctypes.c_long(1))
    if abi < 6:
        return ("setup with internet needs Linux kernel 6.12 or newer with Landlock on (Ubuntu 24.04: install "
                "linux-generic-hwe-24.04 and restart the computer)")
    return None


def _filter() -> bytes:
    """The seccomp program: it closes the ways to the network that the Landlock port rule does not see."""
    load, equal, at_least, has_bit, mask, ret = 0x20, 0x15, 0x35, 0x45, 0x54, 0x06
    allow, deny = (ret, 0, 0, 0x7FFF0000), (ret, 0, 0, 0x00050001)  # deny: EPERM

    def arg(n: int) -> tuple:
        return (load, 0, 0, 16 + 8 * n)  # the low half of argument n

    def only(*values: int) -> list:
        """Go on past the `deny` when the loaded value is one of `values`."""
        return [(equal, len(values) - i, 0, v) for i, v in enumerate(values)] + [deny]

    def when(value: int, body: list) -> list:
        return [(equal, 0, len(body), value), *body]

    inet = [arg(1), (mask, 0, 0, 0xF), *only(1, 2),  # stream or datagram
            arg(2), *only(0, 1, 6, 17, 58), allow]  # ICMP, TCP, UDP, ICMPv6
    sockets = [arg(0), *when(1, [allow]), *when(2, inet), *when(10, inet),  # unix, IPv4, IPv6
               arg(0), *only(16), arg(2), *only(0), allow]  # netlink: routes and addresses only
    program = [(load, 0, 0, 4), (equal, 1, 0, 0xC000003E), deny,  # no 32-bit calls
               (load, 0, 0, 0), (at_least, 0, 1, 0x40000000), deny,  # no x32 calls
               (equal, 0, 1, IO_URING_SETUP), deny]
    for number, flags in ((SENDTO, 3), (SENDMSG, 2), (SENDMMSG, 3)):
        program += when(number, [arg(flags), (has_bit, 0, 1, 0x20000000), deny, allow])  # MSG_FASTOPEN
    program += when(SOCKETPAIR, [arg(0), *only(1), allow])  # pairs: unix only
    program += when(SETSOCKOPT, [arg(1), (equal, 0, 3, 6), arg(2), (equal, 0, 1, 31), deny, allow])  # no TCP_ULP
    program += [*when(SOCKET, sockets), allow]
    return b"".join(struct.pack("HBBI", *line) for line in program)


def restrict(ports: list[int]) -> None:
    """Set the rule on this process, for good: its children have it too. Raises when any part cannot be set."""
    if why := refusal():
        raise OSError(why)
    if _libc.prctl(38, 1, 0, 0, 0):  # no new privileges: the kernel asks for it first
        raise OSError(ctypes.get_errno(), "no_new_privs")
    attr = struct.pack("QQQ", 0, 3, 1)  # no file rules; TCP bind (no port allowed) and connect; abstract sockets
    ruleset = _call(CREATE_RULESET, attr, len(attr), 0)
    for port in ports:
        _call(ADD_RULE, ruleset, 2, struct.pack("QQ", 2, port), 0)
    _call(RESTRICT_SELF, ruleset, 0)
    os.close(ruleset)
    code = _filter()
    lines = ctypes.create_string_buffer(code, len(code))
    program = struct.pack("HP", len(code) // 8, ctypes.addressof(lines))
    if _libc.prctl(22, 2, program, 0, 0):  # seccomp filter
        raise OSError(ctypes.get_errno(), "seccomp")


def main(argv: list[str]) -> None:
    ports, *command = argv
    restrict([int(p) for p in ports.split(",")])
    try:
        os.execvp(command[0], command)
    except OSError as e:
        print(f"{command[0]}: {e.strerror}", file=sys.stderr)
        sys.exit(127)


if __name__ == "__main__":
    main(sys.argv[1:])
