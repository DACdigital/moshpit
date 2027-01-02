"""A question without a known kind is handed back to the agent once, so that who answers it does not depend on whether
the agent filled a field."""
import pytest

from moshpit.gates import approvals, questions
from moshpit.gates.autonomy import set_autonomy
from moshpit.workers.base import Decision
from moshpit.workers import mcp
from tests.fakes import init_msg, result_msg
from tests.run_env import Env
from tests.test_runs import run, tools_of


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.gate.decisions = {"stuck": Decision(True, updated_input={"answer": "small"})}
    yield e
    e.close()


def agent(env, *calls, autonomy="autonomous") -> list:
    """Run one developer that makes `calls` in order; returns what each tool call gave back."""
    set_autonomy(env.conn, env.bus, "demo", autonomy, actor_id="t")
    said: list = []

    async def behavior(client, text):
        yield init_msg()
        for call in calls:
            try:
                said.append(await call(tools_of(client)))
            except Exception as e:  # noqa: BLE001 - the real tool wrapper turns it into an error text
                said.append(e)
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: len(said) == len(calls))

    run(go())
    return said


def filed(env) -> list[tuple[int, str, str | None]]:
    rows = approvals.list_approvals(env.conn, "demo", None)
    return sorted((a["payload"]["number"], a["payload"]["question"], a["payload"]["kind"])
                  for a in rows if a["gate"] == "stuck" and "number" in a["payload"])


def item(question, **over):
    return {"question": question, "why": "It decides the schema.", "suggested_answer": "SQLite", **over}


def batch(*items):
    return lambda t: t.ask_batch(list(items))


def single(question, kind=None):
    # a question with no kind is handed back before it is refused for the missing why, so the why never changes said[0]
    return lambda t: t.ask(question, [], None, kind, why="It decides what the task holds.")


def assert_names_the_kinds(sentence):
    for kind in ("how", "what", "why", "outward", "budget_limits", "goal_change", "security_exception", "legal",
                 "irreversible"):
        assert kind in sentence


def test_a_batch_keeps_the_good_questions_and_asks_again_for_the_one_without_a_kind(env):
    good, bad = item("Which database?", kind="how"), item("Which port?")
    fixed = item("Which port?", kind="what")
    said = agent(env, batch(good, bad), batch(good, fixed), batch(good, fixed))
    assert "Q-1" in said[0] and "Not filed: question 2 of this call" in said[0]
    assert_names_the_kinds(said[0])
    assert "Q-2" in said[1] and "Filed before, not asked again: Q-1." in said[1]
    assert said[2] == "Filed before, not asked again: Q-1, Q-2."
    assert filed(env) == [(1, "Which database?", "how"), (2, "Which port?", "what")]


A = item("Which database?", kind="how")
B, B_HOW = item("Which port?"), item("Which port?", kind="how")


@pytest.mark.parametrize("sends", [
    [(A, B), (A, item("And which port?")), (A, item("And which port?", kind="how"))],
    [(A, B), (A, B_HOW, item("Which host?")), (A, B_HOW, item("Which host?", kind="how"))],
    [(A, B), (item("Which log level?", kind="how"),), (A, B_HOW)],
    [(A, B), (item("which   DATABASE", kind="how"), B_HOW)],
    [(A, B), (A, B), (A, B)],
], ids=["reworded", "third-added", "other-batch-between", "other-case", "unchanged"])
def test_a_filed_batch_question_is_not_filed_again(env, sends):
    agent(env, *(batch(*s) for s in sends))
    texts = [q.lower().split() for _, q, _ in filed(env)]
    assert len(texts) == len({" ".join(t).rstrip("?") for t in texts})


def test_a_batch_whose_store_failed_keeps_what_was_filed_before(env, monkeypatch):
    real, calls = questions.raise_batch, []

    def fails_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("disk")
        return real(*args, **kwargs)

    monkeypatch.setattr(questions, "raise_batch", fails_once)
    agent(env, batch(A, B), batch(A, B_HOW), batch(A, B_HOW))
    assert filed(env) == [(1, "Which database?", "how"), (2, "Which port?", "how")]


@pytest.mark.parametrize("tool", ["ask", "ask_po"])
def test_an_unknown_kind_is_handed_back(env, tool):
    call = single("how big?", "nonsense") if tool == "ask" else \
        lambda t: t.ask_po("Which colour?", "", [], None, False, "nonsense")
    (said,) = agent(env, call)
    assert said.startswith("Not asked: set kind to ") and not env.gate.calls


def test_the_batch_tool_lists_no_fixed_kinds():
    (tool,) = [t for t in mcp.build_tools(None, role_id="backend-dev") if t.name == "moshpit_ask_batch"]
    assert tool.input_schema["properties"]["questions"]["items"]["properties"]["kind"] == mcp.KIND
    assert "enum" not in mcp.KIND


def test_the_same_question_in_other_case_or_spacing_counts_as_the_same():
    asked: set[str] = set()
    assert questions.needs_kind(None, "How big?", asked)
    assert not questions.needs_kind(None, "  how   BIG ", asked)


def test_a_batch_sent_again_without_a_kind_goes_to_a_person(env):
    bad = item("Which port?", kind="nonsense")
    said = agent(env, batch(bad), batch(bad))
    assert "filed" not in said[0].split("Not filed")[0] and "Q-1" in said[1]
    (a,) = approvals.list_approvals(env.conn, "demo", "open")
    assert a["mode"] == "human" and a["payload"]["human_reason"] == "the agent did not say what kind of question this is"


def test_a_single_question_is_handed_back_once_and_then_asked(env):
    said = agent(env, single("how big?"), single("how big?"))
    assert said[0].startswith("Not asked: set kind to ") and "small" in said[1]
    assert_names_the_kinds(said[0])
    assert [c[2]["question"] for c in env.gate.calls] == ["how big?"]  # nothing raised for the first call


def test_a_single_question_with_a_kind_is_asked_at_once(env):
    said = agent(env, single("how big?", "how"))
    assert "small" in said[0]


def test_a_question_for_the_owner_is_handed_back_once_too(env):
    ask = lambda t: t.ask_po("Which colour?", "", [], None, False, why="It decides the label.")  # noqa: E731
    said = agent(env, ask, ask)
    assert said[0].startswith("Not asked: set kind to ")
    assert "project flow is not available" in str(said[1])  # it went on to be asked


def test_a_supervised_project_asks_for_the_kind_too(env):
    said = agent(env, batch(item("Which port?")), single("how big?"), autonomy="supervised")
    assert "Not filed: question 1" in said[0] and said[1].startswith("Not asked: ")


def test_the_server_does_not_refuse_a_missing_or_unknown_kind_before_the_handler(env):
    for tool in mcp.build_tools(env.mgr, role_id="backend-dev"):
        if tool.name in ("moshpit_ask", "moshpit_ask_po"):
            assert "kind" not in tool.input_schema["required"]
            assert tool.input_schema["properties"]["kind"] == mcp.KIND


def test_rewording_cannot_keep_a_question_going_round():
    asked: set[str] = set()
    handed_back = [questions.needs_kind(None, f"How big, take {i}?", asked) for i in range(12)]
    assert handed_back == [True] * questions.MAX_KIND_ASKS + [False, False]
