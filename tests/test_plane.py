"""Plane sync with a fake MCP session. No server is launched and the real ~/.claude.json is never opened."""

import asyncio
import contextlib
import json
import logging
from pathlib import Path

import pytest
import yaml

from moshpit import audit, db, neutral
from moshpit.events import EventBus
from moshpit.integrations import plane
from moshpit.integrations.plane import NoPlaneServer, PlaneApi, PlaneScopeError, PlaneSync
from tests.waiting import until_async

MOCK = "3d32f4f9-84a6-4e56-9424-06fd9a66da38"
STATES = [{"id": "s-todo", "name": "Todo", "group": "unstarted"}, {"id": "s-prog", "name": "In Progress", "group": "started"},
          {"id": "s-done", "name": "Done", "group": "completed"}, {"id": "s-can", "name": "Cancelled", "group": "cancelled"}]


class FakeSession:
    def __init__(self, states=STATES, fail_first=0):
        self.calls, self.n, self.states, self.fail_first = [], 0, states, fail_first
        self.objects: dict[str, dict] = {}

    async def call_tool(self, name, args):
        if self.fail_first:
            self.fail_first -= 1
            raise plane.PlaneError("HTTP 503")
        self.calls.append((name, dict(args)))
        a = args["action"]
        if name == "state":
            return {"results": self.states}
        if name == "workitem" and a == "list":
            return {"result": {"results": getattr(self, "workitems", [])}}
        if a == "create":
            self.n += 1
            self.objects[f"p{self.n}"] = dict(args)
            return {"id": f"p{self.n}"}
        if a == "update":
            self.objects.setdefault(args.get("workitem_id") or args["module_id"], {}).update(args)  # adopted items too
            return {"id": args.get("workitem_id") or args["module_id"]}
        return {}

    def of(self, name, action):
        return [a for n, a in self.calls if n == name and a["action"] == action]


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "db" / "m.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('mock', 'u', 'Mock', '/r', 't')")
    c.execute("INSERT INTO milestone (project_id, id, name, position) VALUES ('mock', 'M1', 'Core', 0)")
    for i, (iid, title) in enumerate([("R-1", "Add"), ("R-2", "Sub")]):
        c.execute("INSERT INTO roadmap_item VALUES ('mock', ?, 'M1', ?, ?, 'specs/x.md', NULL, 0, NULL)", (iid, title, i))
        c.execute("INSERT INTO spec (project_id, item_id, body, status) VALUES ('mock', ?, '1. works', 'draft')", (iid,))
    for tid, item, status in (("T-1", "R-1", "ready"), ("T-2", "R-1", "building"), ("T-3", "R-2", "stuck")):
        c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, status, branch, created_by, created_at)"
                  " VALUES ('mock', ?, ?, ?, 'build', ?, ?, ?, 'x', 't')", (tid, "u" + tid, item, "Task " + tid, status, "task/" + tid))
    c.commit()
    (tmp_path / "db" / "integrations.yaml").write_text(yaml.safe_dump({"mock": {"plane": {
        "mcp_config": str(tmp_path / "fake-claude.json"), "server": "plane", "project_id": MOCK, "stuck_label_id": "lab-1"}}}))
    sess = FakeSession()

    @contextlib.asynccontextmanager
    async def factory(cfg):
        yield sess

    class E:
        pass
    e = E()
    e.conn, e.sess, e.dir, e.path = c, sess, tmp_path, path
    e.sync = PlaneSync(path, EventBus(), session_factory=factory, backoff=(0, 0), debounce_s=0.01)
    e.actions = lambda: [x["action"] for x in audit.list_events(c, "mock", limit=200)[0]]
    return e


def run(coro):
    return asyncio.run(coro)


def test_full_sync_creates_everything_once(env):
    out = run(env.sync.sync_project("mock"))
    assert out["status"] == "ok"
    s = env.sess
    assert len(s.of("module", "create")) == 1 and len(s.of("workitem", "create")) == 5
    items = [a for a in s.of("workitem", "create") if "parent" not in a]
    subs = [a for a in s.of("workitem", "create") if "parent" in a]
    assert len(items) == 2 and len(subs) == 3
    assert all(a["project_id"] == MOCK and a["external_source"] == "moshpit" for a in s.of("workitem", "create"))
    assert {a["external_id"] for a in subs} == {"mock:T-1", "mock:T-2", "mock:T-3"}
    by_name = {a["name"]: a for a in subs}
    assert by_name["Task T-1"]["state"] == "s-todo" and by_name["Task T-2"]["state"] == "s-prog"
    assert by_name["Task T-3"]["state"] == "s-prog"  # stuck is In Progress
    assert len(s.of("workitem", "manage_label")) == 1
    assert s.of("workitem", "manage_label")[0]["add_label_id"] == "lab-1"
    assert len(s.of("module", "manage_workitems")) == 2
    assert env.conn.execute("SELECT COUNT(*) n FROM plane_link").fetchone()["n"] == 6
    before = len(s.calls)
    again = run(env.sync.sync_project("mock"))
    assert again["writes"] == 0
    assert [c for c in s.calls[before:] if c[1]["action"] != "list"] == []  # idempotent: no writes
    writes = [x for x in audit.list_events(env.conn, "mock", limit=200)[0] if x["action"] == "plane write"]
    assert len(writes) == 1 + 5 + 2 + 1
    d = writes[0]["detail"]
    assert set(d) == {"tool", "action", "plane_id", "local_id"}


