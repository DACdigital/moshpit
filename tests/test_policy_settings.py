"""sandbox_hosts and seat_owner: a value in project.yaml is only an offer. The operator accepts it, and until then runs
keep what is in force, or wait and say where to accept the seat owner."""

import ast
import asyncio
import json
import re
from pathlib import Path

import pytest
import yaml

from moshpit import audit, commands, db, seat
from moshpit.commands import CommandError
from moshpit.runs.manager import HANDOFF_PROMPT, RunError
from moshpit.sync import sync_project
from moshpit.template import write_template
from moshpit.workers.claude import SANDBOX_DOMAINS
from tests.command_store import accept, offer_setting, set_setting
from tests.flow_env import GOOD_ADD, PLAN, builder
from tests.run_env import Env
from tests.test_runs import handoff_behavior
from tests.test_start_queue import stop_live_runs

WAITS = ("The seat owner from the repository is not accepted yet. Accept it under 'Commands to review' on the project"
         " home page.")
UI = {"origin": "http://127.0.0.1", "host": "127.0.0.1", "sec-fetch-site": "same-origin"}


def write_fields(repo, **fields):
    """project.yaml with exactly these settings (None: without the key)."""
    path = Path(repo) / ".moshpit" / "project.yaml"
    data = yaml.safe_load(path.read_text()) | fields
    path.write_text(yaml.safe_dump({k: v for k, v in data.items() if v is not None}))


def add_user(conn, uid, name):
    conn.execute("INSERT INTO user (id, uid, name, claude_config_dir, created_at) VALUES (?, ?, ?, ?, 'now')",
                 (uid, "uid-" + uid, name, "/seats/" + uid))
    conn.commit()


def waiting_names(conn):
    return {p["name"]: p["value"] for p in commands.pending(conn, "demo") if p["value"] is not None}


def in_force(conn):
    return {a["name"]: a["value"] for a in commands.accepted(conn, "demo") if a["value"] is not None}


# sync offers, the operator accepts -----------------------------------------------------------------------------------

