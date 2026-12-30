"""The change list of a chat card: every id is checked against the roadmap, and the card's lines come from moshpit's
own data, never from the lead's."""

import json

import pytest

from moshpit.flow import chat_change, discovery, future, plan
from moshpit.gates.errors import GateError
from tests.test_safe_spec_writers import project  # noqa: F401  (a fixture)


def _item(iid, title, *tasks):
    tasks = tasks or (f"Build {iid}",)
    return {"id": iid, "title": title, "spec": "\n".join(f"{n + 1}. It works." for n in range(len(tasks))),
            "tasks": [{"title": t, "owns": [f"{iid}-{n}.py"], "covers": [n + 1]} for n, t in enumerate(tasks)]}


PLAN = {"milestones": [
    {"id": "M1", "name": "Core", "items": [_item("R-1", "Add"), _item("R-2", "Sub")]},
    {"id": "M2", "name": "Sharing", "items": [_item("R-6", "Sign in"), _item("R-7", "Link", "Send", "Open"),
                                              _item("R-8", "Copy")]},
    {"id": "M3", "name": "Extras", "items": [_item("R-9", "Print")]},
]}
SCOPE = "A list can be shared.\nA list can be printed."


@pytest.fixture
def pid(conn, project):
    plan.write_plan(conn, None, project, PLAN, agent_id=None)
    discovery.update_section(conn, None, {**project, "name": "Demo"}, "scope", SCOPE, None,
                             actor_type="human", actor_id="t")
    return project["id"]


@pytest.fixture
def card(conn, project, pid):
    def make(*changes, brief=None):
        return chat_change.card(conn, project, list(changes), brief or {})
    return make


def _status(conn, item, status, title=None):
    conn.execute("UPDATE task SET status = ? WHERE item_id = ?" + (" AND title = ?" if title else ""),
                 (status, item, *([title] if title else [])))
    conn.commit()


def new(milestone="M2", title="Export as CSV", what="Excel opens it", **extra):
    return {"kind": "new", "milestone": milestone, "title": title, "what": what, **extra}


def changed(item="R-7", what="also protects the export"):
    return {"kind": "changed", "item": item, "what": what}


def moved(item="R-8", place=1, **extra):
    return {"kind": "moved", "item": item, "place": place, **extra}


def cut(item="R-9", **extra):
    return {"kind": "cut", "item": item, **extra}


def refused(card, *changes, brief=None):
    with pytest.raises(GateError) as e:
        card(*changes, brief=brief)
    return e.value


@pytest.mark.parametrize("milestone,lane", [("M1", "now"), ("M2", "next"), ("M3", "later"), ("M4", "later")])
def test_a_milestone_of_a_card_says_its_lane(conn, project, card, milestone, lane):
    fourth = {"id": "M4", "name": "Someday", "items": [_item("R-40", "Sync")]}
    plan.write_plan(conn, None, project, {"milestones": [*PLAN["milestones"], fourth]}, agent_id=None)

    assert [m["lane"] for m in card(new(milestone=milestone))["milestones"]] == [lane]


def test_a_card_shows_each_change_under_its_milestone(card):
    out = card(cut(), moved(), changed(), new(after=["R-6"]))
    assert out["milestones"] == [
        {"id": "M2", "name": "Sharing", "lane": "next", "lines": [
            {"kind": "new", "item": None, "title": "Export as CSV", "note": "Excel opens it", "after": ["R-6"]},
            {"kind": "changed", "item": "R-7", "title": "Link", "note": "also protects the export"},
            {"kind": "moved", "item": "R-8", "title": "Copy", "note": "from place 3 to place 1"}]},
        {"id": "M3", "name": "Extras", "lane": "later", "lines": [
            {"kind": "cut", "item": "R-9", "title": "Print", "note": "no work was started"}]},
    ]


def test_a_move_to_another_milestone_names_both(card):
    out = card(moved("R-6", 2, milestone="M3"))
    assert out["milestones"] == [{"id": "M3", "name": "Extras", "lane": "later", "lines": [
        {"kind": "moved", "item": "R-6", "title": "Sign in", "note": "from M2 to M3, place 2"}]}]


def test_the_card_counts_what_it_leaves_alone_and_names_the_running_work(conn, card):
    _status(conn, "R-6", "building")
    running = conn.execute("SELECT id FROM task WHERE item_id = 'R-6'").fetchone()[0]
    out = card(new(), cut())
    assert out["untouched"] == {"milestones": 1, "items": 5}  # M1; R-1, R-2, R-6, R-7, R-8
    assert out["running"] == [running]


