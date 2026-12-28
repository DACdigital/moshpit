"""An accepted card: moshpit writes the brief and lets the planner write what the card lists, and nothing else."""

import asyncio
import json
import threading

import pytest

from moshpit import stops
from moshpit.flow import chat_apply, discovery, replan
from moshpit.flow.plan_scope import RUNNING
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.runs.manager import HANDOFF_PROMPT
from tests.fakes import init_msg, result_msg
from tests.run_env import Env
from tests.test_chat_card import api, conn, mid, put  # noqa: F401  (fixtures)
from tests.test_chat_change import _item, changed, cut, new
from tests.waiting import hold_open

EXPORT = _item("R-20", "Export")


def added(*items, milestone="M2", name="Sharing") -> dict:
    return {"milestones": [{"id": milestone, "name": name, "items": list(items)}]}


class Planner:
    """A scripted planner: cancels `cancel`, writes `doc` and says done. A refusal is kept in `refused`."""

    def __init__(self, f, doc: dict | None, cancel: tuple[str, ...] = (), release: threading.Event | None = None):
        self.doc, self.cancel, self.release = doc, cancel, release
        self.prompts: list[str] = []
        self.refused: list[str] = []
        f.script.on["planner"] = self

    async def __call__(self, client, text, tools):
        if "accepted card" not in text:
            return
        self.prompts.append(text)
        if self.release:
            await hold_open(self.release)
        for tid in self.cancel:
            await self._try(tools.task_cancel(tid, "cut by the card"))
        if self.doc:
            await self._try(tools.plan_write(self.doc))
        await tools.done("replanned", [])

    async def _try(self, call):
        try:
            await call
        except (GateError, ValueError) as e:
            self.refused.append(str(e))


