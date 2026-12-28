"""An accepted card: moshpit writes the brief and lets the planner write what the card lists, and nothing else."""

import threading

import pytest

from moshpit import stops
from moshpit.flow import discovery
from moshpit.flow.plan_scope import RUNNING
from moshpit.gates.errors import GateError
from tests.test_chat_card import api, conn, mid, put  # noqa: F401  (fixtures)
from tests.test_chat_change import _item, cut, new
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