def test_a_cut_says_what_happens_to_started_work(conn, card):
    _status(conn, "R-7", "done", "Send")
    note = card(cut("R-7"))["milestones"][0]["lines"][0]["note"]
    assert note == "1 open task is cancelled, 1 done task stays in the code"


def test_a_stuck_task_of_a_cut_item_counts_as_started(conn, card):
    _status(conn, "R-8", "stuck")
    assert card(cut("R-8"))["milestones"][0]["lines"][0]["note"] == "1 open task is cancelled"


def test_the_brief_lines_are_the_difference_to_the_signed_text(card):
    out = card(brief={"scope": "A list can be shared.\n\nA list can be exported as CSV.\n"})
    assert out["milestones"] == []
    assert out["brief"] == [{
        "section": "scope", "title": discovery.DOCS["brief"]["scope"][0], "was": SCOPE,
        "text": "A list can be shared.\n\nA list can be exported as CSV.",
        "lines": [{"kind": "out", "text": "A list can be printed."},
                  {"kind": "new", "text": "A list can be exported as CSV."}]}]


def test_an_unfinished_change_list_is_normalized(card):
    out = card(new(title="  Export \n as CSV ", what=f" see {__import__('pathlib').Path.home()}/notes "))
    line = out["milestones"][0]["lines"][0]
    assert line["title"] == "Export as CSV" and line["note"] == "see ~/notes"
    assert out["changes"] == [{"kind": "new", "milestone": "M2", "title": "Export as CSV", "what": "see ~/notes",
                               "after": []}]


@pytest.mark.parametrize("change", [
    "cut R-9", None, {}, {"kind": "future", "title": "Later"}, {"kind": "cut"}, {"kind": "cut", "item": 9},
    {"kind": "cut", "item": "R-9", "milestone": "M3"}, changed(what=""), changed(what="x" * 501), changed(what=None),
    {"kind": "cut", "item": ["R-9"]}, moved(milestone=["M2"]), new(title=" "), new(title="x" * 201), new(title=5), new(milestone=None), new(after="R-6"), new(after=[6]),
    moved(place=0), moved(place=4), moved(place="1"), moved(place=True), moved(place=3),
], ids=str)
def test_a_change_of_a_wrong_shape_is_refused(card, change):
    assert (e := refused(card, change)).status == 422 and e.code == "BAD_CHANGE"


@pytest.mark.parametrize("change", [changed("R-99"), cut("R-99"), moved("R-99"), new(milestone="M9"),
                                    moved(milestone="M9"), new(after=["R-99"])], ids=str)
def test_an_id_that_is_not_in_the_roadmap_is_refused(card, change):
    e = refused(card, change)
    assert e.code == "BAD_CHANGE" and ("R-99" in e.message or "M9" in e.message)


def test_an_empty_card_is_refused(card):
    assert refused(card).code == "BAD_CHANGE"


def test_the_list_and_the_brief_must_be_a_list_and_a_table(conn, project, pid):
    for changes, brief in ((None, {"scope": "x"}), (None, {}), ({"kind": "cut"}, {}), ("cut R-9", {}), ([], None), ([], ["scope"])):
        with pytest.raises(GateError) as e:
            chat_change.card(conn, project, changes, brief)
        assert e.value.code == "BAD_CHANGE"


def test_a_card_holds_30_changes_at_most(card):
    assert len(card(*[new(title=f"Item {n}") for n in range(30)])["changes"]) == 30
    assert refused(card, *[new(title=f"Item {n}") for n in range(31)]).code == "BAD_CHANGE"


@pytest.mark.parametrize("pair", [(changed("R-7"), cut("R-7")), (moved(), moved(place=2))], ids=str)
def test_an_item_is_named_once(card, pair):
    assert refused(card, *pair).code == "BAD_CHANGE"


@pytest.mark.parametrize("status", ["building", "review"])
@pytest.mark.parametrize("change", [changed("R-7"), cut("R-7")], ids=str)
def test_an_item_with_work_running_is_not_changed_or_cut(conn, card, status, change):
    _status(conn, "R-7", status, "Open")
    e = refused(card, change)
    assert (e.status, e.code) == (409, "TASK_ACTIVE") and "R-7" in e.message


