"""""Where next?": the lead proposes directions for a project that came in with its code, and only the person keeps one."""

import json

import pytest

from moshpit import built_store, db
from moshpit.flow import directions, reading
from moshpit.gates.errors import GateError
from tests.conftest import run_git
from tests.flow_env import PLAN
from tests.test_attach_routes import attach
from tests.test_attach_skip import attached, code, env, refused, skip  # noqa: F401  (fixtures)
from tests.test_built_routes import _rows
from tests.waiting import until

PID = "invoice-desk"
WHERE = f"/v1/projects/{PID}/directions"
FUTURE = f"/v1/projects/{PID}/roadmap/future"
EXPORT = {"name": "Export", "goal": "A person takes their data out.", "features": ["CSV file"]}


def three(*sources):
    return [{"name": f"Way {n}", "goal": "A person can do more.", "features": ["One thing"],
             "sources": list(sources or ["L-1"])} for n in (1, 2, 3)]


def lead(f, answers):
    """The lead answers each "Where next?" with `answers(request)`, a list per try. Returns what it was told."""
    seen = {"texts": [], "replies": []}

    async def script(client, text, tools):
        if "Where next?" not in text:
            return
        request = text.split('request "')[-1].split('"')[0]
        for found in answers(request):
            try:
                seen["replies"].append(await tools.directions_write(request, found))
            except ValueError as e:
                seen["replies"].append(f"refused: {e}")
        seen["texts"].append(text)
    f.script.on["lead"] = script
    return seen


@pytest.fixture(autouse=True)
def _on_moshpits_page(request):
    if "env" in request.fixturenames:
        request.getfixturevalue("env").c.headers["sec-fetch-site"] = "same-origin"


def skipped(f, code):  # noqa: F811
    attached(f, code)
    f.ok(skip(f), 201)


def read_not_signed(f, code):  # noqa: F811
    """A project whose reading made its rows, in Build, and that nobody has signed or skipped yet."""
    run_git(code, "branch", "-m", "master", "main")  # the branch of the template that `_rows` writes
    assert attach(f.c, code).status_code == 201
    database = f.c.app.state.db_path
    _rows(database, code)
    conn = db.connect(database)
    try:
        conn.execute("UPDATE project SET current_phase = 'build'")
        conn.commit()
    finally:
        conn.close()


def signed(f, code):  # noqa: F811
    read_not_signed(f, code)
    conn = db.connect(f.c.app.state.db_path)
    try:
        db.begin_write(conn)
        reading.new_reading(conn, PID, "a" * 40, 10, [("app", ["app.py"], "read")])
        conn.execute("UPDATE reading SET state = 'done'")
        built_store.add_line(conn, PID, "What it is", "A toy that prints.", "reader", "a" * 40)
        conn.commit()
    finally:
        conn.close()
    f.ok(f.c.post(f"/v1/attach/{PID}/built/sign", json={"version": 1}), 201)


def ask(f, **body):
    return f.c.post(WHERE, json=body)


def answered(f):
    return until(lambda: (v := f.c.get(WHERE).json())["answered"] and v, "the lead answered")


def milestones(f):
    return f.c.get(f"/v1/projects/{PID}/roadmap").json()["milestones"]


def test_suggestions_name_their_lines_and_make_no_milestone(env, code):  # noqa: F811
    signed(env, code)
    seen = lead(env, lambda _: [three()])
    env.ok(ask(env), 202)
    got = answered(env)
    assert [d["name"] for d in got["directions"]] == ["Way 1", "Way 2", "Way 3"]
    assert got["directions"][0]["sources"] == [{"id": "L-1", "text": "A toy that prints.", "by": "reader"}]
    assert "A toy that prints." in seen["texts"][0] and "3 to 6" in seen["texts"][0]
    assert milestones(env) == []


def test_a_wish_is_split_also_when_the_reading_was_skipped(env, code):  # noqa: F811
    skipped(env, code)
    seen = lead(env, lambda _: [[{"name": "Dark mode", "goal": "The page can be dark."}]])
    env.ok(ask(env, wish="  Add a dark mode  "), 202)
    got = answered(env)
    assert (got["wish"], [d["name"] for d in got["directions"]]) == ("Add a dark mode", ["Dark mode"])
    assert '"Add a dark mode"' in seen["texts"][0]


