"""Helpers for a page a UI test drives: closing one whose route handlers may still be in flight, pumping the
browser from a wait, and waiting for the frame around a project screen."""


def close_page(page) -> None:
    """Mute the page's route handlers, then close it. A handler can still be waiting on `route.fetch` when the test
    ends (the page reloads its data on a live event); the close makes that fetch fail, and playwright raises the
    error in the next browser call, often in the next test. A muted handler's errors are dropped.

    Not `page.unroute_all`: it mutes the same way, but then asks the page's renderer to stop interception and waits
    for the answer with no time limit. A renderer that does not answer hangs the test there. Closing the page needs
    no answer. Playwright has no public call that only mutes, hence `_impl_obj`."""
    for route_handler in page._impl_obj._routes:
        route_handler.stop("ignoreErrors")  # only sets a flag: nothing is sent to the browser
    # An error stored by a callback is raised by the next call, and close() drops a "target closed" one: take it first.
    connection = page._impl_obj._connection
    error, connection._error = connection._error, None
    page.close()
    assert page.is_closed()
    if error:
        raise error


def pump(page):
    """A `pump` for tests/waiting.py `until`, for a condition that only becomes true when the browser runs.

    With the sync API the event loop runs only inside a sync call, so a route handler or a page event waits for
    one. `until` sleeps between its polls: without a pump, a request the page sends during that sleep is never
    seen and the wait times out on something the page did send. One call per poll keeps the loop going."""
    return lambda: page.wait_for_timeout(1)


class Held(list):
    """The requests to `url` that the test keeps unanswered, until `release()`.

    A screen may ask again at any time (250 ms after it mounts, and on a live event), and it then drops the answer
    to the older ask. A test that answers only what it holds at one moment leaves a later ask open for ever, and the
    screen waits for it. So `release()` answers what is held and lets every later ask pass."""

    def __init__(self, page, url):
        super().__init__()
        self._free = False
        page.route(url, lambda route: route.continue_() if self._free else self.append(route))

    def release(self) -> None:
        self._free = True  # first: a handler can run during the `continue_` calls below
        while self:
            self.pop(0).continue_()


def wait_for_frame(page) -> None:
    """Wait until the frame around a project screen is filled in. The project and the overview can land after the
    screen's own data: they grow the header, and on a phone that pushes the screen down under a position a test has
    already read."""
    page.locator("header.top .mode-chip, .strip-words span").wait_for()  # on a phone the mode is in the strip
    page.locator(".side .ver").wait_for(state="attached")  # on a phone the sidebar is a closed drawer
