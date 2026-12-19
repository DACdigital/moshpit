"""The column order of the roadmap draft graph: by dependency depth, then by id, whatever order the agent wrote.

The helper (ui/src/lib/draftLayout.js) is run in a real browser page. Skipped when playwright or a browser is missing."""

from pathlib import Path

import pytest

from tests.test_ui_time import browser  # noqa: F401  (the browser fixture)

SRC = (Path(__file__).resolve().parents[1] / "ui" / "src" / "lib" / "draftLayout.js").read_text(encoding="utf-8")


def run(browser, call, arg):  # noqa: F811
    page = browser.new_page()
    try:
        page.goto("about:blank")
        page.add_script_tag(type="module", content=SRC + "\nwindow.fns = { orderItems, sameColumnLanes }")
        page.wait_for_function("typeof window.fns === 'object'")
        return page.evaluate(f"(arg) => window.fns.{call}(arg)", arg)
    finally:
        page.close()


def it(i, *after):
    return {"id": i, "after": list(after)}


PHASES = [
    {"items": [it("z"), it("a"), it("m", "a")]},
    {"items": [it("y", "m"), it("b", "z"), it("c", "m", "b")]},
]


def test_columns_are_ordered_by_depth_then_id(browser):  # noqa: F811
    # phase 1: a and z wait for nothing (depth 0), m waits for a (1). Phase 2: b waits for z (1), y waits for m (2),
    # c waits for m and b (2): so b, then c before y by id.
    assert run(browser, "orderItems", PHASES) == [["a", "z", "m"], ["b", "c", "y"]]


def test_the_order_does_not_depend_on_the_order_written(browser):  # noqa: F811
    flipped = [{"items": list(reversed(p["items"]))} for p in PHASES]
    assert run(browser, "orderItems", flipped) == run(browser, "orderItems", PHASES)


def test_ids_that_tie_sort_by_text_and_unknown_ids_are_ignored(browser):  # noqa: F811
    phases = [{"items": [it("I10"), it("I2", "gone"), it("I1")]}]
    assert run(browser, "orderItems", phases) == [["I1", "I10", "I2"]]


def test_same_column_arrows_get_lanes_per_column_in_the_order_given(browser):  # noqa: F811
    edges = [{"from": "a", "to": "b", "col": 0}, {"from": "a", "to": "c", "col": 0}, {"from": "d", "to": "e", "col": 1},
             {"from": "b", "to": "c", "col": 0}]
    assert run(browser, "sameColumnLanes", edges) == [0, 1, 0, 2]