@pytest.mark.parametrize("found, why", [
    (three()[:2], "give 3 to 6"),
    (three() * 3, "give 3 to 6"),
    (three("L-9"), "no line 'L-9'"),
    ([{**d, "sources": []} for d in three()], "name the lines"),
    ([{**d, "name": "x" * 81} for d in three()], "0.name"),
], ids=["few", "many", "unknown-line", "no-source", "long-name"])
def test_a_bad_answer_is_refused_and_the_question_stays_open(env, code, found, why):  # noqa: F811
    signed(env, code)
    seen = lead(env, lambda _: [found, three()])
    env.ok(ask(env), 202)
    answered(env)
    assert seen["replies"][0].startswith("refused: ") and why in seen["replies"][0]
    assert seen["replies"][1] == "Saved 3 for the person to pick from."


def test_a_question_is_answered_once_and_an_old_one_not_at_all(env, code):  # noqa: F811
    signed(env, code)
    old = []

    def answers(request):
        old.append(request)
        return [three(), three()] if len(old) == 1 else [three()]
    seen = lead(env, answers)
    env.ok(ask(env), 202)
    first = answered(env)
    assert "answered already" in seen["replies"][1]

    async def late(client, text, tools):
        try:
            await tools.directions_write(first["request"], three())
        except ValueError as e:
            seen["replies"].append(str(e))
    env.script.on["lead"] = late
    second = env.ok(ask(env), 202)["request"]
    until(lambda: "newest question" in seen["replies"][-1], "the old request is refused")
    # the lead's turn for the second question ended without answering it: the wait ends as a failure, not for ever
    got = until(lambda: (v := env.c.get(WHERE).json())["failed"] and v, "the silent turn ends the wait")
    assert got["request"] == second and got["reason"] == "the lead wrote nothing back"


def test_only_the_lead_writes_directions(env, code):  # noqa: F811
    skipped(env, code)
    got = []

    async def planner(client, text, tools):
        try:
            await tools.directions_write("any", three())
        except PermissionError as e:
            got.append(str(e))
    env.script.on["planner"] = planner
    env.ok(env.c.post(f"/v1/projects/{PID}/planning/start", json={"note": "x"}), 201)
    until(lambda: got, "the planner is refused")
    assert "only the lead" in got[0]


def test_only_moshpits_own_page_asks(env, code):  # noqa: F811
    signed(env, code)
    refused(env.c.post(WHERE, json={}, headers={"sec-fetch-site": "cross-site"}), "FOREIGN_ORIGIN", 403)
    assert env.c.get(WHERE).json()["request"] is None


def test_suggestions_need_a_signed_page(env, code):  # noqa: F811
    skipped(env, code)
    refused(ask(env), "NOTHING_READ")


def test_before_the_signature_there_are_no_directions_and_no_milestone(env, code):  # noqa: F811
    read_not_signed(env, code)
    refused(ask(env, wish="x"), "NOT_ATTACHED")
    refused(env.c.post(FUTURE, json=EXPORT), "NO_PLAN")
    assert not (code / ".moshpit" / "roadmap.yaml").exists()


def test_a_project_that_did_not_come_in_with_code_gets_neither_directions_nor_a_milestone(tmp_path, build_api):
    client, f = build_api()
    with client:
        refused(f.c.post("/v1/projects/demo/directions", json={"wish": "x"}), "NOT_ATTACHED")
        refused(f.c.post("/v1/projects/demo/roadmap/future", json=EXPORT), "NO_PLAN")


@pytest.mark.parametrize("arrive", [skipped, signed])
def test_a_milestone_is_kept_before_there_is_a_plan_and_the_first_plan_leaves_it(env, code, arrive):  # noqa: F811
    arrive(env, code)
    mid = env.ok(env.c.post(FUTURE, json=EXPORT), 201)["id"]
    assert [(m["id"], m["name"]) for m in milestones(env)] == [(mid, "Export")]
    assert "Export" in (code / ".moshpit" / "roadmap.yaml").read_text()
    written = []

    async def planner(client, text, tools):
        try:
            first = {**PLAN["milestones"][0], "id": "M2"}  # M1 is the kept one's id: the planner is told to leave it
            written.append(await tools.plan_write({"milestones": [first]}))
        except Exception as e:
            written.append(f"refused: {e}")
    env.script.on["planner"] = planner
    env.ok(env.c.post(f"/v1/projects/{PID}/planning/start", json={"note": "Add two numbers"}), 201)
    until(lambda: written, "the first plan is written")
    assert not written[0].startswith("refused"), written[0]
    assert "Export" in [m["name"] for m in milestones(env)]
    assert "Export" in (code / ".moshpit" / "roadmap.yaml").read_text()