def test_an_item_with_work_running_may_move(conn, card):
    _status(conn, "R-8", "building")
    assert card(moved())["changes"]


@pytest.mark.parametrize("change", [changed("R-1"), cut("R-1"), moved("R-1", 2), moved("R-8", 1, milestone="M1"),
                                    moved("R-1", 1, milestone="M2"), new(milestone="M1")], ids=str)
def test_a_finished_milestone_is_closed(conn, card, change):
    _status(conn, "R-1", "done")
    _status(conn, "R-2", "done")
    e = refused(card, change)
    assert (e.status, e.code) == (409, "MILESTONE_CLOSED") and "M1" in e.message


@pytest.mark.parametrize("change", [new(milestone="M4"), moved("R-6", 1, milestone="M4")])
def test_nothing_is_put_into_a_milestone_kept_for_later(conn, card, project, pid, change):
    body = future.Future(name="Reports", goal="A person sees the month.")
    assert future.add(conn, None, project, body, actor_id="t")["id"] == "M4"
    e = refused(card, change)
    assert e.code == "MILESTONE_KEPT" and "M4 is kept for later" in e.message


def test_a_done_item_is_not_cut(conn, card):
    _status(conn, "R-8", "done")
    assert refused(card, cut("R-8")).code == "ITEM_DONE"
    assert card(changed("R-8"))["changes"]


@pytest.fixture
def waiting(conn, pid):
    """R-9 waits for R-8, and M3 for R-7."""
    conn.execute("UPDATE roadmap_item SET after_items = '[\"R-8\"]' WHERE id = 'R-9'")
    conn.execute("UPDATE milestone SET after_items = '[\"R-7\"]' WHERE id = 'M3'")
    conn.commit()


@pytest.mark.usefixtures("waiting")
def test_an_item_others_wait_for_is_cut_only_with_them(card):
    assert "R-9" in refused(card, cut("R-8")).message
    assert "M3" in refused(card, cut("R-7"), cut("R-9")).message
    assert card(cut("R-8"), cut("R-9"))["changes"]
    assert card(cut("R-8"), changed("R-9"))["changes"]


def test_the_refusal_says_that_a_milestone_cannot_be_changed(conn, card, pid):
    conn.execute("UPDATE milestone SET after_items = '[\"R-7\"]' WHERE id = 'M3'")
    conn.commit()
    assert "keep R-7" in refused(card, cut("R-7")).message


def _after(conn, table, iid, *ids):
    conn.execute(f"UPDATE {table} SET after_items = ? WHERE id = ?", (json.dumps(ids), iid))
    conn.commit()


def test_an_item_does_not_move_into_a_milestone_that_waits_for_it(conn, card):
    _after(conn, "milestone", "M3", "R-7")
    e = refused(card, moved("R-7", 1, milestone="M3"))
    assert e.code == "BAD_CHANGE" and "R-7" in e.message
    assert card(moved("R-6", 1, milestone="M3"))["changes"]


def test_a_move_that_makes_items_wait_for_each_other_is_refused(conn, card):
    _after(conn, "milestone", "M3", "R-6")
    _after(conn, "roadmap_item", "R-6", "R-7")
    e = refused(card, moved("R-7", 1, milestone="M3"))
    assert e.code == "BAD_CHANGE" and "wait" in e.message


def test_a_move_that_leaves_shared_files_without_an_order_is_refused(conn, card):
    """R-9 shares a file with R-6 and is ordered only by the `after` of its milestone."""
    _after(conn, "milestone", "M3", "R-6")
    conn.execute("UPDATE task SET owns = '[\"R-6-0.py\"]' WHERE item_id = 'R-9'")
    conn.commit()
    e = refused(card, moved("R-9", 1, milestone="M2"))
    assert e.code == "BAD_CHANGE" and "R-6-0.py" in e.message
    assert card(moved("R-9", 1, milestone="M2"), changed("R-6"))["changes"]  # the planner writes R-6 anew


def test_files_that_were_shared_without_an_order_before_do_not_block_a_move(conn, card):
    conn.execute("UPDATE task SET owns = '[\"R-6-0.py\"]' WHERE item_id = 'R-9'")
    conn.commit()
    assert card(moved())["changes"]


def test_a_cancelled_task_shares_no_files(conn, card):
    conn.execute("UPDATE task SET owns = '[\"R-6-0.py\"]', status = 'cancelled' WHERE item_id = 'R-9'")
    _after(conn, "milestone", "M3", "R-6")
    assert card(moved("R-9", 1, milestone="M2"))["changes"]