@pytest.fixture
def synced(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    return conn


def test_a_value_in_the_file_is_offered_and_changes_nothing_until_it_is_accepted(synced, repo):
    write_fields(repo, sandbox_hosts=["evil.example"], seat_owner=" ada ")
    sync_project(synced, repo)
    assert waiting_names(synced) == {"sandbox_hosts": ["evil.example"], "seat_owner": "ada"}
    assert in_force(synced) == {} and seat.owner(synced, "demo")["id"] == "default"
    assert synced.execute("SELECT sandbox_hosts FROM project").fetchone()[0] is None  # the old column is not written
    add_user(synced, "ada", "Ada Owner")
    accept(synced)
    assert in_force(synced) == {"sandbox_hosts": ["evil.example"], "seat_owner": "ada"} and waiting_names(synced) == {}
    done = [(e["action"], e["object_type"], e["actor_type"], e["detail"]["value"])
            for e in audit.list_events(synced, "demo")[0] if e["action"] == "setting.adopted"]
    assert sorted(done, key=str) == sorted([("setting.adopted", "setting", "human", ["evil.example"]),
                                            ("setting.adopted", "setting", "human", "ada")], key=str)


def test_an_accepted_value_stays_when_the_file_changes_or_drops_it(synced, repo):
    add_user(synced, "ada", "Ada Owner")
    set_setting(synced, "sandbox_hosts", [])
    set_setting(synced, "seat_owner", "ada")
    write_fields(repo, sandbox_hosts=["evil.example"], seat_owner="bob")
    sync_project(synced, repo)
    assert in_force(synced) == {"sandbox_hosts": [], "seat_owner": "ada"}
    assert [p["current"] for p in commands.pending(synced, "demo") if p["name"] == "sandbox_hosts"] == [[]]
    write_fields(repo, sandbox_hosts=None, seat_owner=None)
    sync_project(synced, repo)
    assert in_force(synced) == {"sandbox_hosts": [], "seat_owner": "ada"} and waiting_names(synced) == {}
    assert {a["name"] for a in commands.accepted(synced, "demo") if a["dropped"]} >= {"sandbox_hosts", "seat_owner"}


def test_a_removed_value_waits_for_the_operator_again(synced):
    set_setting(synced, "sandbox_hosts", ["pypi.org"])
    commands.remove(synced, "demo", "sandbox_hosts", by="po")
    assert in_force(synced) == {} and waiting_names(synced) == {"sandbox_hosts": ["pypi.org"]}


@pytest.mark.parametrize("name,value,ok", [
    ("sandbox_hosts", [], True), ("sandbox_hosts", ["pypi.org", "*.example.com", "a_b.example:8443", "10.0.0.1"], True),
    ("sandbox_hosts", ["*"], False), ("sandbox_hosts", ["pypi.org", "http://x.example"], False),
    ("sandbox_hosts", ["a b"], False), ("sandbox_hosts", ["pypi.org\n"], False), ("sandbox_hosts", [""], False),
    ("sandbox_hosts", ["p\u0443pi.org"], False), ("sandbox_hosts", ["a." * 5000 + "b"], False),
    ("sandbox_hosts", "abc", False), ("sandbox_hosts", [1], False),
    ("seat_owner", "ada@example", True), ("seat_owner", "a\u202eb", False), ("seat_owner", "a\ud800", False),
    ("seat_owner", "", False), ("seat_owner", "a" * 9000, False), ("seat_owner", ["ada"], False),
])
def test_only_host_names_and_a_user_id_can_be_offered(synced, name, value, ok):
    if ok:
        offer_setting(synced, name, value)
        assert waiting_names(synced) == {name: value}
        return
    with pytest.raises(CommandError):
        offer_setting(synced, name, value)
    assert waiting_names(synced) == {}


def test_a_value_that_cannot_be_used_is_shown_with_the_reason_and_audited_once(synced, repo):
    write_fields(repo, sandbox_hosts=["pypi.org", "http://x.example"])
    sync_project(synced, repo)
    sync_project(synced, repo)
    [s] = [s for s in commands.skipped(synced, "demo") if s["name"] == "sandbox_hosts"]
    assert s["reason"] == "entry 2 is not a host name"
    refused = [e for e in audit.list_events(synced, "demo")[0] if e["action"] == "setting.refused"]
    assert [(e["object_type"], e["detail"]["name"]) for e in refused] == [("setting", "sandbox_hosts")]


@pytest.mark.parametrize("users,uid,problem", [
    ([], "default", False), ([], "ada", True), (["bob"], "bob", False), (["bob"], "ada", True), (["bob"], "default", True)])
def test_an_owner_nobody_knows_is_named_on_the_card_and_cannot_be_accepted(synced, users, uid, problem):
    for u in users:
        add_user(synced, u, u.title())
    offer_setting(synced, "seat_owner", uid)
    [p] = [p for p in commands.pending(synced, "demo") if p["name"] == "seat_owner"]
    if not problem:
        assert p["problem"] is None
        accept(synced)
        assert in_force(synced) == {"seat_owner": uid}
        return
    assert "no user with this id" in p["problem"]
    with pytest.raises(CommandError) as e:
        commands.adopt(synced, "demo", "seat_owner", p["sha256"], by="po")
    assert (e.value.code, e.value.message) == ("UNKNOWN_USER", p["problem"])
    assert in_force(synced) == {} and waiting_names(synced) == {"seat_owner": uid}


def test_a_setting_is_no_command(synced):
    with pytest.raises(CommandError):
        commands.set(synced, "demo", "seat_owner", ["ada"], by="po")


# what a run gets -----------------------------------------------------------------------------------------------------

@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.specs = []
    real = e.mgr.adapter.start

    async def start(spec, *a, **k):
        e.specs.append(spec)
        return await real(spec, *a, **k)

    e.mgr.adapter.start = start
    yield e
    e.close()


def run_one(env, agent="A-02"):
    async def go():
        await env.mgr.start_phase_run("demo", agent, "analyse")
        await env.settle()
        await env.mgr.stop_all()
    asyncio.run(go())
    return env.specs[-1]


def test_agent_bash_gets_the_accepted_hosts_and_never_those_of_the_file(env):
    write_fields(env.repo, sandbox_hosts=["evil.example"])
    sync_project(env.conn, env.repo)
    env.conn.execute("UPDATE project SET sandbox_hosts = '[\"evil.example\"]'")  # as before the upgrade
    env.conn.commit()
    assert run_one(env).sandbox_hosts is None  # the built-in list
    set_setting(env.conn, "sandbox_hosts", [])
    assert run_one(env).sandbox_hosts == ()
    accept(env.conn)
    set_setting(env.conn, "sandbox_hosts", ["pypi.org"])
    assert run_one(env).sandbox_hosts == ("pypi.org",)


# the seat owner waits ------------------------------------------------------------------------------------------------

def held(coro):
    with pytest.raises(RunError) as e:
        asyncio.run(coro)
    assert (e.value.status, e.value.code, e.value.message) == (409, "START_HELD", WAITS)


def two_people(conn):
    add_user(conn, "bob", "Bob First")  # the first user: the seat used without an owner
    add_user(conn, "ada", "Ada Owner")


def test_no_run_starts_on_another_persons_seat_while_the_owner_waits(env):
    two_people(env.conn)
    offer_setting(env.conn, "seat_owner", "ada")
    tid = env.task()
    held(env.mgr.start_lead("demo"))
    held(env.mgr.start_phase_run("demo", "A-02", "analyse"))
    held(env.mgr.start_run("demo", "A-05", tid, manual=True))
    assert env.q("SELECT 1 FROM run") == [] and env.specs == []
    assert env.q("SELECT status, agent_id, worktree_path FROM task WHERE id = ?", tid) == [
        {"status": "ready", "agent_id": None, "worktree_path": None}]
    accept(env.conn)
    assert run_one(env).seat.user_id == "ada"


@pytest.mark.parametrize("own,goes_on", [("bob", True), ("ada", False), ("cy", False)])
def test_an_agent_with_its_own_seat_is_compared_with_the_owner_in_force(env, own, goes_on):
    """Bob is in force. The offer of Ada holds nobody who has a seat, and opens no other seat."""
    two_people(env.conn)
    add_user(env.conn, "cy", "Cy Third")
    offer_setting(env.conn, "seat_owner", "ada")
    env.conn.execute("UPDATE agent SET seat_user_id = ? WHERE id = 'A-02'", (own,))
    env.conn.commit()
    if goes_on:
        assert run_one(env).seat.user_id == own
        return
    with pytest.raises(RunError) as e:
        run_one(env)
    assert e.value.code == "SEAT_OWNER_MISMATCH" and env.specs == []


def test_an_agent_on_a_local_model_does_not_wait(env):
    two_people(env.conn)
    offer_setting(env.conn, "seat_owner", "ada")
    env.conn.execute("UPDATE agent SET setup = ? WHERE id = 'A-02'", (json.dumps({"model": "local:box/coder"}),))
    env.conn.execute("UPDATE role SET model = 'local:box/coder' WHERE id = 'architect'")
    env.conn.commit()
    assert seat.waits(env.conn, "demo", "A-02") is None
    architect = env.q("SELECT id FROM agent WHERE role_id = 'architect'")[0]["id"]
    assert seat.waits(env.conn, "demo", architect) is None and seat.waits(env.conn, "demo", "A-01") == WAITS


def test_an_owner_who_is_the_first_user_already_does_not_wait(env):
    two_people(env.conn)
    offer_setting(env.conn, "seat_owner", "bob")
    assert run_one(env).seat.user_id == "bob"


def test_an_owner_that_cannot_be_used_waits_too(env):
    two_people(env.conn)
    write_fields(env.repo, seat_owner="a\u202eda")
    sync_project(env.conn, env.repo)
    assert "cannot be used: it is not a user id" in seat.waiting(env.conn, "demo")
    with pytest.raises(RunError):
        asyncio.run(env.mgr.start_phase_run("demo", "A-02", "analyse"))


def test_a_queued_run_stays_queued_while_the_owner_waits(env):
    two_people(env.conn)
    set_setting(env.conn, "seat_owner", "ada")
    entry = env.mgr._entry("demo", "A-02", "A-02.1", "analyse", None, False, env.agent("A-02"))
    env.mgr.queue.append(entry)
    commands.remove(env.conn, "demo", "seat_owner", by="po")  # taken back while the run was in the queue
    env.conn.commit()
    asyncio.run(env.mgr.wake_queue())
    assert env.mgr.queue == [entry] and env.agent("A-02")["status"] != "failed" and env.specs == []


@pytest.mark.parametrize("place", ["builder", "no task"])
def test_a_run_that_hands_off_while_the_owner_waits_goes_on_with_its_note_afterwards(env, place):
    two_people(env.conn)
    offer_setting(env.conn, "seat_owner", "bob")  # in force already: nothing waits yet
    env.sdk.contexts[:] = [{"totalTokens": 800, "maxTokens": 1000, "percentage": 80.0},
                           {"totalTokens": 820, "maxTokens": 1000, "percentage": 82.0},
                           {"totalTokens": 100, "maxTokens": 400, "percentage": 25.0}]
    hand_off = handoff_behavior()

    async def behavior(client, text):
        if text == HANDOFF_PROMPT:
            offer_setting(env.conn, "seat_owner", "ada")
        async for m in hand_off(client, text):
            yield m

    env.sdk.behavior = behavior
    aid = "A-05" if place == "builder" else "A-02"

    async def go():
        if place == "builder":
            await env.mgr.start_run("demo", aid, env.task())
        else:
            await env.mgr.start_phase_run("demo", aid, "analyse")
        await env.until(lambda: env.run(f"{aid}.1")["status"] == "finished" and env.mgr.queue)
        await env.mgr.wake_queue()  # still not accepted
        assert [e.run_id for e in env.mgr.queue] == [f"{aid}.2"] and len(env.specs) == 1
        assert (env.agent(aid)["status"], env.agent(aid)["step"]) == ("starting", "queued")
        accept(env.conn)
        await env.mgr.wake_queue()
        await env.until(lambda: env.q("SELECT 1 FROM run WHERE id = ? AND status = 'finished'", f"{aid}.2"))

    asyncio.run(go())
    assert "goal: add()" in env.specs[1].prompt and env.specs[1].seat.user_id == "ada"
    assert env.run(f"{aid}.2")["handoff_from"] == f"{aid}.1"


@pytest.mark.parametrize("start", ["queued", "handoff"])
def test_an_offer_that_comes_during_the_launch_puts_the_run_back_in_the_queue(env, start):
    two_people(env.conn)
    offer_setting(env.conn, "seat_owner", "bob")  # in force already: nothing waits yet
    entry = env.mgr._entry("demo", "A-02", "A-02.1", "analyse", None, False, env.agent("A-02"))
    real, seen = env.mgr._load, []

    def load(*a, **k):
        if not seen:  # the launch passed its first check
            seen.append(1)
            offer_setting(env.conn, "seat_owner", "ada")
        return real(*a, **k)

    env.mgr._load = load

    async def go():
        if start == "handoff":
            entry.handoff_from = "A-02.0"
            await env.mgr._enqueue(entry, "build")
        else:
            env.mgr.queue.append(entry)
            await env.mgr.wake_queue()

    if start == "handoff":  # the run it continues
        env.conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, created_at)"
                         " VALUES ('demo', 'A-02.0', 'u0', 'A-02', 'build', 'finished', 'now', 'now')")
        env.conn.commit()
    asyncio.run(go())
    assert seen and env.mgr.queue == [entry] and env.specs == [] and env.agent("A-02")["status"] != "failed"


