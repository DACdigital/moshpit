"""The standing chat with the lead, part 2: a message reaches the lead and gets its answer."""

import asyncio
import re
import threading
from types import SimpleNamespace

import pytest

from moshpit import db, stops
from moshpit.flow import chat_delivery, lead_chat
from moshpit.marks import PERSON_MARK
from moshpit.runs.manager import RunError
from moshpit.workers.base import AuthStatus
from tests.fakes import FakeClient
from tests.flow_env import make_api
from tests.run_env import Env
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
    api.until(lambda: mine(api, mid)["state"] == "saved")  # nobody has it now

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



def stopped_lead(database) -> None:
    conn = database()
    stops.stop(conn, "demo", stops.LEAD)  # nothing is delivered: the rows stay as the test writes them
    conn.commit()
    conn.close()


def given_to(database, run_id: str, *ids: str) -> None:
    conn = database()
    conn.executemany("UPDATE chat_message SET state = 'with_lead', run_id = ? WHERE id = ?", [(run_id, i) for i in ids])
    conn.commit()
    conn.close()


def test_a_message_still_waiting_to_go_out_is_not_counted_as_unanswered(api, database):
    stopped_lead(database)
    sent, waiting = say(api, "one"), say(api, "two")
    settled(api)
    given_to(database, "A-01.9", sent, waiting)

    conn = database()
    first = lead_chat.turn_ended(conn, "demo", "A-01.9", {f"chat/{waiting}"})
    second = lead_chat.turn_ended(conn, "demo", "A-01.9", {f"chat/{waiting}"})
    conn.commit()
    conn.close()

    assert (first, second) == ([sent], [])  # reminded once
    assert [mine(api, m)["no_answer"] for m in (sent, waiting)] == [True, False]


def test_a_turn_that_is_told_of_twice_counts_once(api, database):
    stopped_lead(database)
    mid = say(api, "one")
    settled(api)
    given_to(database, "A-01.9", mid)
    flow = api.c.app.state.flow

    def told_twice() -> None:  # the manager runs its turn end again when the database was busy
        for _ in range(2):
            flow.on_lead_turn_end("demo", "A-01.9", 3, set())

    api.c.portal.call(told_twice)  # both before the follow up of the first can run
    settled(api)

    assert not mine(api, mid)["no_answer"]


def test_a_lead_that_cannot_start_leaves_the_message_saved(api, monkeypatch):
    async def broken(client):
        raise RuntimeError("the login has expired")

    monkeypatch.setattr(FakeClient, "connect", broken)
    before = len(lead_runs(api))

    mid = say(api, "How far are we?")

    api.until(lambda: [r["status"] for r in lead_runs(api)[:len(lead_runs(api)) - before]] == ["failed"])
    api.until(lambda: (mine(api, mid)["state"], mine(api, mid)["run_id"]) == ("saved", None))


def test_an_agent_that_is_not_the_lead_cannot_answer(api, database):
    stopped_lead(database)
    mid = say(api, "How far are we?")
    refused: list[str] = []

    async def advisor(client, text, tools):
        with pytest.raises(PermissionError) as e:
            await tools.chat_answer(mid, "I am the lead")
        refused.append(str(e.value))

    api.script.on["advisor"] = advisor

    api.ok(api.post("/advisor", {}), 201)

    api.until(lambda: refused)
    assert [m["who"] for m in read(api)] == ["person"]


class Refusing:
    """A run manager whose lead refuses the first `times` sends, as a run that is ending does."""

    def __init__(self, data_dir, live: bool = True, times: int = 1, code: str = "RUN_NOT_ACTIVE"):
        self.data_dir, self.live, self.times, self.code, self.sent, self.started = data_dir, live, times, code, [], 0

    def lead_runs(self, pid):
        return [(pid, "A-01.7")] if self.live else []

    def lead_coming(self, pid):
        return True  # one runs, or waits for a place

    async def start_lead(self, *a, **kw):
        self.started += 1
        raise RunError(409, "AGENT_BUSY", "a lead waits already")

    async def send_message(self, pid, run_id, text, **kw):
        if self.times:
            self.times -= 1
            conn = db.connect(self.data_dir / "db" / "api.db")
            self.during = lead_chat.newest(conn, pid)[0]["state"]
            conn.close()
            raise RunError(409, self.code, "no")
        self.sent.append(text)


