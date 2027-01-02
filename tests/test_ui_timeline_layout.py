"""Where the Tasks level of the roadmap timeline puts each task, and what each box says.

The helper (ui/src/lib/tasksLayout.js) is run in a real browser page. Skipped when playwright or a browser is missing."""

from pathlib import Path

from tests.test_ui_time import browser  # noqa: F401  (the browser fixture)

SRC = Path(__file__).resolve().parents[1] / "ui" / "src" / "lib" / "tasksLayout.js"


def run(browser, call, *args):  # noqa: F811
    page = browser.new_page()
    try:
        page.goto("about:blank")
        page.add_script_tag(type="module", content=SRC.read_text() + "\nwindow.fns = { layout, arrows }")
        page.wait_for_function("typeof window.fns === 'object'")
        return page.evaluate(f"(args) => window.fns.{call}(...args)", list(args))
    finally:
        page.close()


def task(i, status="ready", covers=(1,), waits=(), start=None, end=None):
    return {"id": i, "title": i, "status": status, "covers": list(covers), "waits_for": list(waits),
            "started_at": start, "ended_at": end}


def criterion(n, passed=0, failed=0, not_run=0):
    return {"n": n, "name": f"step {n}", "text": "t", "scenarios": {"pass": passed, "fail": failed, "not_run": not_run}}


def item(i, *tasks, after=(), criteria=(), in_loop=False, status="building", blocked=()):
    return {"id": i, "title": i, "after": list(after), "criteria": list(criteria) or [criterion(1), criterion(2)],
            "tasks": list(tasks), "in_loop": in_loop, "status": status, "blocked_by": list(blocked)}


def view(*phases, on=True):
    return {"acceptance_on": on, "phases": [{"id": f"M{n}", "name": f"Phase {n}", "lane": "now", "after": [],
                                             "items": list(items)} for n, items in enumerate(phases)]}


def boxes(out):
    return {b["id"]: b for r in out["rows"] for b in r["boxes"]}


def cols(out):
    return {i: b["col"] for i, b in boxes(out).items()}


def test_done_work_stands_in_the_order_it_was_built_and_overlaps_stand_together(browser):  # noqa: F811
    out = run(browser, "layout", view([
        item("A", task("a", "done", start="1", end="3"), task("b", "done", start="4", end="6")),
        item("B", task("c", "done", start="2", end="5")),
        item("C", task("d", "done", start="7", end="8"))]))
    assert cols(out) == {"a": 0, "c": 0, "b": 1, "d": 2}


def test_running_work_is_at_now_and_coming_work_after_it_and_after_what_it_waits_for(browser):  # noqa: F811
    out = run(browser, "layout", view([
        item("A", task("a", "done", start="1", end="2"), task("b", "building", waits=["a"], start="3")),
        item("B", task("c", "review", start="3")),
        item("C", task("d"), task("e", waits=["d"])),
        item("D", task("f"), after=["C"])]))
    assert out["now"] == 1
    assert cols(out) == {"a": 0, "b": 1, "c": 1, "d": 2, "e": 3, "f": 4}
    assert [b["lane"] for b in out["rows"][0]["boxes"]] == [0, 0]


def test_pieces_of_one_row_in_one_column_lie_above_each_other(browser):  # noqa: F811
    out = run(browser, "layout", view([item("A", task("a", "building"), task("b", "building"))]))
    assert [(b["col"], b["lane"]) for b in out["rows"][0]["boxes"]] == [(0, 0), (0, 1)]
    assert out["rows"][0]["lanes"] == 2


def test_a_done_task_without_times_is_placed_by_its_waits(browser):  # noqa: F811
    out = run(browser, "layout", view([item("A", task("a", "done"), task("b", "done", waits=["a"]))]))
    assert cols(out) == {"a": 0, "b": 1}


def test_items_that_wait_for_each_other_are_still_placed_and_say_blocked(browser):  # noqa: F811
    out = run(browser, "layout", view([item("A", task("a"), after=["B"], in_loop=True),
                                       item("B", task("b"), after=["A"], in_loop=True)]))
    assert cols(out) == {"a": 0, "b": 0}
    assert [b["state"] for b in boxes(out).values()] == ["blocked", "blocked"]


def test_each_box_says_its_state(browser):  # noqa: F811
    ok, bad = criterion(1, passed=1), criterion(2, passed=1, not_run=1)
    out = run(browser, "layout", view([item(
        "A", task("works", "done", [1]), task("unchecked", "done", [2]), task("nocovers", "done", []),
        task("built", "building"), task("reviewed", "review"), task("new", "backlog"), task("stuck", "stuck"),
        task("asked", "building"), criteria=[ok, bad],
        blocked=[{"kind": "question", "task": "asked", "text": "a blocking question is open"}])]))
    assert {i: b["state"] for i, b in boxes(out).items()} == {
        "works": "works now", "unchecked": "built, not checked", "nocovers": "built, not checked",
        "built": "being built", "reviewed": "being built", "new": "waiting", "stuck": "blocked", "asked": "blocked"}


