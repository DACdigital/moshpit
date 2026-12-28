"""A page closed while one of its route handlers still waits on `route.fetch` must not fail the next browser call.

Playwright hands an error raised in a route handler to the next call on the same playwright connection, so the
failure showed up in the next test's `browser.new_page`. Skipped when playwright or a browser is missing."""

import ast
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.test_ui_mobile import browser  # noqa: F401  (the browser fixture)
from tests.ui_routes import close_page
from tests.waiting import WAIT_S, until

TESTS = Path(__file__).resolve().parent


@pytest.fixture
def held_server():
    """A server whose /slow answer waits until the test releases it."""
    arrived, release = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802  (the stdlib name)
            if self.path == "/slow":
                arrived.set()
                release.wait(WAIT_S)
                body, kind = b"{}", "application/json"
            else:
                body, kind = b"<!doctype html><title>t</title>", "text/html"
            try:
                self.send_response(200)
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass  # the browser side is gone

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", arrived, release
    release.set()
    server.shutdown()
    server.server_close()
    t.join(timeout=5)


def test_a_route_fetch_in_flight_when_the_page_closes_does_not_fail_the_next_call(browser, held_server):  # noqa: F811
    base, arrived, release = held_server

    def handler(route):
        route.fulfill(response=route.fetch())

    page = browser.new_page()
    page.goto(base + "/")
    page.route("**/slow", handler)
    page.evaluate("() => { fetch('/slow') }")
    # each playwright call lets the handler run; wait until its fetch is held at the server
    until(lambda: page.evaluate("1") == 1 and arrived.is_set(), "the routed fetch reached the server")
    close_page(page)
    release.set()
    other = browser.new_page()  # the call that got the handler's error before
    other.goto(base + "/")
    other.close()


def test_close_page_returns_when_the_page_does_not_answer(browser):  # noqa: F811
    """Dropping the routes waits, with no time limit, for the page's renderer to answer. A renderer that does not
    answer (here: a script that never yields) must not hang the close."""
    page = browser.new_page()
    page.route("**/never", lambda route: route.abort())
    with page.expect_console_message():  # the script is inside its loop once this arrives
        page.evaluate("() => { setTimeout(() => { console.log('busy'); for (;;) {} }) }")
    close_page(page)
    assert page.is_closed()


@pytest.mark.parametrize("own_context", [True, False], ids=["browser.new_page", "context.new_page"])
def test_close_page_raises_a_stored_target_closed_error_and_closes_the_page(browser, own_context):  # noqa: F811
    """Playwright raises an error stored by a callback from the next call, and `page.close()` reads a target-closed
    one as "already closed": it is dropped, and a page of a context made by the test even stays open."""
    from playwright._impl._errors import TargetClosedError

    context = None if own_context else browser.new_context()
    page = (context or browser).new_page()
    try:
        page._impl_obj._connection._error = TargetClosedError()  # what a failed callback leaves behind
        with pytest.raises(TargetClosedError):
            close_page(page)
        assert page.is_closed()
    finally:
        (context or page).close()


def test_close_page_fails_when_the_page_stays_open(browser, monkeypatch):  # noqa: F811
    page = browser.new_page()
    with monkeypatch.context() as patch:
        patch.setattr(page, "close", lambda: None)
        with pytest.raises(AssertionError):
            close_page(page)
    page.close()


def routing_functions(tree: ast.Module) -> set[str]:
    """Names of the module's functions that add a route, directly or through another of its functions or a
    module-level table of them (a parametrize list counts: the decorator is part of the test)."""
    funcs: dict[str, ast.AST] = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    for n in tree.body:
        if isinstance(n, ast.Assign):
            for target in n.targets:
                if isinstance(target, ast.Name):
                    funcs[target.id] = n.value

    def calls_route(fn):
        return any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "route"
                   for c in ast.walk(fn))

    found = {name for name, fn in funcs.items() if calls_route(fn)}
    while True:
        more = {name for name, fn in funcs.items() if name not in found
                and any(isinstance(x, ast.Name) and x.id in found for x in ast.walk(fn))}
        if not more:
            return found
        found |= more


