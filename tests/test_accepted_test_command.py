"""A builder runs the accepted test command without a card; anything else is asked as always."""

import json
import os
import threading

import pytest

from moshpit import audit, commands, stops
from moshpit.workers.claude import PermissionResultAllow
from tests.command_store import accept
from tests.fakes import init_msg, rate_limit_msg, result_msg
from tests.test_commands_store import actions, add_project, sha
from tests.test_flow import build_flow, build_one  # noqa: F401  (a fixture)
from tests.waiting import hold_open, until

LINE = "python3 check.py"


def offered(conn, text, outside=None, pid="p", unasked=True):
    """The repository offers this test command and somebody accepts it."""
    conn.execute("DELETE FROM repo_command WHERE project_id = ?", (pid,))
    commands.propose(conn, pid, "test", text, ".moshpit/project.yaml", None, "from the repository")
    commands.note_repo(conn, pid, "test", text, ".moshpit/project.yaml", None)
    if outside:
        with audit.outside(outside):
            commands.adopt(conn, pid, "test", sha(text), by="po", unasked=unasked)
    else:
        commands.adopt(conn, pid, "test", sha(text), by="po", unasked=unasked)
    conn.commit()


@pytest.fixture
def store(conn):
    add_project(conn)
    conn.commit()
    return conn


@pytest.mark.parametrize("asked", [
    "python3 -m unittest -x", "python3  -m unittest", "python3 -m 'unittest'", 'python3 -m "unittest"',
    "python3 -m unittest\nrm x", "python3 -m unittest; rm x", "python3 -m unittest && rm x",
    "python3 -m unittest | tee x", "python3 -m unittest $(rm x)", "python3 -m unittest # all", "X=1 python3 -m unittest",
    *[f"python3 -m unittest{c}" for c in "\r\x0b\x0c\x1c\x85\u00a0\u2028\u3000"], "\u00a0python3 -m unittest",
    "python3\tm unittest", "cd sub && python3 -m unittest", "python3 -m unittest &", "python3 -m unittest > x", "python -m unittest", ""])
def test_only_the_accepted_line_runs_unasked(store, asked):
    offered(store, "python3 -m unittest")
    assert commands.runs_unasked(store, "p", "  python3 -m unittest\n")
    assert not commands.runs_unasked(store, "p", asked)


@pytest.mark.parametrize("text", [
    "make test && make lint", "pytest -k 'a b'", "pytest tests/*.py", "X=1 pytest", "pytest ~/t", "echo $HOME"])
def test_a_command_a_shell_would_not_read_as_written_is_asked(store, text):
    offered(store, text)
    assert not commands.runs_unasked(store, "p", text)


def test_an_accept_by_an_outside_agent_does_not_count(store):
    offered(store, "pytest -q", outside="bot")
    assert commands.get(store, "p", "test") and not commands.runs_unasked(store, "p", "pytest -q")


def test_a_proposal_of_an_agent_does_not_count(store):
    commands.propose(store, "p", "test", "pytest -q", "x", None, "r", actor_type="agent", actor_id="A-01")
    commands.note_repo(store, "p", "test", "pytest -q", "x", None)
    assert not commands.runs_unasked(store, "p", "pytest -q")


def test_a_program_name_that_a_shell_reads_as_an_assignment_is_asked(store):
    commands.set(store, "p", "test", ["X=1", "pytest"], by="po")
    commands.note_repo(store, "p", "test", "X=1 pytest", "x", None)
    assert not commands.runs_unasked(store, "p", "X=1 pytest")


def test_a_word_a_shell_would_change_is_asked(store):
    commands.set(store, "p", "test", ["echo", "$HOME"], by="po")
    commands.note_repo(store, "p", "test", "echo $HOME", "x", None)
    assert not commands.runs_unasked(store, "p", "echo $HOME")


def test_a_command_the_repository_marks_unusable_is_asked(store):
    offered(store, "pytest -q")
    store.execute("UPDATE repo_command SET code = 'NO', reason = 'no' WHERE project_id = 'p'")
    assert not commands.runs_unasked(store, "p", "pytest -q")


