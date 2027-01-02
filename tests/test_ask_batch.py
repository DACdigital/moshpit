"""moshpit_ask_batch: one list of open questions with a number each, answers back to the asking agent."""

import sqlite3
import threading

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.flow import po
from moshpit.gates import approvals, questions
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.flow_env import GOOD_ADD, commit_in
from tests.tool_helpers import tool_names

DEV = "A-05"


def item(**over):
    return {"question": "Which database?", "why": "It decides the schema.", "suggested_answer": "SQLite", "kind": "legal",
            **over}


# ---- validation: one table, every check names the item and the field, never the input ----

BAD = [
    ("not a list", {"a": 1}, "questions must be a list"),
    ("empty list", [], "questions is empty"),
    ("eleven items", [item(question=f"Q number {i}?") for i in range(11)], "questions has more than 10 items"),
    ("item not an object", [item(), "text"], "question 2: not an object"),
    ("unknown field", [item(extra="x")], "question 1: unknown field"),
    ("question missing", [{"why": "w", "suggested_answer": "s"}], "question 1: question is missing"),
    ("question not a string", [item(question=5)], "question 1: question is not a string"),
    ("question blank", [item(question="   ")], "question 1: question is empty"),
    ("question too long", [item(question="q" * 501)], "question 1: question is over 500 characters"),
    ("why missing", [item(), {"question": "Other?", "suggested_answer": "s"}], "question 2: why is missing"),
    ("why too long", [item(), item(question="Other?", why="w" * 301)], "question 2: why is over 300 characters"),
    ("why blank", [item(why=" ")], "question 1: why is empty"),
    ("suggested missing", [{"question": "Q?", "why": "w"}], "question 1: suggested_answer is missing"),
    ("suggested too long", [item(suggested_answer="s" * 301)], "question 1: suggested_answer is over 300 characters"),
    ("suggested not a string", [item(suggested_answer=["a"])], "question 1: suggested_answer is not a string"),
    ("why not a string", [item(why=7)], "question 1: why is not a string"),
    ("options not a list", [item(options="a")], "question 1: options is not a list"),
    ("too many options", [item(options=[str(i) for i in range(11)])], "question 1: options has more than 10 entries"),
    ("option not a string", [item(options=["a", 3])], "question 1: options entry 2 is not a string"),
    ("option blank", [item(options=[""])], "question 1: options entry 1 is empty"),
    ("option too long", [item(options=["o" * 101])], "question 1: options entry 1 is over 100 characters"),
    ("repeated question", [item(), item(question=" which DATABASE? ")], "question 2: repeats question 1"),
]


@pytest.mark.parametrize("raw,message", [(r, m) for _, r, m in BAD], ids=[n for n, _, _ in BAD])
def test_a_bad_batch_is_refused_with_a_fixed_message_that_names_the_item(raw, message):
    with pytest.raises(questions.QuestionError) as e:
        questions.check_batch(raw)
    assert str(e.value) == message


GOOD = [
    ("question at 500", [item(question="q" * 500)], 1),
    ("why at 300", [item(why="w" * 300)], 1),
    ("suggested at 300", [item(suggested_answer="s" * 300)], 1),
    ("option at 100", [item(options=["o" * 100])], 1),
    ("ten options", [item(options=[f"opt {i}" for i in range(10)])], 1),
    ("ten items", [item(question=f"Question {i}?") for i in range(10)], 10),
]


@pytest.mark.parametrize("raw,count", [(r, c) for _, r, c in GOOD], ids=[n for n, _, _ in GOOD])
def test_a_field_at_exactly_its_limit_is_accepted(raw, count):
    assert len(questions.check_batch(raw)) == count


def test_the_secret_in_a_bad_field_is_never_echoed():
    secret = "sk-fake-not-a-real-key-123"
    with pytest.raises(questions.QuestionError) as e:
        questions.check_batch([item(why=secret * 20), item(question="Other?", options=[secret, 5])])
    assert secret not in str(e.value)