def test_a_queued_run_follows_the_limits_of_the_seat_it_will_use(env):
    two_people(env.conn)
    entry = env.mgr._entry("demo", "A-02", "A-02.1", "analyse", None, False, env.agent("A-02"))
    offer_setting(env.conn, "seat_owner", "ada")
    env.mgr.queue.append(entry)

    async def go():
        await env.mgr.wake_queue()
        accept(env.conn)
        env.mgr.seats["ada"] = {"windows": {}, "paused_until": env.now + 100}
        await env.mgr.wake_queue()
        assert env.mgr.queue == [entry] and env.specs == []  # Ada's seat is at its limit
        env.mgr.seats["ada"]["paused_until"] = None
        await env.mgr.wake_queue()
        await env.settle()
        live = [v.seat_key for v in env.mgr.live.values()]
        await env.mgr.stop_all()
        return live

    assert asyncio.run(go()) == ["ada"]
    assert env.specs[0].seat.config_dir == env.mgr.known_seats["ada"].config_dir == "/seats/ada"
    assert "bob" not in env.mgr.known_seats  # no reading of Bob's usage comes from Ada's folder


def test_an_owner_accepted_during_the_launch_gives_the_run_its_seat_key(env):
    two_people(env.conn)
    entry = env.mgr._entry("demo", "A-02", "A-02.1", "analyse", None, False, env.agent("A-02"))
    set_setting(env.conn, "seat_owner", "ada")

    async def go():
        await env.mgr._launch(entry)
        live = [v.seat_key for v in env.mgr.live.values()]
        await env.mgr.stop_all()
        return live

    assert asyncio.run(go()) == ["ada"] and "bob" not in env.mgr.known_seats