def delivery_with(api, tmp_path, mgr):
    """What chat_delivery needs of the flow, with `mgr` as the run manager."""
    flow = api.c.app.state.flow
    return SimpleNamespace(get_mgr=lambda: mgr, conn=flow.conn, bus=flow.bus, chat_locks={}, chat_starting=set(), max_tries=5, poll_s=0.0)


def test_a_send_the_lead_refuses_as_it_ends_is_tried_again(api, database, tmp_path):
    stopped_lead(database)
    mid = say(api, "one")
    settled(api)
    mgr = Refusing(tmp_path)

    api.c.portal.call(chat_delivery.deliver, delivery_with(api, tmp_path, mgr), "demo")

    assert len(mgr.sent) == 1 and mine(api, mid)["run_id"] == "A-01.7"


def test_a_message_whose_send_failed_is_saved_again(api, database, tmp_path):
    stopped_lead(database)
    mid = say(api, "one")
    settled(api)
    mgr = Refusing(tmp_path, code="NO_SUCH_THING")

    with pytest.raises(RunError):
        api.c.portal.call(chat_delivery.deliver, delivery_with(api, tmp_path, mgr), "demo")

    assert mgr.during == "with_lead"
    assert (mine(api, mid)["state"], mine(api, mid)["run_id"]) == ("saved", None)


def test_while_a_lead_waits_for_a_place_no_second_one_is_asked_for(api, database, tmp_path):
    stopped_lead(database)
    mid = say(api, "one")
    settled(api)
    mgr = Refusing(tmp_path, live=False)

    api.c.portal.call(chat_delivery.deliver, delivery_with(api, tmp_path, mgr), "demo")

    assert mgr.started == 0 and mine(api, mid)["state"] == "saved"


def test_a_message_the_lead_left_alone_twice_is_not_sent_to_the_next_lead(api):
    silent = Lead(api, reply=None)
    mid = say(api, "How far are we?")
    api.until(lambda: len(silent.chat_texts()) == 2 and mine(api, mid)["no_answer"])
    api.ok(api.post(f"/runs/{lead_runs(api)[0]['id']}/stop"), 202)
    api.until(lambda: lead_runs(api)[0]["status"] != "running")

    lead = Lead(api)
    new = api.ok(api.post("/lead"), 201)["run_id"]
    api.until(lambda: idle(api, new))
    settled(api)

    assert lead.chat_texts() == [] and mine(api, mid)["no_answer"]


def test_a_delivery_inside_a_persons_start_does_not_pass_the_persons_stop(api, database):
    stopped_lead(database)
    before = len(lead_runs(api))
    mid = say(api, "How far are we?")
    settled(api)

    async def as_a_person() -> None:
        with stops.by_person():
            await api.c.app.state.flow.deliver_chat("demo")

    api.c.portal.call(as_a_person)

    assert len(lead_runs(api)) == before and mine(api, mid)["state"] == "saved"


def queued_lead(f, say_text: str = "How far are we?") -> tuple[str, str]:
    """A message claimed by a lead run that waits for a place."""
    f.c.app.state.runs.global_cap = 0
    mid = say(f, say_text)
    settled(f)
    sent = mine(f, mid)
    assert sent["state"] == "with_lead"
    return mid, sent["run_id"]


def given_back(f, mid: str) -> bool:
    return (mine(f, mid)["state"], mine(f, mid)["run_id"]) == ("saved", None)


def test_a_stopped_queued_lead_gives_the_message_back(api):
    mid, run = queued_lead(api)

    api.ok(api.post(f"/runs/{run}/stop"), 202)

    assert given_back(api, mid)


def test_kill_the_amps_gives_back_what_a_queued_lead_had(api):
    mid, _ = queued_lead(api)

    api.ok(api.c.post("/v1/stop-all"), 200)

    assert given_back(api, mid)


def let_the_queued_lead_start(f, monkeypatch, check) -> None:
    mgr = f.c.app.state.runs
    monkeypatch.setattr(mgr.adapter, "check", check)
    monkeypatch.setattr(mgr, "auth_check", True)
    mgr.global_cap = 5
    f.c.portal.start_task_soon(mgr.wake_queue)


def test_a_queued_lead_that_cannot_start_gives_the_message_back(api, monkeypatch):
    mid, _ = queued_lead(api)

    async def signed_out(seat):
        return AuthStatus(False, detail="signed out")

    let_the_queued_lead_start(api, monkeypatch, signed_out)

    api.until(lambda: given_back(api, mid))