def test_a_good_batch_is_cleaned_and_keeps_its_order():
    out = questions.check_batch([item(question="  A?  ", options=["x", "y"]), item(question="B?")])
    assert [q["question"] for q in out] == ["A?", "B?"]
    assert out[0]["options"] == ["x", "y"] and out[1]["options"] == []
    assert len(questions.check_batch([item(question=f"Q{i}?") for i in range(10)])) == 10


def test_the_tool_is_the_last_one_for_every_role_but_the_fetcher():
    for role in (None, "analyst", "architect", "backend-dev", "planner"):
        assert tool_names(False, role)[-1] == "moshpit_ask_batch"
        assert tool_names(True, role)[-1] == "moshpit_ask_batch"
    assert "moshpit_ask_batch" not in tool_names(False, "fetcher")


# ---- numbering and all-or-nothing, on the database ----

@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    return "demo"


def raise_batch(conn, pid, n=3, start=0, **kw):
    items = questions.check_batch([item(question=f"Question {start + i}?") for i in range(n)])
    return questions.raise_batch(conn, EventBus(), pid, items, role="analyst", agent_id=DEV, run_id=None,
                                 task_id=None, **kw)


def open_numbers(conn, pid):
    return sorted(a["payload"]["number"] for a in approvals.list_approvals(conn, pid, "open") if a["gate"] == "stuck")


def test_questions_are_numbered_per_project_and_never_reused(conn, pid):
    a = raise_batch(conn, pid, 3)
    assert [x["payload"]["number"] for x in a] == [1, 2, 3]
    p = a[0]["payload"]
    assert p["question"] == "Question 0?" and p["why"] and p["suggested_answer"] == "SQLite"
    assert p["options"] == [] and p["asked_by"] == "analyst"
    approvals.decide(conn, EventBus(), pid, a[2]["id"], "answer", decider_kind="human", decider_id="human", answer="x")
    approvals.decide(conn, EventBus(), pid, a[1]["id"], "reject", decider_kind="human", decider_id="human", note="n")
    assert [x["payload"]["number"] for x in raise_batch(conn, pid, 2, start=10)] == [4, 5]


def test_each_project_counts_from_one_and_batches_may_interleave(conn, pid, tmp_path):
    from tests.conftest import init_repo
    other_repo = init_repo(tmp_path / "other-repo")
    write_template(other_repo, "Other", "other")
    sync_project(conn, other_repo)
    assert [x["payload"]["number"] for x in raise_batch(conn, pid, 2)] == [1, 2]
    assert [x["payload"]["number"] for x in raise_batch(conn, "other", 3, start=10)] == [1, 2, 3]
    assert [x["payload"]["number"] for x in raise_batch(conn, pid, 1, start=20)] == [3]
    assert [x["payload"]["number"] for x in raise_batch(conn, "other", 1, start=30)] == [4]


def test_an_old_numberless_question_next_to_a_batch_still_works_and_has_no_number(conn, pid):
    old = approvals.raise_gate(conn, None, pid, "stuck", "Old question?", role="analyst", agent_id=DEV,
                               payload={"question": "Old question?", "options": []}).approval
    conn.commit()
    assert [x["payload"]["number"] for x in raise_batch(conn, pid, 2)] == [1, 2]
    answered = approvals.decide(conn, EventBus(), pid, old["id"], "answer", decider_kind="human", decider_id="human",
                                answer="old answer")
    assert answered["status"] == "answered" and "number" not in answered["payload"]
    old2 = approvals.raise_gate(conn, None, pid, "stuck", "Older?", role="analyst", agent_id=DEV,
                                payload={"question": "Older?", "options": []}).approval
    conn.commit()
    rejected = approvals.decide(conn, EventBus(), pid, old2["id"], "reject", decider_kind="human", decider_id="human",
                                note="no")
    assert rejected["status"] == "rejected" and "number" not in rejected["payload"]
    assert [x["payload"]["number"] for x in raise_batch(conn, pid, 1, start=9)] == [3]


