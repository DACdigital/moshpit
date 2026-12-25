"""The helper that serves an app for the UI tests (tests/ui_server.py)."""

import contextlib
import socket
import urllib.request

import pytest
from fastapi import FastAPI

from tests.ui_server import bound_socket, serve


def test_no_one_can_take_the_port_before_the_server_starts():
    app = FastAPI()
    app.get("/")(lambda: "ours")
    sock = bound_socket()
    with socket.socket() as other:
        other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as a server does
        with pytest.raises(OSError, match="Address already in use"):
            other.bind(("127.0.0.1", sock.getsockname()[1]))
        with serve(app, sock=sock) as base, urllib.request.urlopen(base, timeout=10) as answer:
            assert answer.read() == b'"ours"'


def test_a_server_that_does_not_start_says_why():
    @contextlib.asynccontextmanager
    async def broken(app):
        raise RuntimeError("no database here")
        yield

    with pytest.raises(AssertionError, match="did not start: (.|\n)*no database here"), serve(FastAPI(lifespan=broken)):
        pass
