"""How a run's records split its time: each second has one kind, and nothing is guessed."""

from datetime import UTC, datetime, timedelta

import pytest

from moshpit.run_time import Wait, split

T0 = datetime(2026, 1, 1, tzinfo=UTC)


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


def test_a_restart_does_not_hide_an_open_wait_at_a_gate():
    events = [call(10, "a", command="git push"), (at(10), "permission_request", {"request_id": "r"})]
    waits = [Wait(at(10), None, "wait_person", blocking=True)]
    assert totals(7200, events, waits, cut_by_restart=True) == {"thinking": 10, "wait_person": 7190}


def test_a_restart_does_not_hide_a_pause_for_a_usage_limit():
    events = [(at(10), "rate_limit", {"status": "paused"})]
    assert totals(100, events, cut_by_restart=True) == {"thinking": 10, "wait_limit": 90}


def test_a_call_open_at_a_restart_is_not_known():
    assert totals(100, [call(10, "a", command="pytest")], cut_by_restart=True) == {"thinking": 10, "unknown": 90}


def _background_wait(*more):
    return [call(10, "a", command="gh run watch 5", run_in_background=True),
            result(11, "a", "Command running in background with ID: b1"), *more]


def test_thinking_beside_a_background_wait_is_thinking():
    events = _background_wait(call(90, "w", "TaskOutput", task_id="b1"),
                              result(90, "w", "<status>completed</status>"), end_turn(100))
    assert totals(100, events) == {"thinking": 100}


def test_a_background_wait_counts_while_no_turn_is_open():
    events = _background_wait(end_turn(20), call(50, "w", "TaskOutput", task_id="b1"),
                              result(50, "w", "<status>completed</status>"), end_turn(60))
    assert totals(60, events) == {"thinking": 30, "wait_ci": 30}


def test_a_background_wait_counts_while_the_agent_is_blocked_on_it():
    events = _background_wait(call(30, "w", "TaskOutput", task_id="b1"), result(70, "w", "<status>running</status>"),
                              call(80, "z", "TaskOutput", task_id="b1"),
                              result(95, "z", "<status>completed</status>"), end_turn(100))
    assert totals(100, events) == {"thinking": 45, "wait_ci": 55}


def test_records_from_outside_the_run_are_cut_to_it():
    waits = [Wait(at(-30), at(20), "wait_person", blocking=True), Wait(at(90), at(500), "wait_agent", blocking=True)]
    assert totals(100, [], waits, pauses=[(-50, -10)]) == {"wait_person": 20, "thinking": 70, "wait_agent": 10}


def test_a_limit_pause_still_open_at_the_end_lasts_to_the_end():
    events = [(at(30), "rate_limit", {"status": "paused"})]
    assert totals(100, events) == {"thinking": 30, "wait_limit": 70}


def test_a_transcript_call_in_the_middle_of_a_run_adds_no_time():
    events = [(at(20), "tool_call", {"id": "x", "name": "Bash", "input": {"command": "pytest"},
                                     "source": "transcript"}), end_turn(50)]
    assert totals(60, events) == {"thinking": 50, "idle": 10}


def test_a_tool_with_ask_inside_its_name_is_not_a_question():
    events = [call(10, "r", "mcp__moshpit__moshpit_task_restart"), result(20, "r"), end_turn(30)]
    waits = [Wait(at(0), None, "wait_person", blocking=False)]
    assert totals(30, events, waits) == {"thinking": 30}


def test_a_second_pause_for_the_limit_keeps_the_first_start():
    events = [(at(10), "rate_limit", {"status": "paused"}), (at(40), "rate_limit", {"status": "paused"}),
              (at(60), "rate_limit", {"status": "resumed"}), end_turn(70)]
    assert totals(100, events) == {"thinking": 20, "wait_limit": 50, "idle": 30}


def test_a_run_that_ends_before_it_starts_has_no_time():
    assert split(at(100), at(90), []) == []  # the clock of the computer was set back during the run


def test_a_long_quiet_turn_is_not_known_and_a_shorter_one_is_thinking():
    assert totals(1801, [end_turn(1801)]) == {"unknown": 1801}
    assert totals(1800, [end_turn(1800)]) == {"thinking": 1800}


def test_an_open_command_may_be_quiet_for_longer_than_a_turn():
    events = [call(10, "a", command="pytest"), result(5410, "a"), end_turn(5420)]
    assert totals(5420, events) == {"thinking": 20, "tests": 5400}
    events = [call(10, "a", command="pytest"), result(7211, "a"), end_turn(7220)]
    assert totals(7220, events) == {"thinking": 19, "unknown": 7201}


def test_recorded_waits_keep_their_kind_in_a_long_quiet_stretch():
    events = [(at(10), "permission_request", {"request_id": "r"}), end_turn(9000)]
    waits = [Wait(at(10), at(4000), "wait_person", blocking=True)]
    assert totals(9000, events, waits) == {"thinking": 10, "wait_person": 3990, "unknown": 5000}
    assert totals(9000, [end_turn(9000)], pauses=[(100, 4000)]) == {"crew_paused": 3900, "unknown": 5100}


def test_a_limit_pause_a_server_stop_and_idle_time_keep_their_kind_however_long():
    paused = [(at(10), "rate_limit", {"status": "paused"}), (at(9000), "rate_limit", {"status": "resumed"}),
              end_turn(9010)]
    assert totals(9010, paused) == {"thinking": 20, "wait_limit": 8990}
    assert totals(9000, [(at(10), "assistant", {})], cut_by_restart=True) == {"thinking": 10, "server_stopped": 8990}
    again = [end_turn(10), (at(9000), "system", {"event": "turn_started"}), end_turn(9010)]
    assert totals(9010, again) == {"thinking": 20, "idle": 8990}


def recorded(total, events, gaps, pauses=()):
    out: dict[str, int] = {}
    for a, b, kind in split(at(0), at(total), events, (), [(at(a), at(b)) for a, b in pauses],
                            gaps=[(at(a), at(b)) for a, b in gaps]):
        out[kind] = out.get(kind, 0) + b - a
    return out


@pytest.mark.parametrize("gap, left", [((400, 600), 800), ((-500, 100), 900), ((900, 2000), 900)],
                         ids=["inside", "over-the-start", "over-the-end"])
def test_a_recorded_gap_is_cut_out_as_far_as_it_overlaps_the_run(gap, left):
    assert recorded(1000, [end_turn(1000)], [gap]) == {"thinking": left}


def test_a_recorded_gap_after_the_run_does_not_make_its_turn_not_known():
    assert recorded(1800, [end_turn(1800)], [(5000, 6000)]) == {"thinking": 1800}


def test_a_turn_that_is_quiet_only_because_of_a_recorded_gap_stays_a_turn():
    assert recorded(9100, [end_turn(9100)], [(50, 9050)]) == {"thinking": 100}


def test_a_gap_inside_a_crew_pause_is_taken_off_once():
    assert recorded(1000, [end_turn(100)], [(300, 500)], pauses=[(200, 800)]) == {
        "thinking": 100, "idle": 300, "crew_paused": 400}