def test_a_batch_that_fails_halfway_leaves_nothing_and_uses_no_number(conn, pid):
    conn.execute("CREATE TEMP TRIGGER fail_second BEFORE INSERT ON approval WHEN NEW.title LIKE '%Question 1?%'"
                 " BEGIN SELECT RAISE(ABORT, 'disk full'); END")  # the second insert of the batch fails
    with pytest.raises(sqlite3.DatabaseError):
        raise_batch(conn, pid, 3)
    conn.execute("DROP TRIGGER fail_second")
    assert approvals.list_approvals(conn, pid, None) == []
    assert [x["payload"]["number"] for x in raise_batch(conn, pid, 2, start=5)] == [1, 2]


def test_a_gate_rule_that_decides_by_itself_refuses_the_whole_batch(conn, pid):
    conn.execute("DELETE FROM gate_rule WHERE project_id = ?", (pid,))
    conn.execute("INSERT INTO gate_rule (project_id, uid, gate, role_id, action_pattern, mode, level, created_at)"
                 " VALUES (?,?,?,?,?,?,?,?)", (pid, db.new_uid(), "stuck", None, None, "auto", 4, db.now()))
    conn.commit()
    items = questions.check_batch([item(question=f"Question {i}?", kind="how") for i in range(3)])
    with pytest.raises(questions.QuestionError) as e:
        questions.raise_batch(conn, EventBus(), pid, items, role="analyst", agent_id=DEV, run_id=None, task_id=None)
    assert "gate rule" in str(e.value)
    assert approvals.list_approvals(conn, pid, None) == []


def test_two_concurrent_batches_in_one_project_get_no_duplicate_numbers(conn, pid, tmp_path):
    path = tmp_path / "db" / "m.db"
    start, errors = threading.Barrier(2), []

    def worker(base):
        c = db.connect(path)
        try:
            start.wait(timeout=10)
            raise_batch(c, pid, 5, start=base)
        except Exception as ex:  # noqa: BLE001 - the test reports any failure below
            errors.append(ex)
        finally:
            c.close()

    threads = [threading.Thread(target=worker, args=(b,)) for b in (0, 100)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors
    assert open_numbers(conn, pid) == list(range(1, 11))


# ---- the whole path: agent asks, human answers, agent is told ----

def asker(batch):
    async def fn(client, text, tools):
        if text.startswith("Task"):
            client.told = []
            try:
                client.reply = await tools.ask_batch(batch)
            except Exception as e:  # noqa: BLE001 - the real tool wrapper turns it into an error text
                client.reply = str(e)
        else:
            client.told.append(text)
            if len(client.told) == len(batch):
                commit_in(client.options.cwd, {"x.py": GOOD_ADD})
                await tools.done("done", [])
    return fn


@pytest.fixture
def build(build_api):
    client, f = build_api(auto_review=False)
    with client:
        yield f


PLAN1 = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "X", "spec": "Context: an invented toy.\n\n1. It works.",
     "tasks": [{"title": "Do x", "owns": ["x.py"], "description": "Write x.py.", "role": "backend-dev"}]}]}]}

# the first item lists options, so it carries the effects a person reads: ask_batch hands one of those back without
# them (as moshpit_ask refuses it), and the other two have nothing to describe
BATCH = [item(question="Which database?", options=["SQLite", "Postgres"],
              option_effects=["The file is the database.", "A server has to run and be tuned."]),
         item(question="Which port?", suggested_answer="80"),
         item(question="Which name?", suggested_answer="moshpit")]


def start(f, batch=BATCH):
    f.script.on["backend-dev"] = asker(batch)
    f.c.app.state.runs.idle_nudge = True
    f.plan_and_approve_specs(PLAN1)
    f.ok(f.post("/build/dispatch"))
    return f.until(lambda: len(qs := open_qs(f)) == len(batch) and qs, "questions raised")


