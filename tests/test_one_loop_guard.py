"""The check in conftest: no second event loop while a TestClient is open or a server serves in a thread."""

import asyncio
import threading

import anyio
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.waiting import until

SAYS = r"test_one_loop_guard\.py:\d+ runs a second event loop .* client\.portal\.call"


async def seven():
    return 7


def through_new_loop():
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(seven())
    finally:
        loop.close()


def through_from_import():
    from asyncio import run
    return run(seven())


def through_anyio():
    return anyio.run(seven)


@pytest.mark.parametrize("call", [lambda: asyncio.run(seven()), through_from_import, through_new_loop, through_anyio],
                         ids=["asyncio-run", "imported-run", "new-loop", "anyio-run"])
def test_a_second_loop_is_refused_only_while_a_client_is_open(call):
    assert call() == 7
    with TestClient(FastAPI()) as client:
        with pytest.raises(AssertionError, match=SAYS):
            call()
        assert client.portal.call(seven) == 7
    assert call() == 7


def test_a_second_loop_is_refused_while_a_server_serves_in_a_thread():
    server = uvicorn.Server(uvicorn.Config(FastAPI(), port=0, log_level="warning"))
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        until(lambda: server.started, "the test server started")
        with pytest.raises(AssertionError, match=SAYS):
            asyncio.run(seven())
    finally:
        server.should_exit = True
        thread.join()
    assert asyncio.run(seven()) == 7
