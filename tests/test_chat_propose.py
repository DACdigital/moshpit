"""The lead's tool that puts a card into the chat. `tests/test_chat_card.py` covers what a card may hold; here: the
lead can call it, its words for a refusal reach it, and nobody else can."""

import asyncio

import pytest

from moshpit.digest import lead_prompt
from moshpit.flow import plan
from moshpit.workers.mcp import build_tools
from tests.test_chat_change import PLAN, cut, new
from tests.test_lead_chat_delivery import ASKED, api, database, mine, read, say, stopped_lead  # noqa: F401  (fixtures)

WORDS = {"title": "Add an export", "why": "You asked for it.", "cost": "About 4 h", "risk": "None known"}


class Proposing:
    """A scripted lead: makes a card for the message it gets, then answers. `made` keeps what the tool said."""

    def __init__(self, f, **over):
        self.over, self.got, self.made = {**WORDS, "changes": [new(), cut()], "brief": {}, **over}, [], []
        f.script.on["lead"] = self

    async def __call__(self, client, text, tools):
        self.got.append(text)
        for mid in ASKED.findall(text):
            try:
                self.made.append(await tools.chat_propose(mid, **self.over))
            except Exception as e:  # noqa: BLE001 - as the tool: the agent reads why
                self.made.append(f"refused: {e}")
            await tools.chat_answer(mid, "Here is what I would change.")


@pytest.fixture
def conn(api, database):
    c = database()
    plan.write_plan(c, None, dict(c.execute("SELECT id, repo_path FROM project WHERE id = 'demo'").fetchone()), PLAN,
                    agent_id=None)
    c.commit()
    yield c
    c.close()


def cards(f) -> list[dict]:
    return [c for m in read(f) for c in m["cards"]]


def test_the_lead_puts_a_card_that_waits_for_the_person(api, conn):
    lead = Proposing(api)
    mid = say(api, "Add an export and drop the printing.")

    api.until(lambda: mine(api, mid)["state"] == "answered")

    [card] = cards(api)
    assert card["state"] == "open" and card["title"] == "Add an export"
    [a] = api.ok(api.get("/inbox"))["proposals"]
    assert (a["id"], a["mode"], a["status"]) == (card["id"], "human", "open")
    assert card["id"] in lead.made[0] and "person" in lead.made[0]
    assert "moshpit_chat_propose" in lead.got[0]
    assert card["id"] in lead_prompt(conn, "demo")  # a fresh lead knows of the open card


def test_the_lead_reads_why_a_card_was_refused(api, conn):
    lead = Proposing(api, changes=[cut("R-99")])
    mid = say(api, "Drop it.")

    api.until(lambda: mine(api, mid)["state"] == "answered")

    assert cards(api) == [] and "there is no item R-99" in lead.made[0]


def test_the_server_goes_on_while_a_card_is_made(api, database, conn):
    made: list[str] = []

    async def lead(client, text, tools):
        for mid in ASKED.findall(text):
            holder = database()
            holder.execute("BEGIN IMMEDIATE")  # the card has to wait for its turn to write
            call = asyncio.ensure_future(tools.chat_propose(mid, changes=[new()], brief={}, **WORDS))
            await asyncio.sleep(0)  # the call starts
            holder.close()  # only a server that goes on can do this
            made.append(await call)
            await tools.chat_answer(mid, "Here is what I would change.")

    api.script.on["lead"] = lead
    mid = say(api, "Add an export.")

    api.until(lambda: mine(api, mid)["state"] == "answered")

    assert made and made[0].startswith("ok.") and len(cards(api)) == 1


def test_only_the_lead_can_call_it(api, database):
    stopped_lead(database)  # nothing answers the message but the test
    mid = say(api, "Add an export.")
    refused: list[str] = []

    async def advisor(client, text, tools):
        with pytest.raises(PermissionError) as e:
            await tools.chat_propose(mid, changes=[new()], brief={}, **WORDS)
        refused.append(str(e.value))

    api.script.on["advisor"] = advisor

    api.ok(api.post("/advisor", {}), 201)

    api.until(lambda: refused)
    assert read(api)[0]["cards"] == []


def test_the_tool_asks_for_the_words_of_a_card_and_takes_changes_and_brief():
    tools = build_tools(object(), True, "lead")
    [tool] = [t for t in tools if t.name == "moshpit_chat_propose"]
    assert tool.input_schema["required"] == ["message_id", "title", "why", "cost", "risk"]
    assert {"changes", "brief"} <= set(tool.input_schema["properties"])


def test_the_tool_passes_on_what_the_lead_gave():
    got = []

    class Lead:
        async def chat_propose(self, *args):
            got.append(args)
            return "ok"

    [tool] = [t for t in build_tools(Lead(), True, "lead") if t.name == "moshpit_chat_propose"]
    asyncio.run(tool.handler({"message_id": "m1", **WORDS, "changes": [new()]}))
    assert got == [("m1", "Add an export", "You asked for it.", "About 4 h", "None known", [new()], {})]