def test_a_command_stored_without_the_persons_accept_is_asked(store):
    offered(store, "pytest -q")
    store.execute("UPDATE project_command SET argv = ? WHERE project_id = 'p'", ('["pytest", "-x"]',))
    store.execute("UPDATE repo_command SET text = 'pytest -x' WHERE project_id = 'p'")
    assert not commands.runs_unasked(store, "p", "pytest -x")


@pytest.mark.parametrize("now", [None, "pytest -q -x"])
def test_a_command_changed_or_dropped_in_the_repository_is_asked(store, now):
    offered(store, "pytest -q")
    store.execute("DELETE FROM repo_command WHERE project_id = 'p'")
    if now:
        commands.note_repo(store, "p", "test", now, "x", None)
    assert not commands.runs_unasked(store, "p", "pytest -q")
    assert not commands.runs_unasked(store, "p", "pytest -q -x")


def test_a_removed_command_is_asked(store):
    offered(store, "pytest -q")
    commands.remove(store, "p", "test", by="po")
    assert not commands.runs_unasked(store, "p", "pytest -q")


# ---- a run -------------------------------------------------------------------------------------

def calls(f, tool_input, before=None, early=None, first=(), tool="Bash", unasked=True, release=None):
    """A builder makes one Bash call, after `before` changed something under its live run. Returns (the box the answer
    lands in, the run's cards)."""
    answer, go, release = [], threading.Event(), release or threading.Event()

    async def builder(client, text):
        yield init_msg()
        await hold_open(go)
        for message in first:
            yield message
        answer.append(await client.call_tool_gate(tool, tool_input))
        await hold_open(release)
        yield result_msg()

    with f.c.app.state.flow.conn() as c:
        accept(c)
        if unasked:  # the fixture's project has its command accepted already: a person allows it
            commands.allow_unasked(c, "demo", LINE, by="po")
            c.commit()
    tid = f.plan_and_approve_specs()[0]
    f.sdk.behavior = builder
    if early:
        early(f)
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    if before:
        before(f)
    go.set()
    return answer, lambda: f.sql("SELECT * FROM approval WHERE gate = 'risky'")


def test_the_accepted_command_runs_at_the_root_of_the_worktree(build_flow):  # noqa: F811
    f = build_flow
    call = {"command": LINE, "description": "test", "timeout": 1000}
    answer, cards = calls(f, call)
    until(lambda: answer, "answered")
    [allowed] = answer
    assert isinstance(allowed, PermissionResultAllow) and not cards()
    first, ran = allowed.updated_input.pop("command").split("\n")
    wt = f.sql("SELECT worktree_path FROM task WHERE worktree_path IS NOT NULL")[0]["worktree_path"]
    assert first == f"builtin cd -- {os.path.realpath(wt)} || exit 1" and ran == LINE
    # nothing else differs from an approved call: no key that changes the sandbox or the network
    assert allowed.updated_input == {"description": "test", "timeout": 1000}
    [event] = until(lambda: f.sql("SELECT payload FROM run_event WHERE kind = 'permission_request'"), "stored")
    assert json.loads(event["payload"])["accepted_test"] is True


def written(query, *args):
    def change(f):
        with f.c.app.state.flow.conn() as c:
            c.execute(query, args)
            c.commit()
    return change


gate_denies = written("INSERT INTO gate_rule (project_id, uid, gate, mode, action_pattern, level, created_at)"
                      " VALUES ('demo', 'u-deny', 'risky', 'deny', 'Bash(python3*)', 2, 't')")


def project_stopped(f):
    with f.c.app.state.flow.conn() as c:
        stops.stop(c, "demo", stops.PROJECT)
        c.commit()


def dispatch_paused(f):
    f.ok(f.post("/build/dispatcher/pause", {"reason": "lunch"}))


@pytest.mark.parametrize("tool_input, before", [
    ({"command": LINE + " -x"}, None), ({"command": LINE, "run_in_background": True}, None),
    ({"command": LINE, "dangerouslyDisableSandbox": True}, None),
    ({"command": LINE}, project_stopped), ({"command": LINE}, dispatch_paused)])
def test_another_call_or_a_held_run_raises_a_card(build_flow, tool_input, before):  # noqa: F811
    _, cards = calls(build_flow, tool_input, before)
    until(cards, "a card")