def test_status_change_updates_the_state(env):
    run(env.sync.sync_project("mock"))
    env.conn.execute("UPDATE task SET status = 'done' WHERE id = 'T-2'")
    env.conn.commit()
    run(env.sync.sync_project("mock"))
    ups = env.sess.of("workitem", "update")
    assert any(u["name"] == "Task T-2" and u["state"] == "s-done" for u in ups)
    assert len(env.sess.of("workitem", "create")) == 5


def test_review_falls_back_to_in_progress_and_groups(env):
    st = plane.States([{"id": "a", "name": "Doing", "group": "started"}, {"id": "b", "name": "Open", "group": "unstarted"}])
    assert st.resolve("In Review") == "a" and st.resolve("Todo") == "b"
    st2 = plane.States(STATES + [{"id": "rev", "name": "in review", "group": "started"}])
    assert st2.resolve("In Review") == "rev"


def test_other_project_id_and_unlisted_calls_are_refused_and_audited(env):
    api = PlaneApi(env.sess, MOCK, lambda a, d: env.sync._audit("mock", a, d))
    for tool, args in (("workitem", {"action": "create", "project_id": "other", "name": "x"}),
                       ("workitem", {"action": "create", "name": "x"}),
                       ("workitem", {"action": "delete", "project_id": MOCK, "workitem_id": "w"}),
                       ("project", {"action": "delete", "project_id": MOCK}),
                       ("module", {"action": "delete", "project_id": MOCK})):
        with pytest.raises(PlaneScopeError):
            run(api.call(tool, args))
    assert env.sess.calls == []
    assert env.actions().count("plane write refused") == 5


def test_missing_plane_server_disables_with_one_log_line(env, caplog):
    # a real config file without a plane server; the real stdio launch path, nothing is started
    (env.dir / "fake-claude.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    s = PlaneSync(env.path, EventBus(), backoff=(0,))
    with caplog.at_level(logging.WARNING, logger="moshpit.plane"):
        assert run(s.sync_project("mock"))["status"] == "disabled"
        assert run(s.sync_project("mock"))["status"] == "disabled"
    assert [r.getMessage() for r in caplog.records] == ["plane sync disabled: no plane MCP server"]
    assert env.actions().count("plane sync disabled") == 1
    assert s.status["mock"].startswith("disabled")


def test_a_refused_start_folder_is_named_in_the_status_and_the_audit(env):
    (env.dir / "fake-claude.json").write_text(json.dumps({"mcpServers": {"plane": {"command": "x"}}}))
    Path(neutral.folder()).chmod(0o755)
    s = PlaneSync(env.path, EventBus(), backoff=(0,))
    assert run(s.sync_project("mock"))["status"] == "disabled"
    assert "neutral" in s.status["mock"] and "0755" in s.status["mock"]
    assert "0755" in json.dumps(audit.list_events(env.conn, "mock", limit=50)[0])


def test_unlaunchable_server_disables_and_never_leaks_env(env, caplog):
    (env.dir / "fake-claude.json").write_text(json.dumps({"mcpServers": {"plane": {
        "command": str(env.dir / "no-such-binary"), "args": [], "env": {"PLANE_API_KEY": "sekret-token-value"}}}}))
    s = PlaneSync(env.path, EventBus(), backoff=(0,))
    with caplog.at_level(logging.DEBUG):
        assert run(s.sync_project("mock"))["status"] == "disabled"
    blob = json.dumps(audit.list_events(env.conn, "mock", limit=50)[0]) + caplog.text
    assert "sekret-token-value" not in blob


def test_load_server_reads_only_the_named_server(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"mcpServers": {"plane": {"command": "uvx", "args": ["x"], "env": {"K": "v"}}}}))
    assert plane.load_server(p, "plane")["command"] == "uvx"
    with pytest.raises(NoPlaneServer):
        plane.load_server(p, "nope")
    with pytest.raises(NoPlaneServer):
        plane.load_server(tmp_path / "missing.json", "plane")