def test_a_queued_lead_stopped_while_it_starts_gives_the_message_back(api, monkeypatch):
    mid, run = queued_lead(api)
    started, release = threading.Event(), threading.Event()

    async def slow(seat):
        started.set()
        await hold_open(release)
        return AuthStatus(True)

    let_the_queued_lead_start(api, monkeypatch, slow)
    assert started.wait(30)

    api.ok(api.post(f"/runs/{run}/stop"), 202)
    release.set()

    api.until(lambda: given_back(api, mid))


def lead_coming(f) -> bool:
    return f.ok(f.get("/chat/messages"), 200)["lead"]


def test_the_page_is_told_whether_a_lead_runs_or_waits(api):
    assert lead_coming(api) is False
    mid, run = queued_lead(api)

    assert lead_coming(api) is True

    api.ok(api.post(f"/runs/{run}/stop"), 202)

    assert lead_coming(api) is False and given_back(api, mid)


def test_the_page_is_told_of_a_lead_that_runs(api):
    Lead(api)
    say(api, "How far are we?")
    settled(api)

    assert lead_coming(api) is True


def hold_the_launch(f, monkeypatch) -> tuple[threading.Event, threading.Event]:
    """Every start from here on stays inside its launch, neither queued nor live, until the second event is set."""
    mgr = f.c.app.state.runs
    started, release = threading.Event(), threading.Event()

    async def slow(seat):
        started.set()
        await hold_open(release)
        return AuthStatus(True)

    monkeypatch.setattr(mgr.adapter, "check", slow)
    monkeypatch.setattr(mgr, "auth_check", True)
    return started, release


def test_a_lead_that_is_starting_counts_as_one(api, monkeypatch):
    lead = Lead(api)
    started, release = hold_the_launch(api, monkeypatch)
    api.c.portal.start_task_soon(api.c.app.state.runs.start_lead, "demo")  # not the chat's start
    assert started.wait(30)

    assert lead_coming(api) is True
    mid = say(api, "How far are we?")
    settled(api)
    assert mine(api, mid)["state"] == "saved"
    release.set()

    api.until(lambda: mine(api, mid)["state"] == "answered")
    assert len(lead.chat_texts()) == 1


def test_the_lead_the_chat_is_starting_counts_before_its_launch(api, monkeypatch):
    flow = api.c.app.state.flow
    started, release = threading.Event(), threading.Event()

    async def held() -> None:  # as while a push key cannot be told
        started.set()
        await hold_open(release)

    monkeypatch.setattr(flow, "_wait_for_keys", held)
    say(api, "How far are we?")
    assert started.wait(30)

    assert lead_coming(api) is True
    release.set()


def test_a_start_that_is_refused_tells_the_page_there_is_no_lead(api, monkeypatch):
    flow = api.c.app.state.flow
    told: list[bool] = []
    publish = flow.bus.publish

    def record(event: dict) -> None:
        if event["kind"] == "chat":
            told.append(chat_delivery.lead_coming(flow, "demo"))
        publish(event)

    api.ok(api.post("/build/dispatcher/pause", {"reason": "a break"}), 200)
    monkeypatch.setattr(flow.bus, "publish", record)
    say(api, "How far are we?")
    settled(api)

    assert told and told[-1] is False


def test_with_no_message_waiting_no_lead_is_started(api, tmp_path):
    mgr = Refusing(tmp_path, live=False)
    mgr.queued = lambda pid: []

    api.c.portal.call(chat_delivery.deliver, delivery_with(api, tmp_path, mgr), "demo")

    assert mgr.started == 0


def test_a_reminder_that_fails_for_another_reason_than_a_busy_lead_is_not_swallowed(api, database, tmp_path):
    stopped_lead(database)
    mid = say(api, "one")
    settled(api)
    given_to(database, "A-01.7", mid)
    mgr = Refusing(tmp_path, code="NO_SUCH_THING")

    with pytest.raises(RunError):
        api.c.portal.call(chat_delivery.follow_up, delivery_with(api, tmp_path, mgr), "demo", "A-01.7", [mid])


def test_a_run_manager_with_no_flow_drops_a_queued_lead_without_a_word_about_the_chat(tmp_path, repo, monkeypatch,
                                                                                    caplog):
    env = Env(tmp_path, repo, monkeypatch)
    env.mgr.global_cap = 0  # the lead waits for a place, so the stop takes it out of the queue

    async def start_and_stop() -> None:
        run_id = (await env.mgr.start_lead("demo", prompt="lead it"))["id"]
        await env.mgr.stop("demo", run_id)
        await env.mgr.stop_all()

    try:
        asyncio.run(start_and_stop())
    finally:
        env.close()

    assert "chat hook" not in caplog.text