def interrupted(f):
    run = f.sql("SELECT id FROM run WHERE ended_at IS NULL")[0]["id"]
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)


unreadable = written("UPDATE project_command SET argv = 'x' WHERE name = 'test'")


@pytest.mark.parametrize("change", [
    {"before": interrupted}, {"before": unreadable},
    {"first": (rate_limit_msg(status="rejected"),)}], ids=["interrupted", "check fails", "seat paused"])
def test_a_cut_or_paused_run_and_a_failed_check_ask(build_flow, change):  # noqa: F811
    _, cards = calls(build_flow, {"command": LINE}, **change)
    until(cards, "a card")


def test_another_tool_with_the_same_text_raises_a_card(build_flow):  # noqa: F811
    _, cards = calls(build_flow, {"command": LINE}, tool="Monitor")
    until(cards, "a card")


def test_a_deny_of_the_role_wins(build_flow):  # noqa: F811
    deny_it = written("UPDATE role SET tools = json_set(tools, '$.deny', json_array('Bash(python3*)'))"
                      " WHERE id = 'backend-dev'")
    _, cards = calls(build_flow, {"command": LINE}, early=deny_it)
    until(cards, "a card")


def test_a_gate_rule_that_denies_wins(build_flow):  # noqa: F811
    answer, cards = calls(build_flow, {"command": LINE}, gate_denies)
    until(lambda: answer, "answered")
    assert not isinstance(answer[0], PermissionResultAllow) and not cards()


# ---- an accept from before the new sentence -------------------------------------------------------

def test_an_accept_without_the_new_sentence_is_asked_until_a_person_allows_it(store):
    offered(store, "pytest -q", unasked=False)
    assert not commands.runs_unasked(store, "p", "pytest -q")
    [row] = commands.accepted(store, "p")
    assert row["unasked"] is False and row["offer"] == "pytest -q"
    commands.allow_unasked(store, "p", "pytest -q", by="po")
    assert commands.runs_unasked(store, "p", "pytest -q")
    [row] = commands.accepted(store, "p")
    assert row["unasked"] is True and row["offer"] is None


def test_keep_asking_takes_the_offer_away_until_a_new_accept(store):
    offered(store, "pytest -q", unasked=False)
    with pytest.raises(commands.CommandError):
        commands.keep_asking(store, "p", "pytest -x", by="po")
    commands.keep_asking(store, "p", "pytest -q", by="po")
    [row] = commands.accepted(store, "p")
    assert row["offer"] is None and not commands.runs_unasked(store, "p", "pytest -q")
    offered(store, "pytest -x", unasked=False)
    [row] = commands.accepted(store, "p")
    assert row["offer"] == "pytest -x"


def test_the_later_answer_counts_when_two_pages_differ(store):
    offered(store, "pytest -q", unasked=False)
    commands.allow_unasked(store, "p", "pytest -q", by="po")
    commands.keep_asking(store, "p", "pytest -q", by="po")  # from a page that still showed the offer
    assert not commands.runs_unasked(store, "p", "pytest -q")
    commands.allow_unasked(store, "p", "pytest -q", by="po")
    assert commands.runs_unasked(store, "p", "pytest -q")


def test_ask_each_time_takes_the_yes_back_and_offers_it_again(store):
    offered(store, "pytest -q")
    commands.ask_each_time(store, "p", by="po")
    [row] = commands.accepted(store, "p")
    assert not commands.runs_unasked(store, "p", "pytest -q")
    assert row["argv"] == ["pytest", "-q"] and row["offer"] == "pytest -q"  # still accepted, and offered again
    [last] = [a for a in actions(store) if a[0] == "command.ask_each_time"]
    assert last[1:3] == ("human", "po")
    with pytest.raises(commands.CommandError):
        commands.ask_each_time(store, "other", by="po")


def test_allowing_counts_only_for_the_command_shown_and_only_from_a_person(store):
    offered(store, "pytest -q", unasked=False)
    with pytest.raises(commands.CommandError):
        commands.allow_unasked(store, "p", "pytest -x", by="po")
    with audit.outside("bot"):
        commands.allow_unasked(store, "p", "pytest -q", by="po")
    assert not commands.runs_unasked(store, "p", "pytest -q")