def open_qs(f):
    """The open numbered questions (the run may also raise its own stuck gate when its turn ends)."""
    return [a for a in f.approvals("stuck") if a["payload"].get("number")]


def told(f):
    return [t for c in f.sdk.clients for t in getattr(c, "told", [])]


def test_three_questions_appear_numbered_and_each_answer_reaches_the_agent(build):
    f = build
    qs = sorted(start(f), key=lambda a: a["payload"]["number"])
    assert [q["payload"]["number"] for q in qs] == [1, 2, 3]
    assert qs[0]["payload"]["asked_by"] == "backend-dev" and qs[0]["payload"]["why"] and qs[0]["payload"]["options"]
    reply = next(c.reply for c in f.sdk.clients if getattr(c, "reply", None))
    assert "3 questions" in reply and "Q-1" in reply and "\n" not in reply
    f.ok(f.decide(qs[1]["id"], "answer", answer="Port 8080"))
    f.until(lambda: any("Port 8080" in t and "Q-2" in t for t in told(f)), "answer told")
    assert sorted(a["payload"]["number"] for a in open_qs(f)) == [1, 3]   # answered ones drop off
    assert po.list_decisions(f.repo)[0]["answer"] == "Port 8080"


def test_a_second_answer_to_the_same_question_is_refused(build):
    f = build
    q = start(f)[0]
    f.ok(f.decide(q["id"], "answer", answer="first"))
    r = f.decide(q["id"], "answer", answer="second")
    assert r.status_code == 409
    assert [d["answer"] for d in po.list_decisions(f.repo)] == ["first"]


def test_a_rejected_question_tells_the_agent_and_drops_off(build):
    f = build
    q = sorted(start(f), key=lambda a: a["payload"]["number"])[0]
    f.ok(f.decide(q["id"], "reject", note="not needed"))
    f.until(lambda: any("Q-1" in t and "not needed" in t for t in told(f)), "rejection told")
    assert q["id"] not in [a["id"] for a in open_qs(f)]


# a long question is cut on a word boundary; the answer, the chosen option and the note stay whole

LONG_Q = ("Should a cancelled booking free the slot for another guest at once, or should the slot stay reserved "
          "until the original guest's payment window closes, because freeing it lets the hotel double-book the same "
          "room when the first guest pays late and the room is already sold to someone else who then also cancels, "
          "which is the chain of events that made the refund policy unclear in the first place?")
OPT = "Free the slot at once"
LONG_ANSWER = (OPT + ", because a room held for a guest who may not pay earns nothing; the refund policy should "
               "say the slot is rebooked immediately and the late payment is refunded, not the booking, so the "
               "hotel keeps the room sellable and the guest keeps the promise made at confirmation, and the "
               "loyalty points still stand for the guest who paid late.")


BATCH_LONG = [item(question=LONG_Q, options=[OPT, "Keep the slot reserved"], suggested_answer=OPT,
                   option_effects=["The room is sold again.", "The room stays held and earns nothing."]),
              item(question="Which port?", suggested_answer="80"), item(question="Which name?", suggested_answer="moshpit")]


def test_a_long_question_is_cut_at_a_word_and_the_answer_reaches_the_agent_whole(build):
    f = build
    assert 300 < len(LONG_Q) <= 500 and len(LONG_ANSWER) > 300  # the question needs cutting, the answer must not
    qs = sorted(start(f, batch=BATCH_LONG), key=lambda a: a["payload"]["number"])
    f.ok(f.decide(qs[0]["id"], "answer", answer=LONG_ANSWER))  # Q-1, the long one
    f.until(lambda: any("Q-1" in t for t in told(f)), "the answer was told")
    t = next(t for t in told(f) if "Q-1" in t)
    did = po.list_decisions(f.repo)[0]["id"]
    assert f"(cut, see {did})" in t  # marked with the real decision id, so the full text stays findable
    assert LONG_ANSWER in t and OPT in t  # the full answer and the chosen option reach the agent whole
    part = t.split("Answer to Q-1 (", 1)[1].split(" (cut, see ", 1)[0]
    assert LONG_Q.startswith(part) and LONG_Q[len(part)] == " "  # the cut lands on a word boundary
    assert LONG_Q not in t