def test_failed_calls_are_retried_with_backoff(env):
    env.sess.fail_first = 2
    sleeps = []

    async def sleep(s):
        sleeps.append(s)
    env.sync.sleep, env.sync.backoff = sleep, (1, 4, 16)
    assert run(env.sync.sync_project("mock"))["status"] == "ok"
    assert sleeps == [1, 4] and len(env.sess.of("workitem", "create")) == 5


def test_gives_up_after_the_backoff_and_audits(env):
    env.sess.fail_first = 99
    out = run(env.sync.sync_project("mock"))
    assert out["status"] == "failed" and "plane sync failed" in env.actions()


def test_an_unreadable_config_is_audited_and_never_raises(env):
    (env.dir / "db" / "integrations.yaml").write_bytes(b"mock:\n  plane: \xff\xfe\x00bad\n")
    out = run(env.sync.sync_project("mock"))
    assert out["status"] == "failed" and "integrations.yaml" in out["error"]
    assert env.sync.status["mock"] == "failed" and "plane sync failed" in env.actions() and env.sess.calls == []
    assert run(env.sync.dry_run("mock"))["status"] == "failed"

    async def event():  # a task event reaches the same audit entry through the bus listener
        await env.sync.start()
        env.sync.bus.publish({"project_id": "mock", "kind": "task", "task_id": "T-1"})
        env.sync.bus.publish({"project_id": "mock", "kind": "task", "task_id": "T-2"})
        await until_async(lambda: len(env.sync._timers) == 2 and all(t.done() for t in env.sync._timers.values()),
                          "both task events synced")
        await env.sync.stop()
    run(event())
    assert env.actions().count("plane sync failed") == 1  # the same error is audited once
    (env.dir / "db" / "integrations.yaml").write_text("mock: [unclosed\n")
    run(env.sync.sync_project("mock"))
    assert env.actions().count("plane sync failed") == 2  # a different error is audited again
    (env.dir / "db" / "integrations.yaml").write_text("mock: [unclosed\n")  # the same text again: still no new row
    run(env.sync.sync_project("mock"))
    assert env.actions().count("plane sync failed") == 2
    (env.dir / "db" / "integrations.yaml").unlink()  # the config is read again (off), then breaks the same way
    assert run(env.sync.sync_project("mock"))["status"] == "off"
    (env.dir / "db" / "integrations.yaml").write_text("mock: [unclosed\n")
    run(env.sync.sync_project("mock"))
    assert env.actions().count("plane sync failed") == 3  # a second outage with the same error is audited


def test_off_without_config(env):
    (env.dir / "db" / "integrations.yaml").unlink()
    assert run(env.sync.sync_project("mock"))["status"] == "off" and env.sess.calls == []


def test_task_events_are_debounced_per_task_and_do_not_block(env):
    async def go():
        bus = env.sync.bus
        await env.sync.start()
        for _ in range(5):
            bus.publish({"project_id": "mock", "run_id": None, "kind": "task", "task_id": "T-1", "status": "ready"})
        await until_async(lambda: len(env.sess.of("workitem", "create")) >= 5 and env.sync._timers
                          and all(t.done() for t in env.sync._timers.values()), "the debounced sync ran",
                          observe=lambda: len(env.sess.of("workitem", "create")))
        await env.sync.stop()
    run(go())
    assert len(env.sess.of("workitem", "create")) == 5  # one sync, not five
    assert len(env.sess.of("state", "list")) == 1


def test_schema_6_adds_plane_link(tmp_path):
    path = tmp_path / "db" / "old.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("DROP TABLE plane_link")
    c.execute("DELETE FROM schema_version")
    c.execute("INSERT INTO schema_version VALUES (5)")
    c.commit()
    c.close()
    db.init_db(path)
    c = db.connect(path)
    assert {r["name"] for r in c.execute("PRAGMA table_info(plane_link)")} >= {
        "project_id", "kind", "local_id", "plane_id", "updated_at"}
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION
    assert "after_items" in {r["name"] for r in c.execute("PRAGMA table_info(milestone)")}  # schema 7