def test_the_first_planner_is_told_which_milestones_to_leave_out(env, code):  # noqa: F811
    skipped(env, code)
    mid = env.ok(env.c.post(FUTURE, json=EXPORT), 201)["id"]
    assert mid == "M1"
    told, written = [], []

    async def planner(client, text, tools):
        told.append(text)
        # a planner numbers from M1 and goes past an id only when it is told to leave it
        first = "M2" if f'id {mid} and name "Export"' in text else "M1"
        try:
            written.append(await tools.plan_write({"milestones": [{**PLAN["milestones"][0], "id": first}]}))
        except Exception as e:
            written.append(f"refused: {e}")
    env.script.on["planner"] = planner
    env.ok(env.c.post(f"/v1/projects/{PID}/planning/start", json={"note": "Add two numbers"}), 201)
    until(lambda: written, "the first plan is written")
    assert not written[0].startswith("refused"), written[0]
    assert "leave them out" in told[0]
    assert sorted(m["id"] for m in milestones(env)) == ["M1", "M2"]


# --- a wait with an end: the lead's run is seen ending without an answer, and a refusal is stored and said ---

def quiet(env, monkeypatch):
    """The question is not handed to a lead: these tests seed the rows `view` reads, so nothing races them."""
    monkeypatch.setattr(env.c.app.state.flow, "ask_lead_where_next", lambda pid, message, request: None)


def seed_run(env, run_id, status, exit_reason=None, error=None):
    """A lead run row, so the view can see how a handed run ended: its status, and its last error event."""
    conn = db.connect(env.c.app.state.db_path)
    try:
        db.begin_write(conn)
        conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, exit_reason, started_at,"
                     " created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (PID, run_id, run_id, "lead", "plan", status, exit_reason,
                      "2026-12-30T00:00:00+00:00", "2026-12-30T00:00:00+00:00"))
        if error:
            conn.execute("INSERT INTO run_event (project_id, run_id, seq, uid, ts, kind, payload, created_at)"
                         " VALUES (?,?,?,?,?,?,?,?)",
                         (PID, run_id, 1, f"{run_id}-e1", "2026-12-30T00:00:01+00:00", "error",
                          json.dumps({"message": error}), "2026-12-30T00:00:01+00:00"))
        conn.commit()
    finally:
        conn.close()


def handed_row(env, request, run_id):
    conn = db.connect(env.c.app.state.db_path)
    try:
        directions.handed(conn, PID, request, run_id)
    finally:
        conn.close()


def refusal_row(env, request, reason):
    conn = db.connect(env.c.app.state.db_path)
    try:
        directions.failed(conn, PID, request, reason)
    finally:
        conn.close()


def failed_rows(env):
    """The stored failure rows of the project, oldest first."""
    conn = db.connect(env.c.app.state.db_path)
    try:
        return [r["object_id"] for r in conn.execute(
            "SELECT object_id FROM audit_event WHERE project_id = ? AND action = ? ORDER BY id",
            (PID, directions.FAILED))]
    finally:
        conn.close()


def silent_turn(env, run_id):
    """The lead's turn of `run_id` ended without writing, as the manager reports it to the flow."""
    conn = db.connect(env.c.app.state.db_path)
    try:
        directions.turn_silent(conn, PID, run_id)
    finally:
        conn.close()


def test_a_handed_run_that_failed_ends_the_wait_with_why(env, code, monkeypatch):  # noqa: F811
    signed(env, code)
    quiet(env, monkeypatch)
    request = env.ok(ask(env), 202)["request"]
    seed_run(env, "R1", "failed", exit_reason="auth")
    handed_row(env, request, "R1")
    got = env.c.get(WHERE).json()
    assert (got["answered"], got["failed"], got["reason"]) == (False, True, "the seat login failed")


def test_a_run_that_ends_silent_is_a_failure_not_a_wait(env, code, monkeypatch):  # noqa: F811
    signed(env, code)
    quiet(env, monkeypatch)
    request = env.ok(ask(env), 202)["request"]
    seed_run(env, "R2", "finished")
    handed_row(env, request, "R2")
    got = env.c.get(WHERE).json()
    assert (got["failed"], got["reason"]) == (True, "the lead wrote nothing back")