def test_a_rejected_long_question_is_cut_at_a_word_and_the_note_stays_whole(build):
    f = build
    qs = sorted(start(f, batch=BATCH_LONG), key=lambda a: a["payload"]["number"])
    note = "not needed, go with the suggested answer"
    f.ok(f.decide(qs[0]["id"], "reject", note=note))
    f.until(lambda: any("Q-1" in t for t in told(f)), "the rejection was told")
    t = next(t for t in told(f) if "Q-1" in t)
    did = po.list_decisions(f.repo)[0]["id"]
    assert f"(cut, see {did})" in t
    assert note in t  # the note reaches the agent whole
    part = t.split("Q-1 (", 1)[1].split(" (cut, see ", 1)[0]
    assert LONG_Q.startswith(part) and LONG_Q[len(part)] == " "  # the cut lands on a word boundary
    assert LONG_Q not in t


def test_a_withdrawn_question_drops_off(build):
    f = build
    q = start(f)[0]
    f.ok(f.decide(q["id"], "withdraw"))
    assert q["id"] not in [a["id"] for a in open_qs(f)]


def test_an_answer_when_the_run_is_gone_is_kept_as_a_decision_for_the_next_run(build):
    f = build
    qs = start(f)
    run = next(r for r in f.get("/runs").json()["items"] if r["agent_id"] == qs[0]["agent_id"])
    f.ok(f.post(f"/runs/{run['id']}/stop"))
    f.until(lambda: f.get(f"/runs/{run['id']}").json()["status"] != "running", "run stopped")
    f.ok(f.decide(qs[0]["id"], "answer", answer="Late answer"))
    assert po.list_decisions(f.repo)[0]["answer"] == "Late answer"


GONE = [("answer", {"answer": "Port 8080"}, "Port 8080"),
        ("reject", {"note": "not needed now"}, "not needed now")]


@pytest.mark.parametrize("outcome,kw,shown", GONE, ids=[g[0] for g in GONE])
def test_an_answer_or_rejection_when_the_run_is_gone_reaches_the_agents_next_run(build, outcome, kw, shown):
    f = build
    qs = sorted(start(f), key=lambda a: a["payload"]["number"])
    q = qs[1]  # Q-2
    run = next(r for r in f.get("/runs").json()["items"] if r["agent_id"] == q["agent_id"])
    f.ok(f.post(f"/runs/{run['id']}/stop"))
    f.until(lambda: f.get(f"/runs/{run['id']}").json()["status"] != "running", "run stopped")
    f.ok(f.decide(q["id"], outcome, **kw))
    f.script.on["backend-dev"] = None  # the next run only reads its prompt
    f.ok(f.post("/runs", {"agent_id": q["agent_id"], "task_id": q["task_id"]}))

    def next_prompt():
        firsts = [t for role, t in f.script.calls if role == "backend-dev" and t.startswith("Task")]
        return firsts[1] if len(firsts) > 1 else None  # the first one is the run that asked

    prompt = f.until(next_prompt, "next run started")
    assert "Q-2" in prompt and "Which port?" in prompt and shown in prompt


def test_a_refused_batch_makes_no_question(build):
    f = build
    f.script.on["backend-dev"] = asker([item(), item(why="w" * 400)])
    f.c.app.state.runs.idle_nudge = True
    f.plan_and_approve_specs(PLAN1)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: any(getattr(c, "reply", "") for c in f.sdk.clients), "tool answered")
    assert open_qs(f) == []