CONTEXT_NAMES = {"ctx", "context"}


def _handler_nodes(handler: ast.expr, defs: dict[str, list[ast.AST]]) -> list[ast.AST]:
    """A handler argument as the node or nodes to look into: itself, or every definition of its name."""
    return defs.get(handler.id, [handler]) if isinstance(handler, ast.Name) else [handler]


def _reads_a_response(node: ast.AST) -> bool:
    """True when the subtree holds a `.fetch()` call — a route handler reading its response."""
    return any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "fetch"
               for c in ast.walk(node))


def _registers_a_fetching_route(node: ast.AST, defs: dict[str, list[ast.AST]]) -> bool:
    """True when node registers a route whose handler reads a fetched response."""
    return any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "route"
               and len(c.args) >= 2 and any(_reads_a_response(h) for h in _handler_nodes(c.args[1], defs))
               for c in ast.walk(node))


def _is_a_fixture(fn: ast.FunctionDef) -> bool:
    """True for a function decorated as a pytest fixture: `@pytest.fixture` and `@pytest.fixture(...)` alike."""
    for d in fn.decorator_list:
        target = d.func if isinstance(d, ast.Call) else d
        if (isinstance(target, ast.Attribute) and target.attr == "fixture") \
                or (isinstance(target, ast.Name) and target.id == "fixture"):
            return True
    return False


def _pages_a_fixture_binds(fn: ast.FunctionDef) -> set[str]:
    """Names a fixture binds a page to: the target of an assignment from a `.new_page()` call."""
    pages: set[str] = set()
    for a in ast.walk(fn):
        if isinstance(a, ast.Assign):
            for t in a.targets:
                if isinstance(t, ast.Name) and any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                                                    and c.func.attr == "new_page" for c in ast.walk(a.value)):
                    pages.add(t.id)
    return pages


def bare_closes(source: str) -> list[str]:
    """Functions that add a route (or use one that does) and close bare: `page.close()` without `close_page`, or a
    context closed while one of their handlers still reads its response with `.fetch()` and nothing mutes the
    handlers first (`close_page`, `unroute` or `unroute_all`).

    A pytest fixture in a file that registers routes too: it closes bare a page it made itself (an assignment from a
    `.new_page()` call), whatever the page's name — the tests using the fixture may register routes on that page."""
    tree = ast.parse(source)
    routing = routing_functions(tree)
    defs: dict[str, list[ast.AST]] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef):
            defs.setdefault(n.name, []).append(n)
        elif isinstance(n, ast.Assign):
            for target in n.targets:
                if isinstance(target, ast.Name):
                    defs.setdefault(target.id, []).append(n.value)
    bad = []
    for fn in ast.walk(tree):
        if not (isinstance(fn, ast.FunctionDef) and fn.name in routing):
            continue
        muted = any(isinstance(c, ast.Call) and ((isinstance(c.func, ast.Name) and c.func.id == "close_page")
                   or (isinstance(c.func, ast.Attribute) and c.func.attr in ("unroute", "unroute_all")))
                   for c in ast.walk(fn))
        fetches, seen, stack = False, set(), [fn]
        while stack and not fetches:
            node = stack.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            fetches = _registers_a_fetching_route(node, defs)
            stack.extend(defn for x in ast.walk(node) if isinstance(x, ast.Name) for defn in defs.get(x.id, ()))
        for c in ast.walk(fn):
            if (isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "close"
                    and isinstance(c.func.value, ast.Name)):
                if c.func.value.id == "page":
                    bad.append(f"{fn.name}:{c.lineno}")
                elif c.func.value.id in CONTEXT_NAMES and fetches and not muted:
                    bad.append(f"{fn.name}:{c.lineno}")
    if any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "route"
           for c in ast.walk(tree)):
        for fn in ast.walk(tree):
            if isinstance(fn, ast.FunctionDef) and _is_a_fixture(fn):
                pages = _pages_a_fixture_binds(fn)
                for c in ast.walk(fn):
                    if (isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "close"
                            and isinstance(c.func.value, ast.Name) and c.func.value.id in pages):
                        bad.append(f"{fn.name}:{c.lineno}")
    return list(dict.fromkeys(bad))  # a fixture that routes itself is checked by both rules: one entry per close


