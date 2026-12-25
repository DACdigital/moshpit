"""Edge cases of the Plane sync that tests/test_plane.py does not cover: a create answer without an id, a state that
does not exist, a task cancelled after it was linked, one update per changed object, what adoption leaves alone,
dry_run without a config, and what the MCP session makes of an answer. Fake sessions only: no server is launched."""

from types import SimpleNamespace

import pytest

from moshpit.integrations import plane
from moshpit.integrations.plane import PlaneError
from tests.test_plane import env, run  # noqa: F401


def plane_id(env, kind, local_id):
    row = env.conn.execute("SELECT plane_id FROM plane_link WHERE project_id = 'mock' AND kind = ? AND local_id = ?",
                           (kind, local_id)).fetchone()
    assert row is not None, f"nothing linked for {kind} {local_id}"
    return row["plane_id"]


# 1. a create answer without an id --------------------------------------------------------------

@pytest.mark.parametrize("answer", [{}, "Plane is down"], ids=["no-key", "text"])
def test_a_create_answer_without_a_usable_id_fails(answer):
    with pytest.raises(PlaneError, match="Plane gave no id"):
        plane._id(answer)


# 2. a state the project does not have ----------------------------------------------------------

def test_resolve_raises_when_no_state_matches_by_name_or_group():
    st = plane.States([{"id": "a", "name": "Todo", "group": "unstarted"}])
    with pytest.raises(PlaneError, match="no Plane state for 'Blocked'"):
        st.resolve("Blocked")


# 3. a task cancelled after it was linked -------------------------------------------------------
def test_a_task_cancelled_after_it_was_linked_moves_to_cancelled(env):  # noqa: F811
    run(env.sync.sync_project("mock"))
    tid = plane_id(env, "task", "T-1")
    env.conn.execute("UPDATE task SET status = 'cancelled' WHERE id = 'T-1'")
    env.conn.commit()
    out = run(env.sync.sync_project("mock"))
    assert out["status"] == "ok" and out["writes"] == 1
    ups = env.sess.of("workitem", "update")
    assert len(ups) == 1 and ups[0]["workitem_id"] == tid and ups[0]["state"] == "s-can"
    assert len(env.sess.of("workitem", "create")) == 5  # the cancelled task is not created again


# 4. a new title or a new spec sends exactly one update ----------------------------------------

@pytest.mark.parametrize("sql, key, value", [
    ("UPDATE task SET title = 'Renamed T-2' WHERE id = 'T-2'", "name", "Renamed T-2"),
    ("UPDATE spec SET body = '2. rewritten' WHERE project_id = 'mock' AND item_id = 'R-1'",
     "description_stripped", "2. rewritten"),
], ids=["new-title", "new-spec"])
def test_a_changed_object_sends_exactly_one_update_and_nothing_else(env, sql, key, value):  # noqa: F811
    run(env.sync.sync_project("mock"))
    env.conn.execute(sql)
    env.conn.commit()
    out = run(env.sync.sync_project("mock"))
    assert out["status"] == "ok" and out["writes"] == 1
    ups = env.sess.of("workitem", "update")
    assert len(ups) == 1 and ups[0][key] == value
    assert env.sess.of("module", "update") == []  # the module did not change
    assert len(env.sess.of("workitem", "create")) == 5  # nothing was created again


# 5. adoption leaves alone what is not its own ----------------------------------------------------

def test_an_item_with_another_projects_external_id_is_not_adopted(env):  # noqa: F811
    env.sess.workitems = [{"id": "w-other", "name": "Theirs", "external_source": "moshpit", "external_id": "other:T-1"}]
    assert run(env.sync.sync_project("mock"))["status"] == "ok"
    assert plane_id(env, "task", "T-1") != "w-other"
    assert "mock:T-1" in [a["external_id"] for a in env.sess.of("workitem", "create")]
    assert env.sess.of("workitem", "update") == []


def test_a_second_item_for_an_already_linked_task_is_left_alone(env):  # noqa: F811
    env.sess.workitems = [{"id": "w-a", "name": "T-1 a"}, {"id": "w-b", "name": "T-1 b"}]
    assert run(env.sync.sync_project("mock"))["status"] == "ok"
    assert plane_id(env, "task", "T-1") == "w-a"
    assert [a["workitem_id"] for a in env.sess.of("workitem", "update")] == ["w-a"]


# 6. dry_run without a config --------------------------------------------------------------------

def test_dry_run_without_a_config_is_off(env):  # noqa: F811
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
    assert str(exc.value) == "launch failed: ***"  # the env value is masked
    long = plane._McpSession(RawSession(answer([block("x" * 250)], is_error=True)), [])
    with pytest.raises(PlaneError) as exc2:
        run(long.call_tool("state", {"action": "list"}))
    assert len(str(exc2.value)) == 200  # an error message is cut to 200 characters


def test_mcp_session_masks_a_secret_before_it_cuts_the_message():
    text = "x" * 195 + "fake-token-value"  # the secret lies across position 200
    sess = plane._McpSession(RawSession(answer([block(text)], is_error=True)), ["fake-token-value"])
    with pytest.raises(PlaneError) as exc:
        run(sess.call_tool("state", {"action": "list"}))
    assert str(exc.value) == "x" * 195 + "***"
