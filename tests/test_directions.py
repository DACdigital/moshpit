""""Where next?": the lead proposes directions for a project that came in with its code, and only the person keeps one."""

import pytest

from moshpit import built_store, db
from moshpit.flow import reading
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
    assert env.c.get(WHERE).json() == {"request": second, "wish": "", "answered": False, "directions": []}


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
