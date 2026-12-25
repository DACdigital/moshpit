"""Edge cases of the Plane sync that tests/test_plane.py does not cover: the wrapper shapes _items accepts, a create
answer without an id, States.resolve with no match, a task cancelled after it was linked, one update per changed
object, dry_run without a config, and what _McpSession.call_tool makes of an answer. Fake sessions only: no server is
launched and the real MCP config is never opened."""

import asyncio
import contextlib
from types import SimpleNamespace

import pytest
import yaml

from moshpit import db
from moshpit.events import EventBus
from moshpit.integrations import plane
from moshpit.integrations.plane import PlaneError, PlaneSync

MOCK = "3d32f4f9-84a6-4e56-9424-06fd9a66da38"
STATES = [{"id": "s-todo", "name": "Todo", "group": "unstarted"}, {"id": "s-prog", "name": "In Progress", "group": "started"},
          {"id": "s-done", "name": "Done", "group": "completed"}, {"id": "s-can", "name": "Cancelled", "group": "cancelled"}]


class FakeSession:
    """The fake MCP session of tests/test_plane.py, with one addition: create_reply, what a create answers."""

    def __init__(self, states=STATES, create_reply=None):
        self.calls, self.n, self.states, self.create_reply = [], 0, states, create_reply
        self.objects: dict[str, dict] = {}

    async def call_tool(self, name, args):
        self.calls.append((name, dict(args)))
        a = args["action"]
        if name == "state":
            return {"results": self.states}
        if name == "workitem" and a == "list":
            return {"result": {"results": getattr(self, "workitems", [])}}
        if a == "create":
            self.n += 1
            if self.create_reply is not None:
                return dict(self.create_reply)
            self.objects[f"p{self.n}"] = dict(args)
            return {"id": f"p{self.n}"}
        if a == "update":
            self.objects.setdefault(args.get("workitem_id") or args["module_id"], {}).update(args)
            return {"id": args.get("workitem_id") or args["module_id"]}
        return {}

    def of(self, name, action):
        return [a for n, a in self.calls if n == name and a["action"] == action]


@pytest.fixture
def env(tmp_path):
    """One project, one milestone, two items with specs, three tasks (ready, building, stuck) and a plane config."""
    path = tmp_path / "db" / "m.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('mock', 'u', 'Mock', '/r', 't')")
    c.execute("INSERT INTO milestone VALUES ('mock', 'M1', 'Core', 0, NULL)")
    for i, (iid, title) in enumerate([("R-1", "Add"), ("R-2", "Sub")]):
        c.execute("INSERT INTO roadmap_item VALUES ('mock', ?, 'M1', ?, ?, 'specs/x.md', NULL, 0)", (iid, title, i))
        c.execute("INSERT INTO spec (project_id, item_id, body, status) VALUES ('mock', ?, '1. works', 'draft')", (iid,))
    for tid, item, status in (("T-1", "R-1", "ready"), ("T-2", "R-1", "building"), ("T-3", "R-2", "stuck")):
        c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, status, branch, created_by, created_at)"
                  " VALUES ('mock', ?, ?, ?, 'build', ?, ?, ?, 'x', 't')", (tid, "u" + tid, item, "Task " + tid, status, "task/" + tid))
    c.commit()
    (tmp_path / "db" / "integrations.yaml").write_text(yaml.safe_dump({"mock": {"plane": {
        "mcp_config": str(tmp_path / "fake-claude.json"), "server": "plane", "project_id": MOCK}}}))
    sess = FakeSession()

    @contextlib.asynccontextmanager
    async def factory(cfg):
        yield sess

    return SimpleNamespace(conn=c, sess=sess, dir=tmp_path, path=path,
                           sync=PlaneSync(path, EventBus(), session_factory=factory, backoff=(0, 0), debounce_s=0.01))


def run(coro):
    return asyncio.run(coro)


def plane_id(env, kind, local_id):
    row = env.conn.execute("SELECT plane_id FROM plane_link WHERE project_id = 'mock' AND kind = ? AND local_id = ?",
                           (kind, local_id)).fetchone()
    assert row is not None, f"nothing linked for {kind} {local_id}"
    return row["plane_id"]


# 1. _items ----------------------------------------------------------------------------------------

# (input, expected). The accepted wrappers: a plain list; a list under "result" (once or twice, nested); a list under
# "results", "items" or "data"; and junk that yields nothing.
ITEM_SHAPES = [
    ([{"id": "a"}, {"id": "b"}], [{"id": "a"}, {"id": "b"}], "plain-list"),
    ([1, {"id": "a"}, None, "x", {"id": "b"}], [{"id": "a"}, {"id": "b"}], "list-drops-junk"),
    ({"result": {"results": [{"id": "a"}]}}, [{"id": "a"}], "result-results"),
    ({"result": {"result": {"items": [{"id": "a"}]}}}, [{"id": "a"}], "result-twice-items"),
    ({"result": [{"id": "a"}]}, [{"id": "a"}], "result-list"),
    ({"results": [{"id": "a"}]}, [{"id": "a"}], "results"),
    ({"items": [{"id": "a"}]}, [{"id": "a"}], "items"),
    ({"data": [{"id": "a"}]}, [{"id": "a"}], "data"),
    ("not a list", [], "string"),
    (42, [], "number"),
    (None, [], "none"),
    ({}, [], "empty-dict"),
    ({"other": [{"id": "a"}]}, [], "unknown-key"),
    ({"results": "no list"}, [], "results-not-a-list"),
    ([], [], "empty-list"),
]


