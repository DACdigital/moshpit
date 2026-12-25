"""The helper that serves an app for the UI tests (tests/ui_server.py)."""

import asyncio
import contextlib
import socket
import threading
import urllib.request

import pytest
from fastapi import FastAPI

from tests.ui_server import bound_socket, serve
from tests.waiting import until


def test_the_port_stays_taken_until_the_server_stops():
    sock = bound_socket()
    port = sock.getsockname()[1]
    refused = []

    @contextlib.asynccontextmanager
    async def another_takes_the_port(app):  # the app starts after the port is chosen and before the server listens
        with socket.socket() as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as a server does
            try:
                other.bind(("127.0.0.1", port))
            except OSError as e:
                refused.append(e.strerror)
        yield

    app = FastAPI(lifespan=another_takes_the_port)
    app.get("/")(lambda: "ours")
    with serve(app, sock=sock) as base, urllib.request.urlopen(base, timeout=10) as answer:
        assert answer.read() == b'"ours"'
    assert refused == ["Address already in use"]
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=5)


def test_a_server_that_does_not_start_says_why():
    @contextlib.asynccontextmanager
    async def broken(app):
        raise RuntimeError("no database here")
        yield

    with pytest.raises(AssertionError, match="did not start: (.|\n)*no database here"), serve(FastAPI(lifespan=broken)):
        pass


def test_a_server_that_fails_after_the_start_fails_the_test():
    loops, failed = [], threading.Event()

    @contextlib.asynccontextmanager
    async def keep_the_loop(app):
        loops.append(asyncio.get_running_loop())
        yield

    def fail():
        failed.set()
        raise SystemExit("the loop broke")  # an exit leaves the event loop, and so server.run

    with pytest.raises(AssertionError, match="server failed: .*the loop broke"), serve(FastAPI(lifespan=keep_the_loop)):
        loops[0].call_soon_threadsafe(fail)
        until(failed.is_set, "the server failed")
