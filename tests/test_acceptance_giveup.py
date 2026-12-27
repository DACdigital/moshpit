"""A scenario writer that cannot start holds the merge and asks a person; only a person can merge without the check."""

import pytest

from moshpit import audit
from moshpit.flow import acceptance, start_queue
from moshpit.runs.manager import RunError
from tests.test_acceptance import acc, approve_all  # noqa: F401  (acc is a fixture)
from tests.flow_env import GOOD_ADD, builder
from tests.test_idle_runs import actions, pass_over, refuse_po_starts
from tests.test_po_retry import UI, retry

WHY = {"note": "no browser on this machine"}


def card(f):
    return f.get("/next").json()["action"]


def waive(f, headers=UI, body=WHY):
    return f.c.post(f"{f.p}/acceptance/items/R-1/waive", json=body, headers={"Host": "127.0.0.1", **headers})


def builder_in_review(f):
    f.script.on["reviewer"] = approve_all
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD + "# built\n"})
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"], "review of T-1")


def merge_refused(f):
    r = f.post("/tasks/T-1/merge-request")
    assert r.status_code == 409 and r.json()["error"]["code"] == "ACCEPTANCE_PENDING"


def queued_start_gives_up(f, monkeypatch):
    """R-1 with its spec approved, its builder in review and a queued scenario start that fails three times."""
    flow = f.c.app.state.flow
    refuse_po_starts(f)
    f.plan_and_approve_specs()
    builder_in_review(f)

    start, broken = flow._start, [True]

    async def refuse(*a, **k):
        if broken:
            raise RunError(500, "BROKEN", "the agent program is missing")
        return await start(*a, **k)

    monkeypatch.setattr(flow, "_start", refuse)
    with flow.conn() as c:
        acceptance.claim(c, "demo", "R-1")
        c.execute("UPDATE scenario_set SET exempt = '[]'")  # T-1 was finished after the start was queued
        start_queue.enqueue(c, "demo", start_queue.item_key("R-1"), "scenarios", "po-agent", {"item": "R-1", "note": ""})
        c.commit()
    for _ in range(3):
        f.c.portal.call(flow.drain_start_queue)
    return broken


def test_a_given_up_start_holds_the_merge_and_says_so(acc, monkeypatch):
    f = acc
    queued_start_gives_up(f, monkeypatch)
    assert f.get("/acceptance/items/R-1").json()["status"] == "writing"
    assert actions(f, "acceptance flow skipped") == []
    merge_refused(f)
    a = card(f)
    assert a["retry_item"] == a["waive_item"] == "R-1" and a["kind"] == "stuck"
    for part in ("PO agent", "R-1", "T-1", "3 tries", "the agent program is missing"):
        assert part in a["title"] + a["detail"], part


def test_a_given_up_start_is_not_tried_again_by_itself(acc, monkeypatch):
    f = acc
    queued_start_gives_up(f, monkeypatch)
    before = actions(f, "scenarios not started")
    assert f.get("/acceptance/items/R-1").json()["status"] == "writing"
    for _ in range(3):
        pass_over(f)
    assert actions(f, "scenarios not started") == before and actions(f, "restarted po-agent") == []


def test_refused_first_starts_put_the_same_card_up(acc):
    f = acc
    refuse_po_starts(f)
    f.plan_and_approve_specs()
    for _ in range(4):
        pass_over(f)
    builder_in_review(f)
    merge_refused(f)
    a = card(f)
    assert a["retry_item"] == a["waive_item"] == "R-1" and "3 tries" in a["detail"]


def test_try_again_takes_the_card_away(acc, monkeypatch):
    f = acc
    queued_start_gives_up(f, monkeypatch).clear()
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE role SET mcp_servers = '[]' WHERE id = 'po-agent'")
        c.commit()
    f.ok(retry(f), 202)
    f.until(lambda: f.get("/acceptance/items/R-1").json()["status"] == "review", "the scenarios are written")
    assert "waive_item" not in card(f)


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://elsewhere.example"}, {"Sec-Fetch-Site": "cross-site"}],
                         ids=["a program", "another page", "cross site"])
def test_only_a_person_can_merge_without_the_check(acc, monkeypatch, headers):
    f = acc
    queued_start_gives_up(f, monkeypatch)
    assert waive(f, headers).status_code == 403
    merge_refused(f)
    assert actions(f, "waived acceptance") == []


def test_a_person_merges_without_the_check_with_a_reason_in_the_log(acc, monkeypatch):
    f = acc
    queued_start_gives_up(f, monkeypatch)
    merge_refused(f)
    assert waive(f, body={"note": "  "}).status_code == 422
    assert waive(f).status_code == 201
    [row] = actions(f, "waived acceptance")
    assert WHY["note"] in row["detail"]
    assert "waive_item" not in card(f)
    f.ok(f.post("/tasks/T-1/merge-request"), 201)



def test_a_refused_start_holds_the_merge_from_the_first_try_and_exempts_nothing(acc):
    f = acc
    refuse_po_starts(f)
    f.plan_and_approve_specs()
    f.until(lambda: actions(f, "scenarios not started"), "refused once")
    builder_in_review(f)  # built while the writer has not started yet
    merge_refused(f)
    for _ in range(4):
        pass_over(f)
    merge_refused(f)
    assert card(f)["waive_item"] == "R-1"


def test_a_refused_try_again_keeps_the_card_and_the_merge_waiting(acc):
    f = acc
    refuse_po_starts(f)
    f.plan_and_approve_specs()
    for _ in range(4):
        pass_over(f)
    builder_in_review(f)
    assert retry(f).status_code == 409
    merge_refused(f)
    assert card(f)["waive_item"] == "R-1" and "3 tries" not in card(f)["detail"]
    before = actions(f, "scenarios not started")
    pass_over(f)
    merge_refused(f)
    assert actions(f, "scenarios not started") == before


def test_the_item_offers_the_waive_only_while_a_merge_waits(acc):
    f = acc
    refuse_po_starts(f)
    f.plan_and_approve_specs()
    for _ in range(4):
        pass_over(f)
    def view():
        return f.get("/acceptance/items/R-1").json()

    assert view()["merge_waits"] is False  # nothing is built yet
    builder_in_review(f)
    assert view()["merge_waits"] is True
    assert waive(f).status_code == 201
    assert view()["merge_waits"] is False


def test_an_item_with_no_scenario_work_yet_has_no_merge_waiting(acc):
    f = acc
    view = f.ok(f.get("/acceptance/items/R-1"))
    assert view["status"] == "none" and view["merge_waits"] is False and view["scenarios"] == []


def test_used_up_restarts_stay_used_up_after_a_server_restart(acc):
    f = acc
    with f.c.app.state.flow.conn() as c:  # what a server holds after its restart: the claim and the log, no count
        acceptance.claim(c, "demo", "R-1")
        audit.record(c, "demo", acceptance.PO_GAVE_UP, "scenarios", "R-1", {"restarts": 2}, actor_type="moshpit",
                     actor_id="moshpit")
        c.commit()
    pass_over(f)
    assert actions(f, "restarted po-agent") == []
