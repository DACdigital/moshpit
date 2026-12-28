"""An app on two loopback addresses: 127.0.0.1 is the computer, 127.0.0.2 stands for its address on the network. No
test listens on a real network, and the server itself has no setting that makes a loopback address the phones' side."""

import socket
from typing import Any

PHONE_SIDE = "127.0.0.2"


class TwoSided:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        server = scope.get("server")
        if server and server[0] == PHONE_SIDE:
            scope["server"] = ("192.168.1.20", server[1])
        await self.app(scope, receive, send)


def phone_socket(port: int) -> socket.socket:
    """A socket on the same port as the computer's side."""
    sock = socket.socket()
    try:
        sock.bind((PHONE_SIDE, port))
    except OSError:
        sock.close()
        raise
    return sock
