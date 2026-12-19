"""The exact time shown in the UI: "19 Dec 22:41" in the browser's local time, the year only when it is not the current one.

The formatter (ui/src/lib/time.js) is run in a real browser page with a fixed time zone and a fixed "now".
Skipped when playwright or a browser is missing."""

import shutil
from pathlib import Path

import pytest

SRC = (Path(__file__).resolve().parents[1] / "ui" / "src" / "lib" / "time.js").read_text(encoding="utf-8")
NOW = 1797681600000  # 2026-12-19T12:00:00Z


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception:
            chrome = shutil.which("google-chrome") or shutil.which("chromium")
            if not chrome:
                pytest.skip("no browser for playwright")
            try:
                b = p.chromium.launch(executable_path=chrome)
            except Exception as e:
                pytest.skip(f"cannot start a browser: {e}")
        yield b
        b.close()


def fmt(browser, tz, ts):
    ctx = browser.new_context(timezone_id=tz, locale="de-DE")  # a foreign locale must not change the text
    try:
        page = ctx.new_page()
        page.goto("about:blank")
        page.add_script_tag(type="module", content=SRC + "\nwindow.fmt = formatStamp")
        page.wait_for_function("typeof window.fmt === 'function'")
        return page.evaluate("([ts, now]) => window.fmt(ts, now)", [ts, NOW])
    finally:
        ctx.close()


@pytest.mark.parametrize("tz, ts, want", [
    ("Europe/Warsaw", "2026-12-19T21:41:00Z", "19 Dec 22:41"),            # the example
    ("America/Los_Angeles", "2026-12-19T21:41:00Z", "19 Dec 13:41"),      # local time, not UTC
    ("Europe/Warsaw", "2026-12-19T23:00:00Z", "20 Dec 00:00"),            # local midnight, 24-hour clock
    ("Europe/Warsaw", "2026-12-20T10:05:09Z", "20 Dec 11:05"),            # minutes padded, seconds dropped
    ("Europe/Warsaw", "2026-03-05T08:07:00Z", "5 Mar 09:07"),             # one-digit day without a zero
    ("Europe/Warsaw", "2025-12-19T21:41:00Z", "19 Dec 2025 22:41"),       # a past year follows the month
    ("Europe/Warsaw", "2026-12-31T23:30:00Z", "1 Jan 2027 00:30"),        # the local year decides, not the UTC year
    ("Europe/Warsaw", "not a date", "not a date"),                        # invalid input is shown as it came
    ("Europe/Warsaw", "", ""),
    ("Europe/Warsaw", None, ""),
], ids=["example", "local-zone", "midnight", "padding", "one-digit-day", "past-year", "local-year", "invalid", "empty", "none"])
def test_format_stamp(browser, tz, ts, want):
    assert fmt(browser, tz, ts) == want
