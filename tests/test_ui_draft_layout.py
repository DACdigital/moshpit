"""The column order of the roadmap draft graph: by dependency depth, then by id, whatever order the agent wrote.

The helper (ui/src/lib/draftLayout.js) is run in a real browser page. Skipped when playwright or a browser is missing."""

from pathlib import Path

from tests.test_ui_time import browser  # noqa: F401  (the browser fixture)

SRC = (Path(__file__).resolve().parents[1] / "ui" / "src" / "lib" / "draftLayout.js").read_text(encoding="utf-8")


def run(browser, call, arg):  # noqa: F811
    page = browser.new_page()
    try:
        page.goto("about:blank")
        page.add_script_tag(type="module", content=SRC + "\nwindow.fns = { orderItems, routeEdges, dedupeEdges }")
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


def e(frm, to, fc, tc, kind="item"):
    return {"kind": kind, "from": frm, "to": to, "fromCol": fc, "toCol": tc}


def test_routes_same_next_and_skip_arrows_get_lanes_in_the_order_given(browser):  # noqa: F811
    edges = [e("a", "b", 0, 0), e("a", "c", 0, 0), e("d", "x", 1, 1), e("b", "c", 0, 0),
             e("a", "m", 0, 1), e("a", "z", 0, 2), e("b", "z", 0, 2), e("m", "y", 1, 3), e("P1", "P3", 0, 2, "phase")]
    got = run(browser, "routeEdges", edges)
    assert [r["route"] for r in got] == ["same", "same", "same", "same", "next", "skip", "skip", "skip", "skip"]
    assert [r["lane"] for r in got[:4]] == [0, 1, 0, 2]  # per column, in the order given
    # skip arrows leave on lanes after the same-column ones of their column (3 in column 0), and each gets a corridor
    assert [r["outLane"] for r in got[5:]] == [3, 4, 0 + 1, 5]
    assert [r["inLane"] for r in got[5:]] == [0, 1, 0, 2]
    assert [r["corridor"] for r in got[5:]] == [0, 1, 2, 3]


def test_repeated_edges_are_dropped_keeping_the_first(browser):  # noqa: F811
    edges = [e("a", "b", 0, 0), e("a", "c", 0, 1), e("a", "b", 0, 0), e("a", "b", 0, 0, "phase"), e("a", "c", 0, 1)]
    assert run(browser, "dedupeEdges", edges) == [edges[0], edges[1], edges[3]]
