"""Helpers for a page a UI test routes: closing one whose handlers may still be in flight, and pumping the
browser from a wait."""


def close_page(page) -> None:
    """Drop the page's routes, then close it. A handler can still be waiting on `route.fetch` when the test ends
    (the page reloads its data on a live event); closing first makes that fetch fail, and playwright raises the
    error in the next browser call, often in the next test. `ignoreErrors` drops errors from handlers in flight."""
    page.unroute_all(behavior="ignoreErrors")
    page.close()


def pump(page, ms: int = 1):
    """A `pump` for tests/waiting.py `until`, for a condition that only becomes true when the browser runs.

    With the sync API the event loop runs only inside a sync call, so a route handler or a page event waits for
    one. `until` sleeps between its polls: without a pump, a request the page sends during that sleep is never
    seen and the wait times out on something the page did send. One call per poll keeps the loop going."""
    return lambda: page.wait_for_timeout(ms)