def test_a_done_box_is_not_checked_without_acceptance_and_waits_for_a_person_mark(browser):  # noqa: F811
    done = item("A", task("a", "done"), criteria=[criterion(1, passed=1)])
    assert boxes(run(browser, "layout", view([done], on=False)))["a"]["state"] == "built, not checked"
    marked = item("A", task("a", "done"), criteria=[criterion(1, passed=1)], status="waits_for_human")
    assert boxes(run(browser, "layout", view([marked])))["a"]["state"] == "waiting"


def test_a_box_names_its_step_and_a_task_without_one_takes_the_one_before(browser):  # noqa: F811
    out = run(browser, "layout", view([item("A", task("first", covers=[]), task("two", covers=[2]),
                                            task("after", covers=[]), task("both", covers=[1, 2]))]))
    assert {i: b["step"] for i, b in boxes(out).items()} == {
        "first": "step 2", "two": "step 2", "after": "step 2", "both": ""}
    assert [[t["id"] for t in s["tasks"]] for s in out["rows"][0]["steps"]] == [["both"], ["first", "two", "after"]]


def test_a_step_label_gives_ranges_and_says_nothing_when_the_task_covers_every_step(browser):  # noqa: F811
    three = [criterion(1), criterion(2), criterion(3)]
    out = run(browser, "layout", view([item("A", task("all", covers=[1, 2, 3]), task("run", covers=[1, 2]),
                                            task("gap", covers=[1, 3]), task("one", covers=[2]),
                                            task("messy", covers=[3, 1]), criteria=three)]))
    assert {i: b["step"] for i, b in boxes(out).items()} == {
        "all": "", "run": "steps 1-2", "gap": "steps 1, 3", "one": "step 2", "messy": "steps 1, 3"}
    # The list view shows the box of a task covering every step under the first step alone, so it keeps the full note.
    assert {i: b["stepFull"] for i, b in boxes(out).items()} == {
        "all": "steps 1-3", "run": "steps 1-2", "gap": "steps 1, 3", "one": "step 2", "messy": "steps 1, 3"}


def test_a_row_where_no_task_covers_anything_says_no_step_label(browser):  # noqa: F811
    out = run(browser, "layout", view([item("A", task("a", covers=[]), task("b", covers=[]))]))
    assert {i: b["step"] for i, b in boxes(out).items()} == {"a": "", "b": ""}


def test_a_row_without_criteria_still_names_its_steps(browser):  # noqa: F811
    out = run(browser, "layout", {"acceptance_on": True, "phases": [
        {"id": "M0", "name": "Phase 0", "lane": "now", "after": [],
         "items": [{"id": "A", "title": "A", "after": [], "criteria": [], "tasks": [task("a", covers=[2])],
                    "in_loop": False, "status": "building", "blocked_by": []}]}]})
    assert boxes(out)["a"]["step"] == "step 2"


def test_an_item_that_waits_for_another_points_from_its_last_tasks_to_the_first(browser):  # noqa: F811
    out = run(browser, "layout", view([
        item("A", task("a1"), task("a2", waits=["a1"])),
        item("B", task("b1"), task("b2", waits=["b1"]), after=["A"])]))
    assert boxes(out)["b1"]["waits"] == ["a2"]
    assert boxes(out)["b2"]["waits"] == ["b1"]


def test_milestone_bars_span_their_tasks_and_a_later_phase_comes_later(browser):  # noqa: F811
    out = run(browser, "layout", view([item("A", task("a", "done", start="1", end="2"), task("b"))],
                                      [item("B", task("c"))]))
    assert [(m["from"], m["to"], m["done"]) for m in out["milestones"]] == [(0, 1, False), (2, 2, False)]


def test_arrows_run_only_in_the_gaps(browser):  # noqa: F811
    pos = {"a": {"col": 0, "row": 0, "x": 8, "y": 40, "h": 54}, "b": {"col": 2, "row": 1, "x": 288, "y": 120, "h": 54}}
    rows = [{"top": 30, "bottom": 100}, {"top": 100, "bottom": 180}]
    out = run(browser, "arrows", [{"from": "a", "to": "b"}], pos, rows, {"w": 124, "g": 16, "nameH": 0})
    assert [a["from"] for a in out] == ["a"]
    d = out[0]["d"]
    assert d.startswith("M132 67H") and d.endswith("H286")  # leaves the right edge, enters left of b
    assert "V101H" in d or "V103H" in d or "V105H" in d  # runs across in the gap above row 1


def test_tasks_that_cover_no_criterion_of_the_spec_stand_apart(browser):  # noqa: F811
    out = run(browser, "layout", view([item("A", task("a", covers=[]), task("b", covers=[9]))]))
    assert [(s["n"], [t["id"] for t in s["tasks"]]) for s in out["rows"][0]["steps"]] == [(None, ["a", "b"])]


def test_a_milestone_without_tasks_has_no_bar(browser):  # noqa: F811
    out = run(browser, "layout", view([item("A", task("a"))], []))
    assert [m["id"] for m in out["milestones"]] == ["M0"]