def test_a_run_still_running_keeps_the_page_waiting(env, code, monkeypatch):  # noqa: F811
    signed(env, code)
    quiet(env, monkeypatch)
    request = env.ok(ask(env), 202)["request"]
    seed_run(env, "R3", "running")
    handed_row(env, request, "R3")
    got = env.c.get(WHERE).json()
    assert (got["answered"], got["failed"]) == (False, False)


def test_the_runs_last_error_word_is_the_reason(env, code, monkeypatch):  # noqa: F811
    signed(env, code)
    quiet(env, monkeypatch)
    request = env.ok(ask(env), 202)["request"]
    seed_run(env, "R4", "failed", exit_reason="auth", error="the seat login expired for good")
    handed_row(env, request, "R4")
    assert env.c.get(WHERE).json()["reason"] == "the seat login expired for good"


def test_a_stored_refusal_is_said_after_a_reload(env, code, monkeypatch):  # noqa: F811
    signed(env, code)
    quiet(env, monkeypatch)
    request = env.ok(ask(env), 202)["request"]
    refusal_row(env, request, "the lead run\ndid not  start")  # one line, cleaned, whatever it was stored as
    first, second = env.c.get(WHERE).json(), env.c.get(WHERE).json()  # a reload reads the stored row again
    assert first == second
    assert (first["failed"], first["reason"]) == (True, "the lead run did not start")


def test_an_answer_wins_over_a_failure_row(env, code):  # noqa: F811
    signed(env, code)
    lead(env, lambda _: [three()])
    env.ok(ask(env), 202)
    got = answered(env)
    refusal_row(env, got["request"], "the run ended after the answer landed")
    got = env.c.get(WHERE).json()
    assert (got["answered"], got["failed"]) == (True, False)


def test_a_refused_start_stops_the_wait_and_says_why(env, code, monkeypatch):  # noqa: F811
    signed(env, code)

    async def refused_lead(pid, text, *, due=None, on_take=None):
        raise GateError(409, "LEAD_FAILED", "the lead run did not start")

    monkeypatch.setattr(env.c.app.state.flow, "_ask_lead", refused_lead)
    env.ok(ask(env), 202)
    got = until(lambda: (v := env.c.get(WHERE).json())["failed"] and v, "the refusal is stored")
    assert got["reason"] == "the lead run did not start"


def test_a_lead_that_never_takes_the_message_stops_the_wait(env, code, monkeypatch):  # noqa: F811
    signed(env, code)

    async def gave_up(pid, text, *, due=None, on_take=None):
        return True  # _ask_lead gives up: no lead ever took the question

    monkeypatch.setattr(env.c.app.state.flow, "_ask_lead", gave_up)
    env.ok(ask(env), 202)
    got = until(lambda: (v := env.c.get(WHERE).json())["failed"] and v, "the giving-up is stored")
    assert got["reason"] == "the lead did not take the message"


def test_anything_else_on_the_way_is_stored_cleaned(env, code, monkeypatch):  # noqa: F811
    signed(env, code)

    async def boom(pid, text, *, due=None, on_take=None):
        raise RuntimeError("the seat could not start at /home/marek/where/next/db.sqlite")

    monkeypatch.setattr(env.c.app.state.flow, "_ask_lead", boom)
    env.ok(ask(env), 202)
    got = until(lambda: (v := env.c.get(WHERE).json())["failed"] and v, "the failure is stored")
    assert "the seat could not start" in got["reason"] and "/home" not in got["reason"]


def test_a_handed_run_that_ends_silent_ends_the_wait(env, code, monkeypatch):  # noqa: F811
    signed(env, code)
    seed_run(env, "R10", "finished")  # the run the wrapper below hands to ends without writing

    async def takes(pid, text, *, due=None, on_take=None):
        on_take("R10")
        return False

    monkeypatch.setattr(env.c.app.state.flow, "_ask_lead", takes)
    env.ok(ask(env), 202)
    got = until(lambda: (v := env.c.get(WHERE).json())["failed"] and v, "the silent run ends the wait")
    assert got["reason"] == "the lead wrote nothing back"


# --- a turn with an end: a lead run is a live session, so its turn, not its run, ends a silent wait ---

def test_a_turn_that_writes_nothing_ends_the_wait_while_the_run_lives(env, code, monkeypatch):  # noqa: F811
    """The lead's run stays alive after its turn: a session waits for the next message. The failure is stored when
    the turn ends, so the page stops waiting and says so, also after a reload."""
    signed(env, code)
    quiet(env, monkeypatch)
    request = env.ok(ask(env), 202)["request"]
    seed_run(env, "R20", "running")
    handed_row(env, request, "R20")
    silent_turn(env, "R20")
    got = env.c.get(WHERE).json()
    assert (got["failed"], got["reason"]) == (True, "the lead wrote nothing back")