@pytest.mark.parametrize("data, expected", [(d, e) for d, e, _ in ITEM_SHAPES],
                         ids=[i for _, _, i in ITEM_SHAPES])
def test_items_takes_every_wrapper_shape_and_drops_junk(data, expected):
    assert plane._items(data) == expected


# 2. a create answer without an id --------------------------------------------------------------

@pytest.mark.parametrize("answer", [{}, {"id": ""}, {"id": None}, {"id": 7}, [], "x", None],
                         ids=["no-key", "empty", "null", "number", "list", "string", "none"])
def test_a_create_answer_without_a_usable_id_fails(answer):
    with pytest.raises(PlaneError, match="Plane gave no id"):
        plane._id(answer)
    assert plane._id({"id": "p1"}) == "p1"


# 3. States.resolve with no match ---------------------------------------------------------------

def test_resolve_raises_when_no_state_matches_by_name_or_group():
    st = plane.States([{"id": "a", "name": "Todo", "group": "unstarted"}])
    with pytest.raises(PlaneError, match="no Plane state for 'Blocked'"):
        st.resolve("Blocked")
    # a row without an id is not a match, by name or by group
    blind = plane.States([{"id": "", "name": "Todo"}, {"name": "Todo", "group": "unstarted"}])
    with pytest.raises(PlaneError):
        blind.resolve("Todo")


# 4. a task cancelled after it was linked -------------------------------------------------------

def test_a_task_cancelled_after_it_was_linked_moves_to_cancelled(env):
    run(env.sync.sync_project("mock"))
    tid = plane_id(env, "task", "T-1")
    env.conn.execute("UPDATE task SET status = 'cancelled' WHERE id = 'T-1'")
    env.conn.commit()
    out = run(env.sync.sync_project("mock"))
    assert out["status"] == "ok" and out["writes"] == 1
    ups = env.sess.of("workitem", "update")
    assert len(ups) == 1 and ups[0]["workitem_id"] == tid and ups[0]["state"] == "s-can"
    assert len(env.sess.of("workitem", "create")) == 5  # the cancelled task is not created again


# 5. a new title or a new spec sends exactly one update ----------------------------------------

@pytest.mark.parametrize("sql, key, value", [
    ("UPDATE task SET title = 'Renamed T-2' WHERE id = 'T-2'", "name", "Renamed T-2"),
    ("UPDATE spec SET body = '2. rewritten' WHERE project_id = 'mock' AND item_id = 'R-1'",
     "description_stripped", "2. rewritten"),
], ids=["new-title", "new-spec"])
def test_a_changed_object_sends_exactly_one_update_and_nothing_else(env, sql, key, value):
    run(env.sync.sync_project("mock"))
    env.conn.execute(sql)
    env.conn.commit()
    out = run(env.sync.sync_project("mock"))
    assert out["status"] == "ok" and out["writes"] == 1
    ups = env.sess.of("workitem", "update")
    assert len(ups) == 1 and ups[0][key] == value
    assert env.sess.of("module", "update") == []  # the module did not change
    assert len(env.sess.of("workitem", "create")) == 5  # nothing was created again


# 6. dry_run without a config --------------------------------------------------------------------

def test_dry_run_without_a_config_is_off(env):
    (env.dir / "db" / "integrations.yaml").unlink()
    assert run(env.sync.dry_run("mock")) == {"status": "off"}
    assert env.sess.calls == []  # it stops before it opens a session


# 7. _McpSession.call_tool -----------------------------------------------------------------------

class RawSession:
    """The MCP client session under _McpSession: it answers one fixed result."""

    def __init__(self, result):
        self.result, self.seen = result, []

    async def call_tool(self, name, args):
        self.seen.append((name, args))
        return self.result


def answer(content=(), is_error=False, structured=None):
    return SimpleNamespace(content=list(content), is_error=is_error, structured_content=structured)


def block(text):
    return SimpleNamespace(text=text)


# (result, expected): structured content wins, else the joined text parsed as JSON, else the text itself.
MCP_ANSWERS = [
    (answer([block("not json")], structured={"id": "p1"}), {"id": "p1"}, "structured-content"),
    (answer([block('{"id": "p2"}')]), {"id": "p2"}, "parsed-json"),
    (answer([block("plain"), block("text")]), "plain text", "plain-text"),
    (answer(), "", "empty-answer"),
]


@pytest.mark.parametrize("result, expected", [(r, e) for r, e, _ in MCP_ANSWERS], ids=[i for _, _, i in MCP_ANSWERS])
def test_mcp_session_answers_with_structured_content_json_or_text(result, expected):
    raw = RawSession(result)
    sess = plane._McpSession(raw, [])
    assert run(sess.call_tool("workitem", {"action": "list"})) == expected
    assert raw.seen == [("workitem", {"action": "list"})]


def test_mcp_session_raises_a_cleaned_error_for_an_error_result():
    raw = RawSession(answer([block("launch failed: fake-token-value")], is_error=True))
    sess = plane._McpSession(raw, ["fake-token-value"])
    with pytest.raises(PlaneError) as exc:
        run(sess.call_tool("workitem", {"action": "create"}))
    assert str(exc.value) == "launch failed: ***"  # the env value is masked, the text is not kept
    long = plane._McpSession(RawSession(answer([block("x" * 250)], is_error=True)), [])
    with pytest.raises(PlaneError) as exc2:
        run(long.call_tool("state", {"action": "list"}))
    assert len(str(exc2.value)) == 200  # an error message is cut to 200 characters