@pytest.mark.parametrize("source,flagged", [
    ("def t(page):\n    page.route('x', h)\n    page.close()\n", True),
    ("def s(page):\n    page.route('x', h)\n\ndef t(page):\n    s(page)\n    page.close()\n", True),
    ("def s(page):\n    page.route('x', h)\nRUN = [('a', s)]\n@p(RUN)\ndef t(page, run):\n    run(page)\n"
     "    page.close()\n", True),
    ("def s(page):\n    page.route('x', h)\nRUN = [('a', s)]\n@p([r[1:] for r in RUN])\ndef t(page, run):\n"
     "    run(page)\n    page.close()\n", True),
    ("def t(page):\n    page.route('x', h)\n    close_page(page)\n", False),
    ("def t(page):\n    page.goto('x')\n    page.close()\n", False),
    ("def t(page, ctx):\n    def h(route):\n        route.fetch()\n    page.route('x', h)\n    ctx.close()\n", True),
    ("def h(route):\n    route.fetch()\n\ndef t(page, ctx):\n    page.route('x', h)\n    ctx.close()\n", True),
    ("def s(page, ctx):\n    page.route('x', lambda r: r.fetch())\n\ndef t(page, ctx):\n    s(page, ctx)\n"
     "    ctx.close()\n", True),
    ("def t(page, ctx):\n    page.route('x', lambda r: r.fetch())\n    page.unroute('x')\n    ctx.close()\n", False),
    ("def t(page, ctx):\n    def h(route):\n        route.fetch()\n    page.route('x', h)\n    close_page(page)\n"
     "    ctx.close()\n", False),
    ("def t(page, ctx):\n    page.route('x', lambda r: r.fulfill())\n    ctx.close()\n", False),
    ("@pytest.fixture\ndef page(browser):\n    p = browser.new_page()\n    yield p\n    p.close()\n"
     "def t(page):\n    page.route('x', h)\n", True),
    ("@pytest.fixture(params=[1])\ndef page(browser, request):\n    page = browser.new_page()\n    yield page\n"
     "    page.close()\ndef t(page):\n    page.route('x', h)\n", True),
    ("@pytest.fixture\ndef page(browser):\n    p = browser.new_page()\n    p.route('x', h)\n    yield p\n"
     "    p.close()\n", True),
    ("@fixture\ndef page(browser):\n    p = browser.new_page()\n    yield p\n    p.close()\n"
     "def t(page):\n    page.route('x', h)\n", True),
    ("@pytest.fixture\ndef page(browser):\n    p = browser.new_page()\n    yield p\n    p.close()\n", False),
    ("@pytest.fixture\ndef browser():\n    b = launch()\n    yield b\n    b.close()\n"
     "def t(page):\n    page.route('x', h)\n", False),
    ("@pytest.fixture\ndef page(browser):\n    p = browser.new_page()\n    yield p\n    close_page(p)\n"
     "def t(page):\n    page.route('x', h)\n", False),
], ids=["direct", "through a helper", "through a parametrize table", "through a derived table", "close_page",
     "no route", "fetch and context close", "module-level fetching handler", "fetch through a helper",
     "unroute mutes", "close_page mutes the context close", "no fetch", "fixture page, another name",
     "fixture page named page", "fixture that routes itself", "bare @fixture decorator",
     "fixture close, no route in the file", "fixture closes a browser", "fixture closed with close_page"])
def test_the_guard_flags(source, flagged):
    assert bool(bare_closes(source)) is flagged


def test_every_page_with_a_route_is_closed_through_close_page():
    """A routed page closed with `page.close()`, a context closed while a handler's fetch is in flight, or a fixture's
    page closed bare in a file that registers routes, can fail the next browser call; `close_page` mutes the handlers
    first."""
    bad = {}
    for f in sorted(TESTS.glob("test_*.py")):
        if f.name == Path(__file__).name:
            continue
        found = bare_closes(f.read_text())
        if found:
            bad[f.name] = found
    assert bad == {}