def test_a_turn_after_an_answer_stores_no_failure(env, code):  # noqa: F811
    signed(env, code)
    lead(env, lambda _: [three()])
    env.ok(ask(env), 202)
    answered(env)
    silent_turn(env, "R21")  # the turn that answered it ends: nothing failed
    got = env.c.get(WHERE).json()
    assert (got["answered"], got["failed"]) == (True, False)
    assert failed_rows(env) == []


def test_a_turn_of_another_run_keeps_the_page_waiting(env, code, monkeypatch):  # noqa: F811
    signed(env, code)
    quiet(env, monkeypatch)
    request = env.ok(ask(env), 202)["request"]
    seed_run(env, "R22", "running")
    handed_row(env, request, "R22")
    silent_turn(env, "R23")  # a different run ended its turn; the question is R22's
    got = env.c.get(WHERE).json()
    assert (got["failed"], got["reason"]) == (False, "")


def test_the_silence_is_stored_once_per_question(env, code, monkeypatch):  # noqa: F811
    signed(env, code)
    quiet(env, monkeypatch)
    request = env.ok(ask(env), 202)["request"]
    handed_row(env, request, "R24")
    silent_turn(env, "R24")
    silent_turn(env, "R24")  # the hook may run twice for one turn: the row is stored once
    assert failed_rows(env) == [request]


def test_a_turn_before_any_question_stores_nothing(env, code):  # noqa: F811
    signed(env, code)
    silent_turn(env, "R25")
    assert failed_rows(env) == []
    assert env.c.get(WHERE).json()["request"] is None


def test_the_turn_end_hook_ends_the_wait(env, code, monkeypatch):  # noqa: F811
    signed(env, code)
    quiet(env, monkeypatch)
    request = env.ok(ask(env), 202)["request"]
    seed_run(env, "R26", "running")  # the lead's session stays alive: the turn ends, the run does not close
    handed_row(env, request, "R26")
    env.c.app.state.flow.on_lead_turn_end(PID, "R26", 1, set())  # what the manager calls when the turn ends
    got = until(lambda: (v := env.c.get(WHERE).json())["failed"] and v, "the hook ends the wait")
    assert got["reason"] == "the lead wrote nothing back"


def test_a_turn_before_the_question_is_handed_keeps_the_page_waiting(env, code, monkeypatch):  # noqa: F811
    signed(env, code)
    quiet(env, monkeypatch)
    env.ok(ask(env), 202)  # asked, but no lead has taken it yet
    silent_turn(env, "R27")  # some turn ends: the question has no run yet, so nothing fails
    got = env.c.get(WHERE).json()
    assert (got["failed"], got["reason"]) == (False, "")
    assert failed_rows(env) == []


def test_a_turn_of_a_run_holding_an_older_question_keeps_the_wait(env, code, monkeypatch):  # noqa: F811
    signed(env, code)
    quiet(env, monkeypatch)
    first = env.ok(ask(env), 202)["request"]
    handed_row(env, first, "R28")
    second = env.ok(ask(env), 202)["request"]  # a newer question; R28 still holds the older one
    silent_turn(env, "R28")  # the older run's turn ends: the newest question is not its to fail
    got = env.c.get(WHERE).json()
    assert (got["request"], got["failed"], got["reason"]) == (second, False, "")


def test_a_handed_run_whose_row_is_gone_counts_as_over(env, code, monkeypatch):  # noqa: F811
    signed(env, code)
    quiet(env, monkeypatch)
    request = env.ok(ask(env), 202)["request"]
    handed_row(env, request, "R29")  # no run row: the run is gone, which counts as over
    got = env.c.get(WHERE).json()
    assert (got["failed"], got["reason"]) == (True, "the lead wrote nothing back")


def test_a_stored_reason_stays_one_short_line(env, code, monkeypatch):  # noqa: F811
    signed(env, code)
    quiet(env, monkeypatch)
    request = env.ok(ask(env), 202)["request"]
    refusal_row(env, request, "  the lead  ran\ninto  " + "trouble " * 60)
    reason = env.c.get(WHERE).json()["reason"]
    assert len(reason) <= 200 and "\n" not in reason and "  " not in reason
