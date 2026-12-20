"""Closing a browser page that has route handlers."""


def close_page(page) -> None:
    """Drop the page's routes, then close it. A handler can still be waiting on `route.fetch` when the test ends
    (the page reloads its data on a live event); closing first makes that fetch fail, and playwright raises the
    error in the next browser call, often in the next test. `ignoreErrors` drops errors from handlers in flight."""
    page.unroute_all(behavior="ignoreErrors")
    page.close()