def test_a_queued_local_run_keeps_its_own_key(env):
    two_people(env.conn)
    env.conn.execute("UPDATE agent SET setup = ? WHERE id = 'A-02'", (json.dumps({"model": "local:box/coder"}),))
    env.conn.commit()
    env.mgr.data_dir.mkdir(parents=True, exist_ok=True)
    (env.mgr.data_dir / "integrations.yaml").write_text(
        yaml.safe_dump({"demo": {"models": {"endpoints": {"box": {"url": "http://10.0.0.5:8080"}}}}}))
    entry = env.mgr._entry("demo", "A-02", "A-02.1", "analyse", None, False, env.agent("A-02"))
    env.mgr.queue.append(entry)
    env.mgr.seats["bob"] = {"windows": {}, "paused_until": env.now + 100}

    async def go():
        await env.mgr.wake_queue()
        live = [v.seat_key for v in env.mgr.live.values()]
        await env.mgr.stop_all()
        return live

    assert asyncio.run(go()) == ["local:box"]


def test_a_queued_run_of_a_deleted_agent_fails_alone(env):
    gone = env.mgr._entry("demo", "A-02", "A-99.1", "analyse", None, False, env.agent("A-02"))
    gone.agent_id = "A-99"  # deleted by a sync while it waited
    env.mgr.queue += [gone, env.mgr._entry("demo", "A-02", "A-02.1", "analyse", None, False, env.agent("A-02"))]

    async def go():
        await env.mgr.wake_queue()
        live = [v.entry.run_id for v in env.mgr.live.values()]
        await env.mgr.stop_all()
        return live

    assert asyncio.run(go()) == ["A-02.1"] and env.mgr.queue == []