def items(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT id FROM roadmap_item WHERE project_id = 'demo'")}


def outcome(conn, aid: str) -> str | None:
    r = conn.execute("SELECT action FROM audit_event WHERE project_id = 'demo' AND object_id = ? AND action IN"
                     " ('applied proposal', 'card not applied') ORDER BY id DESC LIMIT 1", (aid,)).fetchone()
    return r and r[0]


def accept(api, conn, a: dict) -> str:
    api.ok(api.decide(a["id"]))
    api.until(lambda: outcome(conn, a["id"]), "the card was not finished")
    return outcome(conn, a["id"])


def task_of(conn, item: str) -> str:
    return conn.execute("SELECT id FROM task WHERE project_id = 'demo' AND item_id = ? ORDER BY rowid", (item,)).fetchone()[0]


def scope_text(api) -> str:
    return discovery.read_sections(api.repo, "brief")["scope"]


def test_a_card_with_only_brief_texts_needs_no_planner(api, conn, put):
    planner = Planner(api, None)
    a = put(brief={"scope": "Lists can be exported."}, changes_override=[])

    assert accept(api, conn, a) == "applied proposal"
    assert scope_text(api) == "Lists can be exported." and planner.prompts == []


def test_the_planner_writes_what_the_card_adds_and_the_rest_stays(api, conn, put):
    before = items(conn)
    planner = Planner(api, added(EXPORT))
    a = put(new(), brief={"scope": "Lists can be exported."})

    assert accept(api, conn, a) == "applied proposal"

    assert items(conn) == before | {"R-20"} and planner.refused == []
    assert "Export as CSV" in planner.prompts[0] and scope_text(api) == "Lists can be exported."


@pytest.mark.parametrize("doc", [added(_item("R-20", "Export"), milestone="M3", name="Extras"),
                                 added(_item("R-6", "Sign in another way"))], ids=["other milestone", "other item"])
def test_the_planner_cannot_write_outside_the_card(api, conn, put, doc):
    before = items(conn)
    planner = Planner(api, doc)
    a = put(new())

    assert accept(api, conn, a) == "card not applied"

    assert items(conn) == before and "outside what was accepted" in planner.refused[0]


def test_a_cut_cancels_and_removes_what_the_card_names_only(api, conn, put):
    other = task_of(conn, "R-6")
    planner = Planner(api, {"milestones": [], "remove": ["R-9"]}, cancel=(other, task_of(conn, "R-9")))
    a = put(cut("R-9"))

    assert accept(api, conn, a) == "applied proposal"

    assert "R-9" not in items(conn) and "R-6" in items(conn)
    assert len(planner.refused) == 1 and "outside what was accepted" in planner.refused[0]


def test_a_planner_that_leaves_a_cut_item_has_not_applied_the_card(api, conn, put):
    Planner(api, added(EXPORT))
    a = put(cut("R-9"), new())

    assert accept(api, conn, a) == "card not applied"


def test_a_planner_that_ends_without_a_write_has_not_applied_the_card(api, conn, put):
    planner = Planner(api, None)
    a = put(new())

    assert accept(api, conn, a) == "card not applied"
    assert len(planner.prompts) == 1  # one try: a planner costs money


@pytest.mark.parametrize("status", RUNNING)
def test_work_that_started_under_the_card_stops_it(api, conn, put, status):
    planner = Planner(api, added(EXPORT))
    a = put(cut("R-9"), brief={"scope": "No printing."})
    conn.execute("UPDATE task SET status = ? WHERE project_id = 'demo' AND item_id = 'R-9'", (status,))
    conn.commit()
    was = scope_text(api)

    assert accept(api, conn, a) == "card not applied"
    assert planner.prompts == [] and scope_text(api) == was


def test_a_brief_that_changed_under_the_card_is_not_written_over(api, conn, put):
    a = put(brief={"scope": "Lists can be exported."}, changes_override=[])
    project = dict(conn.execute("SELECT id, repo_path FROM project WHERE id = 'demo'").fetchone())
    discovery.update_section(conn, None, {**project, "name": "Demo"}, "scope", "Written by hand.", None,
                             actor_type="human", actor_id="t")

    assert accept(api, conn, a) == "card not applied"
    assert scope_text(api) == "Written by hand."


def test_a_card_that_could_not_be_applied_reaches_the_lead(api, conn, put):
    got: list[str] = []

    async def lead(client, text, tools):
        got.append(text)
    api.script.on["lead"] = lead
    stops.lift(conn, "demo")
    conn.commit()
    Planner(api, None)
    a = put(new())

    accept(api, conn, a)

    api.until(lambda: any("could not be applied" in t and a["id"] in t for t in got))


def test_a_second_card_waits_for_the_planner_of_the_first(api, conn, put):
    release = threading.Event()
    planner = Planner(api, added(EXPORT), release=release)
    first = put(new())
    second_message = api.ok(api.post("/chat/messages", {"text": "Say that lists can be exported."}), 201)["id"]
    second = put(brief={"scope": "Lists can be exported."}, changes_override=[], message_id=second_message)
    api.ok(api.decide(first["id"]))
    api.until(lambda: planner.prompts)
    api.ok(api.decide(second["id"]))

    assert outcome(conn, second["id"]) is None
    release.set()
    api.until(lambda: outcome(conn, second["id"]) == "applied proposal")
    assert outcome(conn, first["id"]) == "applied proposal"


def test_a_planner_that_cannot_start_now_starts_later(api, conn, put):
    planner = Planner(api, added(EXPORT))
    a = put(new())
    api.ok(api.post("/build/dispatcher/pause", {"reason": "a break"}), 200)
    api.ok(api.decide(a["id"]))
    api.until(lambda: conn.execute("SELECT 1 FROM held_step WHERE step = 'apply_cards'").fetchone())
    assert planner.prompts == [] and outcome(conn, a["id"]) is None
    assert rows(conn, a["id"], "replan not started") == 1

    api.ok(api.post("/build/dispatcher/resume", {"reason": "go on"}), 200)

    api.until(lambda: outcome(conn, a["id"]) == "applied proposal")


def test_a_finished_card_is_not_applied_again(api, conn, put):
    planner = Planner(api, added(EXPORT))
    a = put(new())
    accept(api, conn, a)

    api.c.portal.call(api.c.app.state.flow.apply_cards, "demo")

    ends = conn.execute("SELECT COUNT(*) FROM audit_event WHERE object_id = ? AND action IN"
                        " ('applied proposal', 'card not applied')", (a["id"],)).fetchone()[0]
    assert ends == 1 and len(planner.prompts) == 1


def test_a_card_waits_for_a_planner_that_someone_else_started(api, conn, put):
    release = threading.Event()
    started: list[str] = []
    card_planner = Planner(api, added(EXPORT))

    async def planner(client, text, tools):
        if "accepted card" in text:
            return await card_planner(client, text, tools)
        started.append(text)
        await hold_open(release)
        await tools.done("planned", [])
    api.script.on["planner"] = planner
    a = put(new())
    api.ok(api.post("/planning/start"), 201)
    api.until(lambda: started)

    api.ok(api.decide(a["id"]))
    api.c.portal.call(api.c.app.state.flow.apply_cards, "demo")

    assert card_planner.prompts == [] and outcome(conn, a["id"]) is None
    release.set()
    api.until(lambda: outcome(conn, a["id"]) == "applied proposal")


def manager(api):
    return api.c.app.state.flow.get_mgr()


def planner_run(api) -> str:
    [rid] = [run for (_, run), live in manager(api).live.items() if live.role_id == "planner"]
    return rid


def handing_over(api, then) -> list[str]:
    """The card's first planner session hands over at once; `then(tools)` is what the next session does."""
    prompts: list[str] = []

    async def planner(client, text, tools):
        if "accepted card" not in text:
            return
        prompts.append(text)
        if len(prompts) == 1:
            await manager(api).request_handoff("demo", planner_run(api))
            await tools.handoff("goal: apply the card. done: nothing. next: write the plan.")
            return
        await then(tools)
        await tools.done("replanned", [])
    api.script.on["planner"] = planner
    return prompts


def approve_quietly(api, conn, a: dict) -> None:
    """The approval is stored, but nothing is started for it: as when the server ends right after it."""
    approvals.decide(conn, api.c.app.state.flow.bus, "demo", a["id"], "approve", decider_kind="human", decider_id="t")
    conn.commit()


def reason(conn, aid: str) -> str:
    return conn.execute("SELECT json_extract(detail, '$.reason') FROM audit_event WHERE object_id = ? AND action ="
                        " 'card not applied'", (aid,)).fetchone()[0]


def rows(conn, aid: str, action: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM audit_event WHERE object_id = ? AND action = ?", (aid, action)).fetchone()[0]


async def attempt(refused: list[str], call) -> None:
    try:
        await call
    except (GateError, ValueError) as e:
        refused.append(str(e))


def test_the_next_session_of_a_card_planner_keeps_the_limit_and_the_card_waits_for_it(api, conn, put):
    before, release, refused = items(conn), threading.Event(), []
    outside = added(_item("R-30", "Outside"), milestone="M9", name="Secret")

    async def then(tools):
        await attempt(refused, tools.plan_write(outside))
        await hold_open(release)
        await tools.plan_write(added(EXPORT))
    prompts = handing_over(api, then)
    a = put(new())
    api.ok(api.decide(a["id"]))
    api.until(lambda: refused)

    api.c.portal.call(api.c.app.state.flow.apply_cards, "demo")
    assert outcome(conn, a["id"]) is None  # the first session has ended, the card has not
    release.set()
    api.until(lambda: outcome(conn, a["id"]) == "applied proposal")

    assert "outside what was accepted" in refused[0] and items(conn) == before | {"R-20"} and len(prompts) == 2


def test_a_resumed_planner_of_a_finished_card_writes_nothing(api, conn, put):
    before, refused = items(conn), []
    ran: list[str] = []

    async def planner(client, text, tools):
        if "accepted card" in text:
            ran.append(planner_run(api))
        else:  # the resumed session
            await attempt(refused, tools.plan_write(added(EXPORT)))
        await tools.done("replanned", [])
    api.script.on["planner"] = planner
    a = put(new())
    assert accept(api, conn, a) == "card not applied"
    api.until(lambda: not manager(api).live)

    api.c.portal.call(lambda: manager(api).resume_run("demo", ran[0], manual=True))
    api.until(lambda: refused)

    assert "finished" in refused[0] and items(conn) == before


def test_a_changed_item_is_not_removed_and_its_task_is_not_cancelled(api, conn, put):
    task = task_of(conn, "R-9")
    planner = Planner(api, {"milestones": [], "remove": ["R-9"]}, cancel=(task,))
    a = put(changed("R-9"))

    assert accept(api, conn, a) == "card not applied"

    assert "R-9" in items(conn) and len(planner.refused) == 2
    assert conn.execute("SELECT status FROM task WHERE id = ?", (task,)).fetchone()[0] != "cancelled"


def test_a_changed_item_is_not_moved(api, conn, put):
    planner = Planner(api, added(_item("R-9", "Print"), EXPORT))
    a = put(changed("R-9"), new())

    assert accept(api, conn, a) == "card not applied"

    assert "moves nothing" in planner.refused[0]


LINK = _item("R-7", "Link with a password", "Send", "Open")


@pytest.mark.parametrize("lines, doc, said", [
    ([new()], {"milestones": [], "remove": []}, "added 0 of 1 item(s) to M2"),
    ([new(), new(title="Export as PDF")], added(EXPORT), "added 1 of 2 item(s) to M2"),
    ([changed()], added(_item("R-7", "Link", "Send", "Open")), "did not change R-7")],
    ids=["nothing new", "one of two", "unchanged"])
def test_a_card_is_applied_only_when_every_line_is_in_the_plan(api, conn, put, lines, doc, said):
    Planner(api, doc)
    a = put(*lines)

    assert accept(api, conn, a) == "card not applied"

    assert said in reason(conn, a["id"])


def test_a_changed_item_applies_the_card(api, conn, put):
    planner = Planner(api, added(LINK))
    a = put(changed())

    assert accept(api, conn, a) == "applied proposal", planner.refused


@pytest.mark.parametrize("broken, said", [
    ("UPDATE agent SET def_status = 'retired' WHERE role_id = 'planner'", "no active agent"),
    ("UPDATE agent SET model = 'local:nowhere/none' WHERE role_id = 'planner'", "nowhere")],
    ids=["no planner", "the start is refused"])
def test_a_planner_that_cannot_start_at_all_ends_the_card_once(api, conn, put, broken, said):
    a = put(new(), brief={"scope": "Lists can be exported."})
    conn.execute(broken)
    conn.commit()
    was = scope_text(api)

    assert accept(api, conn, a) == "card not applied"
    api.c.portal.call(api.c.app.state.flow.apply_cards, "demo")

    assert said in reason(conn, a["id"]) and rows(conn, a["id"], "card not applied") == 1
    assert rows(conn, a["id"], "applied brief changes") == 0 and scope_text(api) == was


def test_the_brief_is_not_written_when_the_planner_part_fails(api, conn, put):
    Planner(api, None)
    a = put(new(), brief={"scope": "Lists can be exported."})
    was = scope_text(api)

    assert accept(api, conn, a) == "card not applied"

    assert scope_text(api) == was and "the brief was not changed" in reason(conn, a["id"])


def test_a_brief_written_by_hand_while_the_planner_works_is_reported(api, conn, put):
    release = threading.Event()
    planner = Planner(api, added(EXPORT), release=release)
    a = put(new(), brief={"scope": "Lists can be exported."})
    api.ok(api.decide(a["id"]))
    api.until(lambda: planner.prompts)
    project = dict(conn.execute("SELECT id, repo_path FROM project WHERE id = 'demo'").fetchone())
    discovery.update_section(conn, None, {**project, "name": "Demo"}, "scope", "Written by hand.", None,
                             actor_type="human", actor_id="t")

    release.set()
    api.until(lambda: outcome(conn, a["id"]) == "card not applied")

    assert "the plan was changed, but the brief texts were not" in reason(conn, a["id"])
    assert scope_text(api) == "Written by hand."


def test_two_applies_at_once_give_one_planner(api, conn, put):
    planner = Planner(api, added(EXPORT))
    a = put(new())
    approve_quietly(api, conn, a)
    flow = api.c.app.state.flow

    async def both():
        await asyncio.gather(flow.apply_cards("demo"), flow.apply_cards("demo"))
    api.c.portal.call(both)

    api.until(lambda: outcome(conn, a["id"]) == "applied proposal")
    assert len(planner.prompts) == 1 and rows(conn, a["id"], "replan run") == 1


def test_an_accepted_card_is_applied_after_a_restart(api, conn, put):
    Planner(api, added(EXPORT))
    a = put(new())
    approve_quietly(api, conn, a)
    assert outcome(conn, a["id"]) is None

    api.c.portal.call(api.c.app.state.flow.start_queue_at_boot)

    api.until(lambda: outcome(conn, a["id"]) == "applied proposal")


@pytest.mark.parametrize("coming, at_work", [({}, False), ({"A-02.1": None}, True), ({"A-02.2": "A-02.1"}, True),
                                             ({"A-07.1": None}, False)],
                         ids=["ended", "handing over", "next one queued", "another run"])
def test_a_run_is_at_work_while_one_that_goes_on_from_it_is_to_come(conn, coming, at_work):
    assert replan.alive(conn, "demo", "A-02.1", coming) is at_work


def test_only_the_card_planner_cancels_tasks_while_it_works(api, conn, put):
    release = threading.Event()
    planner = Planner(api, {"milestones": [], "remove": ["R-9"]}, release=release)
    task = task_of(conn, "R-9")
    a = put(cut("R-9"))
    api.ok(api.decide(a["id"]))
    api.until(lambda: planner.prompts)

    with pytest.raises(GateError) as e:
        api.c.portal.call(api.c.app.state.flow.task_cancel, "demo", "A-99", task, "cut")
    release.set()

    assert e.value.code == "OUT_OF_SCOPE"


@pytest.mark.parametrize("doc", [{}, {"milestones": "M2"}, {"milestones": [None]}, {"milestones": [{"items": 3}]},
                                 {"milestones": [{"items": [None]}]}, {"remove": "R-9"}])
def test_a_plan_of_another_shape_is_left_to_the_plan_check(conn, doc):
    chat_apply.refuse_beyond(conn, "demo", {"changes": []}, doc)


def test_no_planner_starts_for_a_card_whose_brief_text_changed(api, conn, put):
    planner = Planner(api, added(EXPORT))
    a = put(new(), brief={"scope": "Lists can be exported."})
    project = dict(conn.execute("SELECT id, repo_path FROM project WHERE id = 'demo'").fetchone())
    discovery.update_section(conn, None, {**project, "name": "Demo"}, "scope", "Written by hand.", None,
                             actor_type="human", actor_id="t")

    assert accept(api, conn, a) == "card not applied"

    assert planner.prompts == [] and "changed since it was read" in reason(conn, a["id"])


def test_a_brief_that_cannot_be_read_ends_the_card_before_a_planner(api, conn, put):
    planner = Planner(api, added(EXPORT))
    a = put(new(), brief={"scope": "Lists can be exported."})
    discovery.ddir(api.repo).joinpath("brief.md").write_bytes(b"\xff\xfe not text")

    assert accept(api, conn, a) == "card not applied"

    assert planner.prompts == [] and "cannot be read" in reason(conn, a["id"])


@pytest.fixture
def runs(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    yield env
    env.close()


def no_free_seat(env) -> None:
    env.conn.execute("UPDATE project SET max_parallel_agents = 0 WHERE id = 'demo'")
    env.conn.commit()


@pytest.mark.parametrize("go_on", ["handoff", "resume"])
def test_the_manager_links_a_queued_next_run_to_the_one_before(runs, go_on):
    release = asyncio.Event()

    async def worker(client, text):
        yield init_msg()
        if text == HANDOFF_PROMPT:
            await client.options.mcp_servers["moshpit"]["tools"].handoff("goal: x. done: y. next: z.")
        else:
            await release.wait()
            if go_on == "resume":
                await client.options.mcp_servers["moshpit"]["tools"].done("done", [])
        yield result_msg()
    runs.sdk.behavior = worker
    task = runs.task()

    async def go():
        await runs.mgr.start_run("demo", "A-05", task)
        await runs.until(lambda: runs.sdk.clients and runs.client(0).prompts)
        if go_on == "handoff":
            no_free_seat(runs)
            await runs.mgr.request_handoff("demo", "A-05.1")
            release.set()
        else:
            release.set()
            await runs.until(lambda: runs.run("A-05.1")["status"] != "running" and not runs.mgr.live)
            no_free_seat(runs)
            await runs.mgr.resume_run("demo", "A-05.1", manual=True)
        await runs.until(lambda: runs.mgr.queue and not runs.mgr.live)
        return runs.mgr.coming("demo")

    assert asyncio.run(go()) == {"A-05.2": "A-05.1"}


def test_the_manager_still_counts_a_run_that_is_handing_over(runs):
    runs.sdk.contexts[:] = [{"totalTokens": 800, "maxTokens": 1000, "percentage": 80.0}]
    runs.conn.execute("UPDATE agent SET setup = ? WHERE id = 'A-05'",
                      (json.dumps({"context": {"max_sessions_per_task": 1}}),))
    runs.conn.commit()

    async def worker(client, text):
        yield init_msg()
        if text == HANDOFF_PROMPT:
            await client.options.mcp_servers["moshpit"]["tools"].handoff("goal: x. done: y. next: z.")
        yield result_msg()
    runs.sdk.behavior = worker
    task = runs.task()

    async def go():
        runs.gate.hold = asyncio.Event()  # the gate that too many sessions raise waits, so the handoff does too
        await runs.mgr.start_run("demo", "A-05", task)
        await runs.until(lambda: runs.gate.calls)
        during = runs.mgr.coming("demo")
        assert runs.run("A-05.1")["status"] != "running"
        runs.gate.hold.set()
        await runs.until(lambda: not runs.mgr.coming("demo"))
        return during

    assert asyncio.run(go()) == {"A-05.1": None}