def test_a_cut_item_that_a_changed_one_names_does_not_stop_a_move(conn, card):
    _after(conn, "roadmap_item", "R-9", "R-8")
    assert card(cut("R-8"), changed("R-9"), moved("R-2", 1))["changes"]


def test_two_moves_are_shown_as_the_places_they_end_at(card):
    out = card(moved("R-8", 1), moved("R-6", 1))  # R-6, R-7, R-8 become R-6, R-8, R-7
    assert [(ln["item"], ln["note"]) for ln in out["milestones"][0]["lines"]] == [
        ("R-8", "from place 3 to place 2"), ("R-6", "place 1")]


def test_moves_that_end_where_they_began_are_refused(card):
    assert refused(card, moved("R-8", 1), moved("R-6", 1), moved("R-7", 2)).code == "BAD_CHANGE"
    assert refused(card, cut("R-6"), moved("R-8", 1), moved("R-7", 1)).code == "BAD_CHANGE"


@pytest.mark.parametrize("text", ["A list can be shared.\n## Out of scope\nPrinting is out.",
                                  "New.\n## Scope   \nx"])
def test_a_brief_text_with_the_heading_of_a_section_is_refused(card, text):
    e = refused(card, brief={"scope": text})
    assert e.code == "BAD_CHANGE" and "heading" in e.message


def test_spaces_at_the_end_of_a_line_are_no_change(card):
    assert refused(card, brief={"scope": SCOPE.replace("\n", "  \n")}).code == "BAD_CHANGE"


def test_another_heading_in_a_brief_text_is_fine(card):
    assert card(brief={"scope": "## Printing\nOut."})["brief"]


def test_a_large_rewrite_of_near_equal_lines_is_compared_by_line(conn, project, card):
    was, new = ("\n".join(f"- item {n:04} {word}" for n in range(1000)) for word in ("ok", "no"))
    discovery.update_section(conn, None, {**project, "name": "Demo"}, "scope", was, None,
                             actor_type="human", actor_id="t")
    lines = card(brief={"scope": new})["brief"][0]["lines"]
    assert [ln["kind"] for ln in lines].count("out") == 1000 and len(lines) == 2000


def test_a_change_of_indentation_is_a_change(conn, project, card):
    discovery.update_section(conn, None, {**project, "name": "Demo"}, "scope", "- a\n- b", None,
                             actor_type="human", actor_id="t")
    assert card(brief={"scope": "- a\n  - b"})["brief"][0]["lines"] == [
        {"kind": "out", "text": "- b"}, {"kind": "new", "text": "  - b"}]


def test_a_new_item_cannot_wait_for_a_cut_one(card):
    assert refused(card, new(after=["R-9"]), cut()).code == "BAD_CHANGE"


def test_a_card_cannot_cut_the_whole_roadmap(card):
    every = [cut(i) for i in ("R-1", "R-2", "R-6", "R-7", "R-8", "R-9")]
    assert refused(card, *every).code == "BAD_CHANGE"
    assert card(*every, new())["changes"]


def test_a_card_keeps_the_limit_of_items(conn, card, pid):
    for n in range(plan.MAX_ITEMS - 6 - 1):
        conn.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path)"
                     " VALUES (?,?,'M3','x',?,'x')", (pid, f"X-{n}", n + 2))
    conn.commit()
    assert card(new())["changes"]
    assert refused(card, new(), new(title="Two")).code == "BAD_CHANGE"
    assert card(new(), new(title="Two"), cut())["changes"]


@pytest.mark.parametrize("brief", [{"nope": "x"}, {"scope": ""}, {"scope": 5}, {"scope": "x" * 100_000},
                                   {"scope": SCOPE}, {"scope": f"\n{SCOPE}\n\n"}], ids=lambda b: str(b)[:30])
def test_a_brief_change_that_is_wrong_or_changes_nothing_is_refused(card, brief):
    assert refused(card, brief=brief).code == "BAD_CHANGE"


def _numbered(n: int) -> str:
    return "\n".join(f"- {i}" for i in range(n))


def test_a_brief_text_of_as_many_lines_as_a_card_takes_is_compared(card):
    brief = {"scope": _numbered(2000).replace("\n", "\n\n")}  # empty lines are not compared

    assert len(card(brief=brief)["brief"][0]["lines"]) == 2002  # two go, 2000 come