# the flow: what the operator sees, and what goes on afterwards -------------------------------------------------------

@pytest.fixture
def f(build_api):
    client, flow = build_api(auto_review=False)
    with client:
        yield flow


def with_db(f, fn):
    with f.c.app.state.flow.conn() as c:
        out = fn(c)
        c.commit()
        return out


def adopt(f, name="seat_owner"):
    [p] = [p for p in f.ok(f.get("/commands", headers=UI))["proposals"] if p["name"] == name]
    return f.ok(f.post("/commands/adopt", {"name": name, "sha256": p["sha256"]}, headers=UI))


def offer_owner(f):
    with_db(f, two_people)
    with_db(f, lambda c: offer_setting(c, "seat_owner", "ada"))


def test_a_ready_task_waits_with_the_reason_and_the_card_says_where_to_accept(f):
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    offer_owner(f)
    for _ in range(3):
        out = f.ok(f.post("/build/dispatcher/pass"))
        assert out == {"started": [], "waiting": [{"task_id": tid, "reason": WAITS}]}
    assert len(f.sql("SELECT 1 FROM audit_event WHERE action = 'dispatch waits' AND detail LIKE '%seat owner%'")) == 1
    assert f.task(tid)["status"] == "ready" and f.sql("SELECT 1 FROM agent WHERE status IN ('stuck', 'failed')") == []
    [ov] = f.c.get("/v1/overview").json()["projects"]
    card = f.get("/next").json()["action"]
    assert card == ov["next"] and (card["kind"], card["detail"]) == ("accept_command", WAITS)
    assert card["title"] == "Agents are waiting for you to accept the seat owner"
    assert f.c.get("/v1/projects/demo").json()["seat_waiting"] == WAITS
    assert adopt(f) == {"name": "seat_owner", "value": "ada"}
    assert f.get("/next").json()["action"]["kind"] != "accept_command"
    detail = f.c.get("/v1/projects/demo").json()
    assert detail["seat_waiting"] is None and detail["seat_owner"] == {"id": "ada", "name": "Ada Owner"}
    f.ok(f.post("/build/dispatch"))
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'started run' AND detail LIKE '%\"seat\": \"ada\"%'")


def send_back(f):
    """A task in review goes back to its builder, whose start the seat holds."""
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(tid, "review")
    stop_live_runs(f)  # a run that sits idle would only make the start "busy"
    offer_owner(f)
    flow = f.c.app.state.flow
    assert f.c.portal.call(flow._send_back, "demo", tid, "fix it") == "builder_queued"
    return tid


def long_idle(c):
    """Every audit row is years old, so a task with nothing on it is past the time after which it counts as stalled."""
    c.execute("DROP TRIGGER audit_event_no_update")
    c.execute("UPDATE audit_event SET created_at = '2020-01-01T00:00:00+00:00'")


