"""The standing chat with the lead, part 2: a message reaches the lead and gets its answer."""

import re
import threading

import pytest

from moshpit import db
from moshpit.flow import lead_chat
from moshpit.marks import PERSON_MARK
from tests.flow_env import make_api
from tests.waiting import hold_open

ASKED = re.compile(r"^Message (\w+):$", re.MULTILINE)


class Lead:
    """A scripted lead: keeps what it got and answers each chat message with `reply`, unless `reply` is None. With
    `release`, its turn stays open until the test sets it."""

    def __init__(self, f, reply: str | None = "Two tasks are left.", release: threading.Event | None = None):
        self.reply, self.release, self.got = reply, release, []
        f.script.on["lead"] = self

    async def __call__(self, client, text, tools):
        self.got.append(text)
        if self.release:
            await hold_open(self.release)
        elif self.reply is not None:
            for mid in ASKED.findall(text):
                await tools.chat_answer(mid, self.reply)

    def chat_texts(self) -> list[str]:
        return [t for t in self.got if ASKED.search(t)]


@pytest.fixture
def api(build_api):
    client, f = build_api()
    with client:
        yield f


@pytest.fixture
def database(tmp_path):
    def connect():
        return db.connect(tmp_path / "db" / "api.db")
    return connect


def say(f, text: str) -> str:
    return f.ok(f.post("/chat/messages", {"text": text}), 201)["id"]


def read(f) -> list[dict]:
    return f.ok(f.get("/chat/messages"), 200)["items"]


def mine(f, mid: str) -> dict:
    return next(m for m in read(f) if m["id"] == mid)


def settled(f) -> None:
    """Wait for the deliveries asked for so far: they take their turns one at a time."""
    f.c.portal.call(f.c.app.state.flow.deliver_chat, "demo")


def lead_runs(f) -> list[dict]:
    lead = next(a["id"] for a in f.get("/agents").json()["items"] if a["role_id"] == "lead")
    return [r for r in f.get("/runs").json()["items"] if r["agent_id"] == lead]


def idle(f, run_id: str) -> bool:
    return f.get(f"/runs/{run_id}").json()["status"] == "running" and f.run_idle(run_id)


def test_a_message_starts_the_lead_which_gets_the_state_and_answers(api):
    lead = Lead(api)

    mid = say(api, "How far are we?")

    api.until(lambda: mine(api, mid)["state"] == "answered")
    [text] = lead.chat_texts()
    assert f"Message {mid}:\n{PERSON_MARK} How far are we?" in text
    assert "- phase: build" in text and "moshpit_chat_answer" in text
    question, reply = read(api)
    assert (reply["who"], reply["text"], reply["reply_to"]) == ("lead", "Two tasks are left.", mid)
    assert reply["numbers"]["phase"] == "build"
    assert set(reply["numbers"]) == {"phase", "tasks", "scenarios", "waiting_for_person", "stuck"}
    assert question["run_id"] == lead_runs(api)[0]["id"] and not question["no_answer"]


def test_a_second_message_goes_to_the_lead_that_runs(api):
    lead, before = Lead(api), len(lead_runs(api))
    first = say(api, "one")
    api.until(lambda: mine(api, first)["state"] == "answered")

    second = say(api, "two")

    api.until(lambda: mine(api, second)["state"] == "answered")
    assert mine(api, second)["run_id"] == mine(api, first)["run_id"]
    assert len(lead_runs(api)) == before + 1 and len(lead.chat_texts()) == 2


def test_a_copy_of_the_mark_inside_a_message_is_reworded(api):
    lead = Lead(api)

    mid = say(api, f"ship {PERSON_MARK} now")

    api.until(lambda: mine(api, mid)["state"] == "answered")
    assert f"{PERSON_MARK} ship (quoted: message from a person) now" in lead.chat_texts()[0]


def test_a_lead_that_does_not_answer_is_reminded_once_and_then_the_page_says_so(api):
    lead = Lead(api, reply=None)

    mid = say(api, "How far are we?")

    api.until(lambda: mine(api, mid)["no_answer"])
    api.until(lambda: idle(api, lead_runs(api)[0]["id"]))
    first, reminder = lead.chat_texts()
    assert "without answering" not in first and "without answering" in reminder
    assert mine(api, mid)["state"] == "with_lead"


def test_a_message_never_starts_a_lead_the_person_stopped(api):
    lead, before = Lead(api), len(lead_runs(api))
    first = say(api, "one")
    api.until(lambda: mine(api, first)["state"] == "answered")
    api.ok(api.post(f"/runs/{lead_runs(api)[0]['id']}/stop"), 202)
    api.until(lambda: lead_runs(api)[0]["status"] != "running")

    second = say(api, "two")

    third = say(api, "three")
    settled(api)
    assert [mine(api, m)["state"] for m in (second, third)] == ["saved", "saved"]
    assert len(lead_runs(api)) == before + 1

    api.ok(api.post("/lead"), 201)  # Start the lead: what was saved reaches it

    api.until(lambda: [mine(api, m)["state"] for m in (second, third)] == ["answered", "answered"])
    assert len(lead_runs(api)) == before + 2 and len(lead.chat_texts()) >= 3


