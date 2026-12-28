"""Taking feedback notes into "Plan more work", putting them back and deleting them."""

import pytest

from tests.test_notes_api import UI, flow, listed, phone, write  # noqa: F401  (flow is a fixture)


def note(f, text="The form forgets my number", pid="demo"):
    return f.ok(write(f, text, pid=pid), 201)["id"]


def plan(f, headers=UI, base="", **body):
    return f.c.post(base + f.p + "/planning/start", json=body, headers=headers)


def prompts(f):
    return [p for c in f.sdk.clients for p in c.prompts if p.startswith("Build planning")]


def change(f, query):
    """Set up a state in the database, committed."""
    with f.c.app.state.flow.conn() as c:
        c.execute(query)
        c.commit()


def state(f):
    """Each listed note's text -> was it taken into a plan."""
    return {n["text"]: bool(n["taken_at"]) for n in listed(f)}


def act(f, nid, what, headers=UI, base=""):
    path = f"{base}/v1/notes/{nid}"
    return f.c.delete(path, headers=headers) if what == "delete" else f.c.post(path + "/put-back", headers=headers)


@pytest.mark.parametrize("on_a_phone", [False, True], ids=["this-computer", "phone"])
def test_ticked_notes_reach_the_planner_and_are_marked_taken(flow, on_a_phone):  # noqa: F811
    first, second = note(flow, "add a cancel link\nto the e-mail"), note(flow, "show prices with VAT")
    note(flow, "not ticked")
    run = flow.ok(plan(flow, note="and export to CSV", note_ids=[first, second, first], **(phone(flow) if on_a_phone else {})), 201)
    flow.until(lambda: prompts(flow), "the planner's prompt")
    got = prompts(flow)[0]
    assert (f"and export to CSV\n\nThe person's notes:\n- note {first}: add a cancel link\n  to the e-mail\n"
            f"- note {second}: show prices with VAT") in got
    assert "not ticked" not in got and got.count("cancel link") == 1
    assert state(flow) == {"add a cancel link\nto the e-mail": True, "show prices with VAT": True, "not ticked": False,
                           "and export to CSV": True}
    assert [r["taken_run"] for r in flow.sql("SELECT taken_run FROM feedback_note WHERE taken_at IS NOT NULL")] == [
        run["id"]] * 3
    rows = flow.sql("SELECT * FROM audit_event WHERE action = 'took note into planning'")
    assert {first, second} < {a["object_id"] for a in rows}


def test_ticked_notes_alone_are_enough(flow):  # noqa: F811
    nid = note(flow, "only this")
    flow.ok(plan(flow, note_ids=[nid]), 201)
    flow.until(lambda: prompts(flow), "the planner's prompt")
    assert f"The person's notes:\n- note {nid}: only this" in prompts(flow)[0]


def test_a_start_that_fails_leaves_the_notes_open(flow):  # noqa: F811
    nid = note(flow, "keep me open")
    change(flow, "UPDATE project SET current_phase = 'design' WHERE id = 'demo'")
    assert plan(flow, note_ids=[nid]).status_code == 409
    assert state(flow) == {"keep me open": False}


@pytest.mark.parametrize("why", ["taken", "deleted", "another-project", "unknown"])
def test_a_note_that_is_not_open_here_starts_nothing(flow, why):  # noqa: F811
    nid = note(flow)
    if why == "taken":
        change(flow, "UPDATE feedback_note SET taken_at = created_at")
    elif why == "deleted":
        change(flow, "UPDATE feedback_note SET deleted_at = created_at")
    elif why == "another-project":
        change(flow, "INSERT INTO project (id, uid, name, repo_path, created_at)"
                 " VALUES ('other', 'u-o', 'Other', '/nowhere', '2026-01-01') ")
        change(flow, "UPDATE feedback_note SET project_id = 'other'")
    r = plan(flow, note_ids=["nothing" if why == "unknown" else nid])
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOTE_NOT_OPEN"
    assert not prompts(flow)


def test_notes_too_long_together_start_nothing(flow):  # noqa: F811
    ids = [note(flow, str(n) * 2000) for n in range(4)]
    r = plan(flow, note="x", note_ids=ids)
    assert r.status_code == 422 and r.json()["error"]["code"] == "NOTES_TOO_LONG"
    assert "tick fewer notes or write less" in r.json()["error"]["message"]
    assert not prompts(flow) and not any(state(flow).values())