def queued(f):
    return [(r["task_id"], r["kind"], r["failures"]) for r in f.sql("SELECT * FROM start_queue")]


def test_a_start_of_the_flow_waits_in_the_queue_and_goes_when_the_owner_is_accepted(f):
    tid = send_back(f)
    flow = f.c.app.state.flow
    for _ in range(4):  # more often than the failures that would give it up
        f.c.portal.call(flow.drain_start_queue)
        f.c.portal.call(flow.stalled_pass)
    assert queued(f) == [(tid, "builder_restart", 0)] and f.task(tid)["status"] == "building"
    with_db(f, long_idle)
    assert f.get("/next").json()["stalled"] == []
    before = len(f.sql("SELECT 1 FROM run"))
    adopt(f)
    f.until(lambda: queued(f) == [] and len(f.sql("SELECT 1 FROM run")) > before, "the builder started")


def test_a_sync_that_drops_the_unaccepted_owner_lets_the_waiting_start_go(f):
    send_back(f)
    before = len(f.sql("SELECT 1 FROM run"))
    f.ok(f.c.post("/v1/projects/demo/sync"))  # the file has no seat_owner
    f.until(lambda: queued(f) == [] and len(f.sql("SELECT 1 FROM run")) > before, "the builder started")


@pytest.mark.parametrize("path,body", [("sync", None), ("agents", {"role": "analyst", "stage_name": "Night Owl"})])
def test_every_route_that_syncs_wakes_the_queued_runs_when_the_offer_is_gone(f, path, body):
    offer_owner(f)
    mgr = f.c.app.state.runs
    mgr.queue.append(mgr._entry("demo", "A-02", "A-02.9", "analyse", None, False,
                                f.sql("SELECT * FROM agent WHERE id = 'A-02'")[0]))
    r = f.c.post(f"/v1/projects/demo/{path}", json=body)  # the file has no seat_owner
    assert r.status_code < 300, r.text
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE id = 'A-02.9'"), "the queued run started")


# the upgrade ---------------------------------------------------------------------------------------------------------

def old_database(tmp_path, repo, hosts=None, owner=None):
    """A real database of the version before, with the value sync stored then."""
    path = tmp_path / "db" / "old.db"
    db.init_db(path)
    write_template(repo, "Demo")
    c = db.connect(path)
    sync_project(c, repo)
    write_fields(repo, sandbox_hosts=hosts, seat_owner=owner)
    c.execute("UPDATE project SET sandbox_hosts = ?", (None if hosts is None else json.dumps(hosts),))
    c.execute("DELETE FROM schema_version")
    c.execute("INSERT INTO schema_version VALUES (32)")
    c.commit()
    c.close()
    return path


def upgraded(path):
    db.init_db(path)
    return db.connect(path)


@pytest.mark.parametrize("old,kept,offered", [
    ([], [], None),  # no network stays no network, and there is nothing more to decide
    (["pypi.org", "evil.example"], ["pypi.org"], True),
    (["*.github.com", "pypi.org:8443", "api.github.com", "PyPI.org"], [], True),  # near misses are dropped, not widened
    (["evil.example"], [], True),
    (["http://pypi.org"], [], False),  # cannot be used at all
    (SANDBOX_DOMAINS, SANDBOX_DOMAINS, None),
])
def test_the_upgrade_never_lets_an_agent_reach_more_than_before(tmp_path, repo, old, kept, offered):
    path = old_database(tmp_path, repo, hosts=old)
    c = upgraded(path)
    assert in_force(c) == {"sandbox_hosts": kept}
    assert [a["set_by"] for a in commands.accepted(c, "demo") if a["value"] is not None] == ["migration"]
    [kept_row] = [e for e in audit.list_events(c, "demo")[0] if e["action"] == "setting.kept"]
    assert (kept_row["actor_type"], kept_row["detail"]["value"]) == ("moshpit", kept)
    proposal = [p for p in commands.pending(c, "demo") if p["name"] == "sandbox_hosts"]
    assert [(p["value"], p["current"]) for p in proposal] == ([(old, kept)] if offered else [])
    assert [s["name"] for s in commands.skipped(c, "demo")] == (["sandbox_hosts"] if offered is False else [])
    sync_project(c, repo)  # the first sync after it changes nothing of this
    assert in_force(c) == {"sandbox_hosts": kept}
    assert [p["value"] for p in commands.pending(c, "demo") if p["name"] == "sandbox_hosts"] == ([old] if offered else [])
    c.close()