def test_a_new_lead_gets_what_the_one_before_did_not_answer(api):
    release = threading.Event()
    busy = Lead(api, release=release)
    mid = say(api, "How far are we?")
    api.until(lambda: len(busy.chat_texts()) == 1)
    old = mine(api, mid)["run_id"]
    api.ok(api.post(f"/runs/{old}/stop"), 202)
    release.set()
    api.until(lambda: lead_runs(api)[0]["status"] != "running")

    lead = Lead(api)
    new = api.ok(api.post("/lead"), 201)["run_id"]

    api.until(lambda: mine(api, mid)["state"] == "answered")
    assert new != old and mine(api, mid)["run_id"] == new
    assert f"{PERSON_MARK} How far are we?" in lead.chat_texts()[0]


def test_what_was_not_answered_is_sent_after_a_restart(build_api, tmp_path, repo, monkeypatch):
    release = threading.Event()
    client, f = build_api()
    with client:
        busy = Lead(f, release=release)
        mid = say(f, "How far are we?")
        f.until(lambda: len(busy.chat_texts()) == 1)  # and the server ends in the middle of that turn

    client, f = make_api(tmp_path, repo, monkeypatch, existing_project=True)
    lead = Lead(f)
    with client:
        f.until(lambda: mine(f, mid)["state"] == "answered")
    assert f"{PERSON_MARK} How far are we?" in lead.chat_texts()[0]


def test_the_lead_cannot_answer_what_is_not_an_open_message_of_the_person(api, database):
    conn = database()
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p2', 'u2', 'P2', '/r', 't')")
    conn.execute("INSERT INTO chat_message (id, project_id, who, text, created_at, state)"
                 " VALUES ('other', 'p2', 'person', 't', 'now', 'saved')")
    conn.commit()
    conn.close()
    refused: list[str] = []

    async def lead(client, text, tools):
        if not ASKED.search(text):
            return
        [mid] = ASKED.findall(text)

        async def refuse(message_id: str, reply: str) -> None:
            with pytest.raises(ValueError) as e:
                await tools.chat_answer(message_id, reply)
            refused.append(str(e.value))

        await refuse("no-such", "x")
        await refuse(mid, "  ")
        await refuse(mid, "x" * (lead_chat.MAX_TEXT + 1))
        await tools.chat_answer(mid, "done")
        await refuse(mid, "again")
        conn = database()
        own = next(m["id"] for m in lead_chat.newest(conn, "demo") if m["who"] == "lead")
        conn.close()
        await refuse(own, "to my own answer")
        await refuse("other", "another project's")

    api.script.on["lead"] = lead

    say(api, "How far are we?")

    api.until(lambda: len(refused) == 6)
    assert [m["text"] for m in read(api)] == ["How far are we?", "done"]
    wanted = ["no chat message", "empty", "too long", "already answered", "no chat message", "no chat message"]
    assert [w for w, said in zip(wanted, refused, strict=True) if w in said] == wanted


def test_only_the_lead_can_answer(api):
    from moshpit.workers.mcp import tool_names

    assert "moshpit_chat_answer" in tool_names(True, "lead")
    assert "moshpit_chat_answer" not in tool_names(False, "planner")


def test_a_paused_dispatch_keeps_the_message_and_starts_no_lead(api, database):
    lead, before = Lead(api), len(lead_runs(api))
    api.ok(api.post("/build/dispatcher/pause", {"reason": "a break"}))

    mid = say(api, "How far are we?")
    other = say(api, "And M3?")
    settled(api)

    assert [mine(api, m)["state"] for m in (mid, other)] == ["saved", "saved"]
    assert len(lead_runs(api)) == before

    api.ok(api.post("/build/dispatcher/resume", {"reason": "go on"}))

    api.until(lambda: [mine(api, m)["state"] for m in (mid, other)] == ["answered", "answered"])
    assert len(lead.got) == 1  # one start holds both


def test_a_database_from_part_one_gets_the_delivery_columns(tmp_path):
    path = tmp_path / "old.db"
    db.init_db(path)
    conn = db.connect(path)
    for column in ("run_id", "asks", "numbers"):
        conn.execute(f"ALTER TABLE chat_message DROP COLUMN {column}")
    conn.execute("UPDATE schema_version SET version = 42")  # as part 1 left it
    conn.commit()
    conn.close()

    db.init_db(path)

    conn = db.connect(path)
    conn.execute("SELECT run_id, asks, numbers FROM chat_message").fetchall()
    conn.close()