@pytest.mark.parametrize("which", ["new", "old"])
def test_a_brief_text_with_too_many_lines_is_refused(conn, project, card, which):
    long = _numbered(2001)
    if which == "old":
        discovery.update_section(conn, None, {**project, "name": "Demo"}, "scope", long, None,
                                 actor_type="human", actor_id="t")

    e = refused(card, brief={"scope": long if which == "new" else "One line."})

    assert e.code == "BAD_CHANGE" and "2000 lines" in e.message


@pytest.mark.parametrize("data", [b"\xff\xfe broken", None], ids=["not utf-8", "a folder"])
def test_a_brief_that_cannot_be_read_is_refused(project, card, repo, data):
    path = repo / ".moshpit" / "discovery" / "brief.md"
    path.unlink()
    path.write_bytes(data) if data else path.mkdir()
    e = refused(card, brief={"scope": "Another text."})
    assert (e.status, e.code) == (422, "DISCOVERY_FILE_UNREADABLE") and str(repo) not in e.message


def test_a_brief_folder_that_cannot_be_opened_is_refused(card, repo):
    folder = repo / ".moshpit" / "discovery"
    folder.rename(folder.with_name("moved"))
    folder.symlink_to("x" * 300)  # a name too long to look up: an OSError for root too, which no file mode gives
    e = refused(card, brief={"scope": "Another text."})
    assert (e.status, e.code) == (422, "DISCOVERY_FILE_UNREADABLE") and str(repo) not in e.message


@pytest.fixture(params=["shared files", "own item", "a loop"])
def old_fault(request, conn, pid):
    """Something the plan check refuses already, in items that the moves below leave alone."""
    if request.param == "shared files":
        conn.execute("UPDATE task SET owns = '[\"R-1-0.py\"]' WHERE item_id = 'R-2'")
        conn.commit()
    elif request.param == "own item":
        _after(conn, "milestone", "M1", "R-1")
    else:
        _after(conn, "roadmap_item", "R-1", "R-2")
        _after(conn, "roadmap_item", "R-2", "R-1")


@pytest.mark.usefixtures("old_fault")
@pytest.mark.parametrize("fault", ["own item", "a loop", "shared files"])
def test_an_old_fault_does_not_let_a_new_one_through(conn, card, fault):
    assert card(moved())["changes"]  # the old one alone does not block a move
    if fault == "own item":
        _after(conn, "milestone", "M3", "R-7")
        move = moved("R-7", 1, milestone="M3")
    elif fault == "a loop":
        _after(conn, "milestone", "M3", "R-6")
        _after(conn, "roadmap_item", "R-6", "R-7")
        move = moved("R-7", 1, milestone="M3")
    else:
        _after(conn, "milestone", "M3", "R-6")
        conn.execute("UPDATE task SET owns = '[\"R-6-0.py\"]' WHERE item_id = 'R-9'")
        conn.commit()
        move = moved("R-9", 1, milestone="M2")
    assert refused(card, move).code == "BAD_CHANGE"


def test_an_old_clash_stays_the_same_one_when_a_move_turns_the_pair_around(conn, card):
    conn.execute("UPDATE task SET owns = '[\"R-2-0.py\"]' WHERE item_id = 'R-6'")
    conn.commit()
    assert card(moved("R-6", 1, milestone="M1"))["changes"]


def _done(conn, *items):
    for iid in items:
        _status(conn, iid, "done")


def test_the_items_of_finished_milestones_do_not_count_against_the_limit(conn, card):
    for n in range(plan.MAX_ITEMS - 4):
        conn.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path)"
                     " VALUES (?,?,'M3','x',?,'x')", ("demo", f"X-{n}", n + 2))
    _done(conn, "R-1", "R-2")  # M1 is finished: 100 items are open
    assert refused(card, new()).code == "BAD_CHANGE"
    assert card(new(), cut())["changes"]


def test_a_move_past_a_finished_milestone_ignores_its_done_tasks(conn, card):
    """R-9 shares a file with R-1, and only the `after` of its milestone orders them. M1 is finished."""
    conn.execute("UPDATE task SET owns = '[\"R-1-0.py\"]' WHERE item_id = 'R-9'")
    _after(conn, "milestone", "M3", "R-1")
    _done(conn, "R-1", "R-2")
    assert card(moved("R-9", 1, milestone="M2"))["changes"]