def test_only_the_persons_words_count_for_the_length(flow):  # noqa: F811
    run = flow.ok(plan(flow, note="x" * 8000), 201)
    [typed] = listed(flow)
    flow.ok(act(flow, typed["id"], "put-back"))
    assert plan(flow, note="y", note_ids=[typed["id"]]).status_code == 422
    flow.until(lambda: prompts(flow) and not flow.c.app.state.runs.turn_active("demo", run["id"]), "the planner's turn is over")
    flow.ok(plan(flow, note_ids=[typed["id"]]), 201)


def test_a_note_of_a_planner_that_failed_can_be_put_back_and_sent_again(flow):  # noqa: F811
    async def crashes(client, text, tools):
        raise RuntimeError("the worker fell over")

    flow.script.on["planner"] = crashes
    nid = note(flow, "send me again")
    run = flow.ok(plan(flow, note_ids=[nid]), 201)
    flow.until(lambda: flow.sql(f"SELECT 1 FROM run WHERE id = '{run['id']}' AND status = 'failed'"), "crashed")
    assert state(flow) == {"send me again": True}
    del flow.script.on["planner"]
    flow.ok(act(flow, nid, "put-back"))
    flow.ok(plan(flow, note_ids=[nid]), 201)
    flow.until(lambda: len(prompts(flow)) == 2, "the second planner's prompt")
    assert f"- note {nid}: send me again" in prompts(flow)[1]


def test_one_start_takes_at_most_100_notes(flow):  # noqa: F811
    r = plan(flow, note_ids=[str(n) for n in range(101)])
    assert r.status_code == 422 and not prompts(flow)


def test_only_moshpits_own_page_may_take_notes(flow):  # noqa: F811
    r = plan(flow, headers={}, note_ids=[note(flow)])
    assert r.status_code == 403 and not prompts(flow) and not any(state(flow).values())
    assert plan(flow, headers={}).status_code == 201  # a start without notes is as before


def test_a_taken_note_can_be_put_back(flow):  # noqa: F811
    nid = note(flow, "again")
    flow.ok(plan(flow, note_ids=[nid]), 201)
    flow.ok(act(flow, nid, "put-back", **phone(flow)))
    assert state(flow) == {"again": False}
    assert flow.sql("SELECT taken_run FROM feedback_note") == [{"taken_run": None}]
    assert flow.sql("SELECT COUNT(*) AS n FROM audit_event WHERE action = 'put note back'") == [{"n": 1}]


def test_a_deleted_note_is_gone_from_the_list_but_kept(flow):  # noqa: F811
    nid = note(flow)
    flow.ok(act(flow, nid, "delete", **phone(flow)))
    assert listed(flow) == [] and len(flow.sql("SELECT id FROM feedback_note")) == 1
    assert flow.sql("SELECT COUNT(*) AS n FROM audit_event WHERE action = 'deleted note'") == [{"n": 1}]


@pytest.mark.parametrize("what,before", [
    ("put-back", None), ("put-back", "deleted_at"), ("delete", "deleted_at"), ("delete", "taken_at"),
], ids=["put-back-open", "put-back-deleted", "delete-twice", "delete-taken"])
def test_a_note_in_another_state_is_left_alone(flow, what, before):  # noqa: F811
    nid = note(flow)
    if before:
        change(flow, f"UPDATE feedback_note SET {before} = created_at")
    if what == "put-back" and before:
        change(flow, "UPDATE feedback_note SET taken_at = created_at")
    was = flow.sql("SELECT * FROM feedback_note")
    r = act(flow, nid, what)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOTE_CHANGED"
    assert flow.sql("SELECT * FROM feedback_note") == was


@pytest.mark.parametrize("what", ["delete", "put-back"])
def test_only_moshpits_own_page_may_delete_or_put_back(flow, what):  # noqa: F811
    nid = note(flow)
    if what == "put-back":
        change(flow, "UPDATE feedback_note SET taken_at = created_at")
    was = flow.sql("SELECT * FROM feedback_note")
    assert act(flow, nid, what, headers={}).status_code == 403
    assert flow.sql("SELECT * FROM feedback_note") == was
