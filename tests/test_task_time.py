"""One task's time from start to merge, split into its parts."""

import json

from tests.test_time_api import add, at, client, run, task  # noqa: F401 - the client fixture


def status(c, tid, ts, frm, to):
    audit(c, "changed task status", "task", tid, ts, {"from": frm, "to": to})


def audit(c, action, object_type, object_id, ts, detail=None):
    add(c, "audit_event", uid=f"{action}-{object_id}-{ts}", ts=at(ts), actor_type="moshpit", actor_id="moshpit",
        action=action, object_type=object_type, object_id=object_id, detail=json.dumps(detail or {}), created_at=at(ts))


def segments(c, rid, *parts):
    for start, end, kind in parts:
        add(c, "run_time", run_id=rid, started=int(at_s(start)), ended=int(at_s(end)), kind=kind)


def at_s(s):
    from datetime import datetime
    return datetime.fromisoformat(at(s)).timestamp()


def get(c, tid="T-1"):
    return c.get(f"/v1/projects/demo/tasks/{tid}/time").json()


def approval(c, aid, mode, state, created, decided):
    add(c, "approval", id=aid, uid=aid, gate="merge", title="Merge", task_id="T-1", configured_mode=mode, mode=mode,
        status=state, created_at=at(created), decided_at=None if decided is None else at(decided))


def two_rounds(c, merged=True):
    """Build 0-100, review wait 100-150, review 150-200, queued 200-220, fixes 220-300, approved 330, a person 350-400."""
    task(c, "T-1", "done" if merged else "review")
    run(c, "B.1", "A-05", 0, 100, "T-1")
    segments(c, "B.1", (0, 40, "thinking"), (40, 50, "wait_person"), (50, 60, "crew_paused"),
             (60, 70, "server_stopped"), (70, 90, "tests"), (90, 95, "wait_ci"), (95, 100, "unknown"))
    status(c, "T-1", 100, "building", "review")
    run(c, "R.1", "A-07", 150, 200, "T-1", "plan")
    segments(c, "R.1", (150, 200, "thinking"))
    add(c, "review", uid="v1", task_id="T-1", verdict="changes", created_at=at(200))
    status(c, "T-1", 210, "review", "building")  # after the verdict: not a wait for review
    run(c, "B.2", "A-05", 220, 300, "T-1")
    segments(c, "B.2", (220, 280, "commands"), (280, 300, "wait_limit"))
    status(c, "T-1", 300, "building", "review")
    add(c, "review", uid="v2", task_id="T-1", verdict="approve", created_at=at(330))
    approval(c, "AP-1", "human", "approved" if merged else "open", 350, 400 if merged else None)
    # None of these is a person's wait or work on the task: the lead's gate, a withdrawn one, a planning run.
    approval(c, "AP-2", "lead", "approved", 205, 215)
    approval(c, "AP-3", "human", "withdrawn", 210, None)
    run(c, "P.1", "A-04", 200, 220, "T-1", "plan")
    if merged:
        audit(c, "merged task", "task", "T-1", 400)


def test_a_merged_task_is_split_exactly(client):  # noqa: F811
    two_rounds(client)
    body = get(client)
    assert (body["state"], body["started"], body["merged"]) == ("merged", at(0), at(400))
    assert body["parts"] == {"building": 65, "review_wait": 80, "review": 50, "fixes": 60, "limit": 20, "person": 60,
                             "crew_paused": 10, "server_stopped": 10, "unknown": 45}


def test_a_pause_between_runs_is_shown_apart(client):  # noqa: F811
    two_rounds(client)
    audit(client, "paused dispatch", "project", "demo", 205)
    audit(client, "resumed dispatch", "project", "demo", 215)
    parts = get(client)["parts"]
    assert (parts["crew_paused"], parts["unknown"]) == (20, 35)


def test_a_recorded_sleep_is_a_server_stop_and_a_persons_wait_stays(client):  # noqa: F811
    task(client, "T-1", "cancelled")
    run(client, "B.1", "A-05", 0, 1000, "T-1")
    segments(client, "B.1", (0, 200, "thinking"), (800, 1000, "thinking"))  # the sleep is in no segment
    client.db.execute("INSERT INTO server_gap (started, ended) VALUES (?, ?)", (at(200), at(800)))
    client.db.commit()
    approval(client, "AP-1", "human", "approved", 500, 600)
    parts = get(client)["parts"]
    assert (parts["building"], parts["server_stopped"], parts["person"], parts["unknown"]) == (400, 500, 100, 0)


def test_an_open_task_runs_to_now_and_a_running_run_is_not_known(client, monkeypatch):  # noqa: F811
    two_rounds(client, merged=False)
    run(client, "B.3", "A-05", 450, None, "T-1")
    monkeypatch.setattr("moshpit.db.now", lambda: at(500))
    body = get(client)
    assert (body["state"], body["merged"]) == ("open", None)
    assert body["parts"]["person"] == 10 + 100  # 350-450, then the running run
    assert body["parts"]["unknown"] == 45 + 50


def test_a_closed_task_without_a_merge_ends_at_its_last_run(client):  # noqa: F811
    task(client, "T-1", "cancelled")
    run(client, "B.1", "A-05", 0, 100, "T-1")
    segments(client, "B.1", (0, 100, "thinking"))
    body = get(client)
    assert (body["state"], body["merged"]) == ("end_unknown", None)
    assert body["parts"]["building"] == 100 == sum(body["parts"].values())


def test_an_unstored_run_still_shows_and_the_read_stores_nothing(client):  # noqa: F811
    task(client, "T-1")
    run(client, "B.1", "A-05", 0, 100, "T-1")  # ended; nobody stored its segments
    body = get(client)
    assert (body["state"], body["started"], body["merged"]) == ("end_unknown", at(0), None)
    assert body["parts"]["building"] == 100 == sum(body["parts"].values())
    assert not client.db.execute("SELECT 1 FROM run_time").fetchone()


def test_a_task_still_in_review_waits_until_now(client, monkeypatch):  # noqa: F811
    task(client, "T-1", "review")
    run(client, "B.1", "A-05", 0, 100, "T-1")
    status(client, "T-1", 100, "building", "review")
    monkeypatch.setattr("moshpit.db.now", lambda: at(160))
    assert get(client)["parts"]["review_wait"] == 60


def test_a_merge_time_before_the_first_run_gives_no_time(client):  # noqa: F811
    task(client, "T-1")
    run(client, "B.1", "A-05", 100, 200, "T-1")
    audit(client, "merged task", "task", "T-1", 50)
    assert sum(get(client)["parts"].values()) == 0


def test_a_task_without_runs_has_no_data(client):  # noqa: F811
    task(client, "T-1", "ready")
    assert get(client) == {"state": "no_data", "started": None, "merged": None, "parts": None}
    assert client.get("/v1/projects/demo/tasks/T-9/time").status_code == 404
