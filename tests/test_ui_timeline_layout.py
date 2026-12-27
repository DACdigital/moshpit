"""What each task of the roadmap timeline says, and the step it stands under.

The helper (ui/src/lib/tasksLayout.js) is run in a real browser page. Skipped when playwright or a browser is missing."""

from pathlib import Path

from tests.test_ui_time import browser  # noqa: F401  (the browser fixture)

SRC = Path(__file__).resolve().parents[1] / "ui" / "src" / "lib" / "tasksLayout.js"


def run(browser, call, *args):  # noqa: F811
    page = browser.new_page()
    try:
        page.goto("about:blank")
        page.add_script_tag(type="module", content=SRC.read_text() + "\nwindow.fns = { layout }")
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


def test_items_that_wait_for_each_other_say_blocked(browser):  # noqa: F811
    out = run(browser, "layout", view([item("A", task("a"), after=["B"], in_loop=True),
                                       item("B", task("b"), after=["A"], in_loop=True)]))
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
        "first": "step 2", "two": "step 2", "after": "step 2", "both": "steps 1, 2"}
    assert [[t["id"] for t in s["tasks"]] for s in out["rows"][0]["steps"]] == [["both"], ["first", "two", "after"]]


def test_tasks_that_cover_no_criterion_of_the_spec_stand_apart(browser):  # noqa: F811
    out = run(browser, "layout", view([item("A", task("a", covers=[]), task("b", covers=[9]))]))
    assert [(s["n"], [t["id"] for t in s["tasks"]]) for s in out["rows"][0]["steps"]] == [(None, ["a", "b"])]