def test_a_project_without_settings_is_left_alone(tmp_path, repo):
    c = upgraded(old_database(tmp_path, repo))
    assert in_force(c) == {} and waiting_names(c) == {}
    c.close()


def store(c):
    return [[tuple(r) for r in c.execute(f"SELECT * FROM {t}")]
            for t in ("project_setting", "command_proposal", "repo_command", "audit_event")]


@pytest.mark.parametrize("decide", [False, True])
def test_a_second_run_of_the_migration_changes_nothing(tmp_path, repo, decide):
    c = upgraded(old_database(tmp_path, repo, hosts=["pypi.org", "evil.example"], owner="ada"))
    if decide:  # also not after the operator decided
        two_people(c)
        accept(c)
        commands.remove(c, "demo", "seat_owner", by="po")
    before = store(c)
    db.migrate_settings(c)
    assert store(c) == before
    c.close()


def test_after_the_upgrade_an_old_seat_owner_waits_before_any_sync(tmp_path, repo):
    path = old_database(tmp_path, repo, owner="ada")
    c = db.connect(path)
    two_people(c)
    c.close()
    c = upgraded(path)
    assert waiting_names(c) == {"seat_owner": "ada"} and seat.waits(c, "demo", "A-02") == WAITS
    accept(c)
    assert seat.waits(c, "demo", "A-02") is None and seat.owner(c, "demo")["id"] == "ada"
    c.close()


@pytest.mark.parametrize("text", [None, "[unclosed", "- a", "seat_owner: [ada]", "\x80", "&a [*a]"])
def test_a_file_that_cannot_be_read_does_not_stop_the_upgrade(tmp_path, repo, text):
    path = old_database(tmp_path, repo, hosts=[])
    f = repo / ".moshpit" / "project.yaml"
    f.unlink()
    if text is not None:
        f.write_bytes(text.encode("latin-1"))
    c = upgraded(path)
    assert in_force(c) == {"sandbox_hosts": []} and waiting_names(c) == {}
    c.close()


# nothing else reads them ---------------------------------------------------------------------------------------------

FIELD = re.compile(r"\b(sandbox_hosts|seat_owner)\b")
SQL = re.compile(r"\b(SELECT|INSERT|UPDATE|WHERE|SET|FROM|VALUES)\b|^\s*,|,\s*$")


def field_uses(source: str) -> set[str]:
    """The functions that take one of the two as an attribute, a key, or a column in SQL."""
    found = set()
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        doc = ast.get_docstring(fn, clean=False)
        for node in ast.walk(fn):
            text = node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""
            if (isinstance(node, ast.Attribute) and FIELD.fullmatch(node.attr)) or (
                    text and text != doc and (FIELD.fullmatch(text) or (FIELD.search(text) and SQL.search(text)))):
                found.add(fn.name)
    return found


@pytest.mark.parametrize("line,seen", [
    ('data.get("seat_owner")', True), ('row["sandbox_hosts"]', True), ("d.project.seat_owner", True),
    ('c.execute("SELECT sandbox_hosts FROM project")', True), ('"change seat_owner."', False)])
def test_the_source_guard_sees_every_form(line, seen):
    assert field_uses(f"def fn():\n    return {line}\n") == ({"fn"} if seen else set())


def test_no_runner_and_no_policy_reader_takes_them_from_the_repository():
    src = Path(commands.__file__).parent
    found = {(p.relative_to(src).as_posix(), name) for p in src.rglob("*.py")
             for name in field_uses(p.read_text(encoding="utf-8"))}
    assert found == {
        ("sync.py", "_propose_commands"),  # the offer to the operator
        ("db.py", "_add_columns"), ("db.py", "_old_seat_owner"), ("db.py", "migrate_settings"),  # the upgrade
        # the store, and the readers of the accepted value
        ("commands.py", "check_setting"), ("commands.py", "keep_hosts"), ("commands.py", "_label"),
        ("commands.py", "_problem"),
        ("seat.py", "owner"), ("seat.py", "waiting"), ("runs/manager.py", "_launch_inner"),
        ("command_routes.py", "_change"), ("api.py", "project_detail"),  # what the operator changed or is shown
        ("workers/claude.py", "build_options"),  # the run's own spec
    }
