"""Serve an app on a local port for a test.

The port is bound once and the open socket goes to uvicorn, so no other process can take it in between.
"""

import asyncio
import contextlib
import logging
import os
import socket
import threading
import time
import warnings
from collections.abc import Iterator

import uvicorn

from tests.waiting import until


def bound_socket() -> socket.socket:
    """A socket that holds a free local port from now on."""
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
    except OSError:
        sock.close()
        raise
    return sock


class _Errors(logging.Handler):
    """The errors uvicorn logs: a failed app startup is only there, the exception it raises is a bare exit."""

    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class _Server(uvicorn.Server):
    """uvicorn tells its connections to close once, when the stop begins. One that the loop has accepted but not yet
    set up is not among them, and with no request on it, it has no time limit either: it keeps the server until the
    client leaves. A browser opens such spare connections when a page closes. So tell them again for as long as the
    stop takes: an idle one closes, a busy one finishes its answer first, as before."""

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        telling = asyncio.create_task(self._tell_again())
        try:
            await super().shutdown(sockets)
        finally:
            telling.cancel()

    async def _tell_again(self) -> None:
        while True:
            await asyncio.sleep(0.05)  # first: uvicorn has just told the ones it knows
            for connection in list(self.server_state.connections):
                connection.shutdown()


def _drop_connections(server: uvicorn.Server) -> None:
    """Close every connection of a running server, on the server's own loop."""

    def drop() -> None:
        for connection in list(server.server_state.connections):
            connection.transport.abort()

    with contextlib.suppress(RuntimeError):  # the loop closed in the meantime: nothing is left to drop
        for listener in getattr(server, "servers", []):
            listener.get_loop().call_soon_threadsafe(drop)


@contextlib.contextmanager
def serve(app, *, join_timeout: float = 5, sock: socket.socket | None = None,
          more: tuple[socket.socket, ...] = ()) -> Iterator[str]:
    """Run `app` in a thread and give its base URL; on exit stop it. `sock` is a socket from `bound_socket`,
    `more` are bound sockets it also listens on.

    A server that a connection keeps from stopping is forced to end and fails whoever owns it: a test, or the fixture
    that keeps it for a module. So does one that the forced stop does not end. A server that is only slow is a warning."""
    sock = sock or bound_socket()
    base = f"http://127.0.0.1:{sock.getsockname()[1]}"
    server = _Server(uvicorn.Config(app, log_level="warning"))
    errors, raised = _Errors(), []
    log = logging.getLogger("uvicorn.error")
    log.addHandler(errors)  # after Config, which sets up logging anew

    def run() -> None:
        try:
            server.run(sockets=[sock, *more])
        except BaseException as e:  # uvicorn ends a failed startup with SystemExit
            raised.append(e)

    thread = threading.Thread(target=run, daemon=True)
    try:
        try:
            thread.start()
            until(lambda: server.started or not thread.is_alive(), "the test server started",
                  observe=lambda: f"started={server.started}")
        finally:
            log.removeHandler(errors)
        if not server.started:
            reason = "\n".join(errors.messages) or repr(raised[0] if raised else None)
            raise AssertionError(f"the test server did not start: {reason}") from (raised[0] if raised else None)
        yield base
    finally:
        server.should_exit = True
        asked = time.monotonic()  # noqa: TID251  only said in the failure text, nothing is decided or asserted by it
        thread.join(join_timeout)
        left = thread.is_alive()
        if left:  # something keeps it serving: end it here, or a later test meets it
            open_connections = len(server.server_state.connections)
            server.force_exit = True
            _drop_connections(server)  # force_exit alone leaves the server waiting for its clients to leave
            thread.join(join_timeout)
        if not thread.is_alive():
            for each in (sock, *more):
                each.close()
        if left:
            stuck = thread.is_alive()
            end = "and did not stop when forced either" if stuck else "and was then forced to"
            hint = (" Close the pages and streams that use a server before it stops." if open_connections else "")
            said = (
                f"the test server did not stop within {join_timeout} s {end}: {time.monotonic() - asked:.1f} s in all, "  # noqa: TID251  as above
                f"{open_connections} connections were open, in {os.environ.get('PYTEST_CURRENT_TEST', 'no test')}.{hint}")
            if open_connections or stuck:
                raise AssertionError(said)
            warnings.warn(said, stacklevel=3)  # only slow, and it has ended: a loaded machine can need longer
    if raised:
        raise AssertionError(f"the test server failed: {raised[0]!r}") from raised[0]
