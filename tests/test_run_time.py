"""How a run's records split its time: each second has one kind, and nothing is guessed."""

from datetime import datetime, timedelta, timezone

from moshpit.run_time import Wait, split

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def at(s):
    return (T0 + timedelta(seconds=s)).isoformat()


def call(s, cid, name="Bash", **args):
    return at(s), "tool_call", {"id": cid, "name": name, "input": args}


def result(s, cid, summary=""):
    return at(s), "tool_result", {"id": cid, "ok": True, "summary": summary}


def end_turn(s):
    return at(s), "turn_end", {}


def totals(end, events, waits=(), pauses=(), **kw):
    out: dict[str, int] = {}
    for a, b, kind in split(at(0), at(end), events, waits, [(at(a), at(b)) for a, b in pauses], **kw):
        out[kind] = out.get(kind, 0) + b - a
    assert sum(out.values()) == end
    return out


def test_a_fixed_set_of_events_gives_the_exact_split():
    events = [call(5, "a", "Read"), result(8, "a"), call(10, "b", command="pytest -q"), result(70, "b"),
              call(75, "c", "Edit"), result(76, "c"), call(80, "d", command="sleep 9"), result(89, "d"), end_turn(90)]
    assert totals(100, events) == {"commands": 3, "tests": 60, "wait_ci": 9, "idle": 10, "thinking": 18}


def test_a_wait_at_a_gate_is_not_work():
    waits = [Wait(at(120), at(360), "wait_person", blocking=True)]
    events = [(at(120), "permission_request", {"request_id": "r"}), end_turn(600)]
    assert totals(600, events, waits) == {"thinking": 360, "wait_person": 240}


def test_a_permission_wait_during_an_open_tool_call_adds_nothing_to_the_tool():
    events = [call(10, "a", command="pytest"), result(130, "a"), end_turn(140)]
    waits = [Wait(at(10), at(100), "wait_agent", blocking=True)]
    assert totals(140, events, waits) == {"thinking": 20, "tests": 30, "wait_agent": 90}


def test_a_question_the_agent_works_past_is_not_waiting_until_it_stops():
    events = [call(10, "q", "mcp__moshpit__moshpit_ask"), result(40, "q"), call(50, "a", "Read"), result(60, "a"),
              end_turn(70)]
    waits = [Wait(at(10), None, "wait_person", blocking=False)]
    assert totals(100, events, waits) == {"wait_person": 60, "thinking": 30, "commands": 10}


def test_a_limit_pause_a_crew_pause_and_a_restart_have_their_own_kinds():
    events = [(at(10), "rate_limit", {"status": "paused"}), (at(40), "rate_limit", {"status": "resumed"}),
              end_turn(50), (at(90), "system", {"event": "message_delivered"})]
    got = totals(200, events, pauses=[(0, 80)], cut_by_restart=True)
    assert got == {"thinking": 20, "wait_limit": 30, "crew_paused": 30, "idle": 10, "server_stopped": 110}


def test_a_call_with_no_result_is_not_known():
    assert totals(100, [call(10, "a", command="pytest"), end_turn(70)]) == {"thinking": 10, "unknown": 60, "idle": 30}


def test_a_background_step_with_a_known_end_counts_once_for_its_command():
    events = [call(10, "a", command="pytest", run_in_background=True),
              result(11, "a", "Command running in background with ID: b1. Output is written to x"),
              call(20, "w", "TaskOutput", task_id="b1"), result(50, "w", "<status>running</status>"),
              call(60, "z", "TaskOutput", task_id="b1"), result(70, "z", "<status>completed</status>"), end_turn(80)]
    assert totals(90, events) == {"thinking": 20, "tests": 60, "idle": 10}


def test_a_background_step_with_no_known_end_is_not_known():
    events = [call(10, "a", command="pytest", run_in_background=True),
              result(11, "a", "Command running in background with ID: b1"),
              call(20, "r", "Read"), result(30, "r"), end_turn(50)]
    assert totals(60, events) == {"thinking": 10, "unknown": 30, "commands": 10, "idle": 10}


def test_a_call_recovered_from_the_transcript_adds_no_time():
    events = [end_turn(50), (at(60), "tool_call", {"id": "x", "name": "Bash", "input": {"command": "pytest"},
                                                  "source": "transcript"})]
    assert totals(60, events) == {"thinking": 50, "idle": 10}
