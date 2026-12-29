"""The helper that serves an app for the UI tests (tests/ui_server.py)."""

import asyncio
import contextlib
import socket
import threading
import urllib.request

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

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


def test_a_server_kept_busy_by_a_connection_fails_its_owner_and_is_stopped():
    async def forever():
        while True:
            yield "x\n"
            await asyncio.sleep(0.1)

    async def seven():
        return 7

    said = r"did not stop within 1 s and was then forced to: .* 1 connections were open, in .*kept_busy"
    app = FastAPI()
    app.get("/stream")(lambda: StreamingResponse(forever()))
    with socket.socket() as reader:  # stays open to the end: the server has to end without its help
        with pytest.raises(AssertionError, match=said), serve(app, join_timeout=1) as base:
            reader.settimeout(10)
            reader.connect(("127.0.0.1", int(base.rsplit(":", 1)[1])))
            reader.sendall(b"GET /stream HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            assert reader.recv(10)
        assert asyncio.run(seven()) == 7  # no server is left for the check in conftest to find


def test_a_server_that_is_only_slow_to_stop_is_a_warning(monkeypatch):
    real = uvicorn.Server.shutdown

    async def slow(self, sockets=None):  # ends only once it is forced, with no connection open
        while not self.force_exit:
            await asyncio.sleep(0.01)
        await real(self, sockets)

    monkeypatch.setattr(uvicorn.Server, "shutdown", slow)
    said = r"did not stop within 1 s and was then forced to: .* 0 connections were open, in .*only_slow"
    with pytest.warns(UserWarning, match=said), serve(FastAPI(), join_timeout=1):
        pass


def test_a_connection_accepted_as_the_stop_began_does_not_keep_the_server(monkeypatch):
    """A browser opens spare connections that carry no request. uvicorn tells the connections it has to close when the
    stop begins, and one that the loop has accepted but not yet set up is not among them."""
    real = uvicorn.Server.shutdown
    with socket.socket() as spare:  # stays open to the end: the server has to end without its help

        async def accept_one_first(self, sockets=None):
            spare.settimeout(10)
            spare.connect(sockets[0].getsockname())
            for _ in range(3):  # the loop: sees it waiting, accepts it, makes its transport; not yet the protocol
                await asyncio.sleep(0)
            assert not self.server_state.connections
            await real(self, sockets)

        monkeypatch.setattr(uvicorn.Server, "shutdown", accept_one_first)
        with serve(FastAPI(), join_timeout=1):
            pass
        assert spare.recv(10) == b""  # the server closed it