def test_first_sync_adopts_existing_items_and_moves_them_under_their_milestone(env):
    """A Plane project with hand-made items (milestones as parent items, no external ids) is adopted:
    no copies, the milestone mode follows the project, moshpit is the source of truth for names, states, parents."""
    env.sess.workitems = [{"id": "w-m1", "name": "M1 Core", "parent": None},
                          {"id": "w-r1", "name": "R-1 Add (old title)", "parent": "w-other"},
                          {"id": "w-x", "name": "Notes from a call", "parent": None}]
    dry = run(env.sync.dry_run("mock"))
    assert sorted(dry["adopted"]) == ["M1", "R-1"]
    creates = [w["local_id"] for w in dry["writes"] if w["op"] == "create"]
    assert "M1" not in creates and "R-1" not in creates and "R-2" in creates
    moved = next(w for w in dry["writes"] if w["local_id"] == "R-1")
    assert moved["op"] == "update" and moved["parent"] == "M1" and moved["name"] == "R-1 Add" and moved["state"] == "In Progress"
    assert env.sess.of("workitem", "create") == [] and env.sess.of("workitem", "update") == []  # the dry run wrote nothing
    assert env.conn.execute("SELECT COUNT(*) FROM plane_link").fetchone()[0] == 0  # nor any link
    res = run(env.sync.sync_project("mock"))
    assert res["status"] == "ok", res
    names = [a["name"] for a in env.sess.of("workitem", "create")]
    assert not any(n.startswith(("M1", "R-1 ")) for n in names) and "R-2 Sub" in names
    assert env.sess.of("module", "create") == []  # parent-item mode: no modules
    upd = {a["workitem_id"]: a for a in env.sess.of("workitem", "update")}
    assert upd["w-r1"]["parent"] == "w-m1" and upd["w-r1"]["name"] == "R-1 Add"
    assert "plane adopted" in env.actions()
    run(env.sync.sync_project("mock"))  # a second sync (cfg reread from disk) creates nothing new and no modules
    assert [a["name"] for a in env.sess.of("workitem", "create")] == names
    assert env.sess.of("module", "create") == []


def test_an_empty_state_list_stops_the_sync(env):
    """Never guess a state from ids."""
    env.sess.states = []
    res = run(env.sync.sync_project("mock"))
    assert res["status"] == "failed" and "no states" in res["error"]
    assert env.sess.of("workitem", "create") == [] and env.sess.of("module", "create") == []


def test_a_task_cancelled_before_it_reached_plane_is_not_created(env):
    env.conn.execute("UPDATE task SET status = 'cancelled' WHERE id = 'T-1'")
    env.conn.commit()
    run(env.sync.sync_project("mock"))
    names = [a["name"] for a in env.sess.of("workitem", "create")]
    assert "Task T-1" not in names and "Task T-2" in names


def test_adoption_stops_when_plane_has_more_than_one_page(env):
    env.sess.workitems = [{"id": "w-r1", "name": "R-1 Add"}]
    orig = env.sess.call_tool
    async def paged(name, args):
        r = await orig(name, args)
        if name == "workitem" and args["action"] == "list":
            r["result"]["next_page_results"] = True
        return r
    env.sess.call_tool = paged
    res = run(env.sync.sync_project("mock"))
    assert res["status"] == "failed" and env.sess.of("workitem", "create") == []


def test_a_rate_limit_inside_an_exception_group_is_named_and_waited_out(env):
    waits = []
    async def sleep(s):
        waits.append(s)
    env.sync.sleep = sleep
    async def limited(name, args):
        raise BaseExceptionGroup("tg", [plane.PlaneError("HTTP 429: Too Many Requests")])
    env.sess.call_tool = limited
    res = run(env.sync.sync_project("mock"))
    assert res["status"] == "failed" and "429" in res["error"]
    assert waits and all(w >= env.sync.rate_limit_s for w in waits)


@pytest.mark.parametrize("mode", ["module", "parent_item"])
def test_a_milestone_kept_for_later_is_not_sent_to_plane(env, mode):
    cfg = yaml.safe_load((env.dir / "db" / "integrations.yaml").read_text())
    cfg["mock"]["plane"]["milestones"] = mode
    (env.dir / "db" / "integrations.yaml").write_text(yaml.safe_dump(cfg))
    env.conn.execute("INSERT INTO milestone (project_id, id, name, position, goal, features)"
                     " VALUES ('mock', 'M2', 'Export', 1, 'Take data out.', '[]')")
    env.conn.commit()
    assert run(env.sync.sync_project("mock"))["status"] == "ok"
    sent = [a["name"] for _, a in env.sess.calls if a["action"] in ("create", "update") and "name" in a]
    assert any("Core" in n for n in sent) and not any("Export" in n for n in sent)


def test_a_milestone_kept_for_later_and_since_filled_is_sent_to_plane(env):
    env.conn.execute("UPDATE milestone SET goal = 'Do sums.', features = '[]' WHERE id = 'M1'")
    env.conn.commit()
    assert run(env.sync.sync_project("mock"))["status"] == "ok"
    assert [a["name"] for a in env.sess.of("module", "create")] == ["Core"]