def test_a_new_text_needs_a_new_accept(store):
    offered(store, "pytest -q")
    offered(store, "pytest -x", unasked=False)
    assert not commands.runs_unasked(store, "p", "pytest -x")


def rule(mode, pattern, role=None, level=2):
    return written("INSERT INTO gate_rule (project_id, uid, gate, mode, role_id, action_pattern, level, created_at)"
                   " VALUES ('demo', 'u-rule', 'risky', ?, ?, ?, ?, 't')", mode, role, pattern, level)


@pytest.mark.parametrize("written_rule, said", [
    (rule("human", "Bash(python3*)"), "Bash(python3*)"), (rule("lead", "Bash(python3*)"), "Bash(python3*)"),
    (rule("human", "Bash(python3*)", "backend-dev", 1), "Bash(python3*)"),
    (rule("human", None, "backend-dev", 3), "backend-dev"),
    (written("UPDATE gate_rule SET mode = 'lead' WHERE gate = 'risky' AND action_pattern IS NULL"), "lead")],
    ids=["ask a person", "ask the lead", "role", "whole role", "project default"])
def test_a_rule_that_somebody_wrote_is_asked_and_named(build_flow, written_rule, said):  # noqa: F811
    _, cards = calls(build_flow, {"command": LINE}, written_rule)
    [card] = until(cards, "a card")
    assert said in card["title"]


def test_an_unmarked_accept_raises_a_card(build_flow):  # noqa: F811
    _, cards = calls(build_flow, {"command": LINE}, unasked=False)
    until(cards, "a card")


@pytest.mark.parametrize("autonomy", ["supervised", "autonomous"])
def test_nobody_is_asked_person_or_lead(build_flow, autonomy):  # noqa: F811
    """In an autonomous project the single runs went to the lead for the autonomy, not for a written rule."""
    f = build_flow
    answer, cards = calls(f, {"command": LINE}, written("UPDATE project SET autonomy = ?", autonomy))
    until(lambda: answer, "answered")
    assert isinstance(answer[0], PermissionResultAllow) and not cards()


def test_a_live_run_is_asked_at_its_next_call_after_ask_each_time(build_flow):  # noqa: F811
    f = build_flow
    answers, go, release = [], threading.Event(), threading.Event()

    async def builder(client, text):
        yield init_msg()
        answers.append(await client.call_tool_gate("Bash", {"command": LINE}))
        await hold_open(go)
        await client.call_tool_gate("Bash", {"command": LINE})
        await hold_open(release)
        yield result_msg()

    with f.c.app.state.flow.conn() as c:
        accept(c)
        commands.allow_unasked(c, "demo", LINE, by="po")
        c.commit()
    tid = f.plan_and_approve_specs()[0]
    f.sdk.behavior = builder
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    until(lambda: answers, "the first call")
    cards = lambda: f.sql("SELECT * FROM approval WHERE gate = 'risky'")  # noqa: E731
    assert isinstance(answers[0], PermissionResultAllow) and not cards()
    f.ok(f.post("/commands/ask-each-time", headers={"origin": "http://127.0.0.1", "host": "127.0.0.1", "sec-fetch-site": "same-origin"}))
    go.set()
    until(cards, "a card for the next call")


def test_a_long_rule_is_cut_and_the_command_stays_in_the_title(build_flow):  # noqa: F811
    _, cards = calls(build_flow, {"command": LINE}, rule("human", "Bash(python3*" + "*" * 400 + ")"))
    [card] = until(cards, "a card")
    assert card["title"].startswith("Allow Bash(python3 check.py) (asked by the gate rule") and len(card["title"]) <= 200


def test_the_reviewer_is_asked_for_the_accepted_command(build_flow):  # noqa: F811
    f = build_flow
    answer = []

    async def reviewer(client, text, tools):
        answer.append(await client.call_tool_gate("Bash", {"command": LINE}))

    with f.c.app.state.flow.conn() as c:
        accept(c)
        commands.allow_unasked(c, "demo", LINE, by="po")
        c.commit()
    f.script.on["reviewer"] = reviewer
    build_one(f)
    until(lambda: f.sql("SELECT 1 FROM approval WHERE gate = 'risky'"), "a card for the reviewer's call")
    assert not answer  # it only reads the work: the yes was for builders
