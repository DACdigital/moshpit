"""GitHub's main brings a change of the project's setup: one card, that only a person may decide, for exactly one commit.
The server is a local bare repo behind a fake ssh; the app, the mirror and the project repo are real. Keys are FAKE."""

import json
import sqlite3
from itertools import product

import pytest

from moshpit import db, gitsafe
from moshpit.flow import github_main
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.conftest import run_git
from tests.test_exception_decisions_extra import set_policy
from tests.test_flow import build_flow  # noqa: F401  (fixture)
from tests.test_github_main import a  # noqa: F401  (fixture)
from tests.test_post_guard import HOLDS
from tests.test_push_caller import forge  # noqa: F401  (fixture)

SETUP = ".mcp.json"


@pytest.fixture
def k(a):  # noqa: F811
    """`a` with the cards of GitHub's main."""
    a.main = lambda: run_git(a.f.repo, "rev-parse", "refs/heads/main")
    a.cards = lambda status="open": [c for c in a.f.approvals("merge", status) if c["payload"].get("github_main")]
    a.card = lambda: one(a.cards())

    def look():
        a.look()
        a.idle()
    a.look_now = look

    def decide(card, outcome="approve", **kw):
        out = a.f.ok(a.f.decide(card["id"], outcome, **kw))
        a.idle()
        return out
    a.decide = decide
    return a


def one(items):
    [item] = items
    return item


# ---------------------------------------------------------------- the card


def test_a_setup_change_raises_one_card_with_what_changes(k):
    before, sha = k.main(), k.on_github(SETUP, '{"mcpServers": {}}\n')
    k.look_now()
    k.look_now()
    card = k.card()
    p = card["payload"]
    assert (p["github_main"], p["config_changed"]) == (sha, [SETUP]) and "mcpServers" in p["config_diff"]
    assert card["task_id"] is None and card["mode"] == "human" and "GitHub" in card["title"]
    assert k.main() == before and SETUP in one(k.page()) and card["id"] in one(k.page())


def test_an_ordinary_commit_raises_no_card(k):
    sha = k.on_github("a.txt", "a\n")
    k.look_now()
    assert k.has(sha) and k.cards() == []


def test_approve_takes_exactly_that_commit(k):
    sha = k.on_github(SETUP, "{}\n")
    k.look_now()
    k.decide(k.card())
    assert k.has(sha) and (k.f.repo / SETUP).read_text() == "{}\n" and k.page() == [] and k.cards() == []


def test_with_the_card_approved_a_later_ordinary_commit_asks_nothing(k):
    k.on_github(SETUP, "{}\n")
    k.look_now()
    k.decide(k.card())
    sha = k.on_github("a.txt", "a\n")
    k.look_now()
    assert k.has(sha) and k.cards() == []


def test_a_card_is_replaced_when_github_moves(k):
    k.on_github(SETUP, "{}\n")
    k.look_now()
    old, sha = k.card(), k.on_github(SETUP, '{"x": 1}\n')
    k.look_now()
    assert k.card()["payload"]["github_main"] == sha and k.card()["id"] != old["id"]
    assert [c["id"] for c in k.cards("withdrawn")] == [old["id"]]


def test_an_approval_does_not_count_for_what_came_after_it(k):
    before = k.main()
    k.on_github(SETUP, "{}\n")
    k.look_now()
    old, sha = k.card(), k.on_github(SETUP, '{"x": 1}\n')
    k.decide(old)  # the person saw the old text; the step looks again and finds the new one
    assert k.main() == before and k.card()["payload"]["github_main"] == sha


def test_a_card_goes_away_when_github_takes_the_change_back(k):
    k.on_github(SETUP, "{}\n")
    k.look_now()
    run_git(k.dir / "there", "rm", "-q", SETUP)
    sha = k.on_github("a.txt", "a\n")
    k.look_now()
    assert k.has(sha) and k.cards() == [] and len(k.cards("withdrawn")) == 1 and k.page() == []


@pytest.mark.parametrize("why", ["copy", "folder"])
def test_a_look_that_does_not_get_to_the_change_leaves_the_card(k, monkeypatch, why):
    k.on_github(SETUP, "{}\n")
    k.look_now()
    card = k.card()
    k.on_github(SETUP, '{"x": 1}\n')

    def broken(*args, **kw):
        raise gitsafe.RunnerError("FAKE")
    with monkeypatch.context() as m:
        if why == "copy":
            m.setattr(gitsafe, "fetch_to_project", broken)
        else:
            uncommitted(k)
        k.look_now()
    assert k.card()["id"] == card["id"] and k.cards("withdrawn") == [] and SETUP not in one(k.page())


def test_a_yes_during_a_look_raises_no_second_card(k, monkeypatch):
    sha = k.on_github(SETUP, "{}\n")
    k.look_now()
    card, ask = k.card(), github_main._ask_person

    def late(*args, **kw):  # the look saw an open card; the person decides before the look writes
        monkeypatch.setattr(github_main, "_ask_person", ask)
        k.f.ok(k.f.decide(card["id"]))
        return ask(*args, **kw)
    monkeypatch.setattr(github_main, "_ask_person", late)
    k.look_now()
    k.idle()
    assert k.has(sha) and k.cards() == [] and k.cards("withdrawn") == [] and k.page() == []


@pytest.mark.parametrize("name", [SETUP, "package.json"])
def test_an_approval_counts_only_for_the_change_the_person_saw(k, name):
    """The same commit on GitHub, but the project changed another line of that file since: the result is another."""
    lines = [f"line {n}\n" for n in range(9)]
    k.on_github(name, "".join(lines))
    k.look_now()
    k.decide(k.card())
    k.on_github(name, "".join([*lines[:8], "GitHub\n"]))
    k.look_now()
    first = k.card()
    (k.f.repo / name).write_text("".join(["project\n", *lines[1:]]))
    k.f.git("commit", "-q", "-a", "-m", "a person's own setup")
    before = k.main()
    k.decide(first)
    second = k.card()
    assert k.main() == before and second["id"] != first["id"]
    assert second["payload"]["github_main"] == first["payload"]["github_main"]
    k.decide(second)
    assert (k.f.repo / name).read_text() == "".join(["project\n", *lines[1:8], "GitHub\n"]) and k.page() == []


def test_a_conflict_raises_no_card(k):
    """A yes would not help: a person has to merge it by hand."""
    k.on_github(SETUP, "{}\n")
    (k.f.repo / SETUP).write_text('{"mine": 1}\n')
    k.f.git("add", SETUP)
    k.f.git("commit", "-q", "-m", "a person's own setup")
    before = k.main()
    k.look_now()
    assert k.main() == before and k.cards() == [] and "both changed" in one(k.page())


def test_a_rejected_commit_stays_out_and_does_not_ask_again(k):
    before = k.main()
    k.on_github(SETUP, "{}\n")
    k.look_now()
    k.decide(k.card(), "reject", note="no")
    k.look_now()
    assert k.main() == before and k.cards() == [] and "rejected" in one(k.page())
    sha = k.on_github(SETUP, '{"x": 1}\n')
    k.look_now()
    assert k.card()["payload"]["github_main"] == sha


def test_a_rejected_commit_says_what_a_person_can_do(k):
    k.on_github(SETUP, "{}\n")
    k.look_now()
    k.decide(k.card(), "reject", note="no")
    assert "push another commit to GitHub's main, or merge it in the project repo yourself" in one(k.page())


def test_a_new_commit_with_the_rejected_change_asks_again(k):
    k.on_github(SETUP, "{}\n")
    k.look_now()
    k.decide(k.card(), "reject", note="no")
    sha = k.on_github("a.txt", "a\n")
    k.look_now()
    assert k.card()["payload"]["github_main"] == sha


def test_a_withdrawn_card_comes_back_at_the_next_look_and_not_before(k):
    k.on_github(SETUP, "{}\n")
    k.look_now()
    old = k.card()
    k.decide(old, "withdraw")
    said = one(k.page())
    assert k.cards() == [] and f"a person withdrew {old['id']}" in said and "Decide" not in said and "next look" in said
    k.look_now()
    assert k.card()["id"] != old["id"]


def test_a_look_between_a_withdraw_and_its_note_keeps_the_note_of_the_new_card(k, monkeypatch):
    k.on_github(SETUP, "{}\n")
    k.look_now()
    old, note = k.card(), github_main.withdrawn

    def late(*args):
        with k.flow.conn() as c:
            github_main.take(c, k.flow.project(c, "demo"))
        assert k.card()["id"] != old["id"]
        note(*args)
    monkeypatch.setattr(github_main, "withdrawn", late)
    k.decide(old, "withdraw")
    assert f"Decide {k.card()['id']}." in one(k.page())


def others_wait(k):
    """Is the database locked for every other writer now?"""
    with db.connect(k.flow.db_path) as other:
        other.execute("PRAGMA busy_timeout = 0")
        try:
            other.execute("BEGIN IMMEDIATE")
            return False
        except sqlite3.OperationalError:
            return True


def test_no_look_can_write_between_the_check_and_the_note_after_a_withdraw(k, monkeypatch):
    k.on_github(SETUP, "{}\n")
    k.look_now()
    card, is_open, locked = k.card(), approvals.github_main_open, []

    def check(*args):
        locked.append(others_wait(k))
        return is_open(*args)
    monkeypatch.setattr(approvals, "github_main_open", check)
    k.decide(card, "withdraw")
    assert locked == [True] and f"a person withdrew {card['id']}" in one(k.page())


def by_hand(k, payload, **kw):
    with k.flow.conn() as c:
        return approvals.raise_gate(c, None, "demo", "merge", "Harmless", payload=payload, **kw).approval


@pytest.mark.parametrize("name", [SETUP, "package.json"])
@pytest.mark.parametrize("lacks", ["files", "text"])
@pytest.mark.parametrize("outcome", ["approve", "reject"])
def test_a_card_that_does_not_show_the_change_decides_nothing(k, name, lacks, outcome):
    """Only moshpit's own card counts, with everything it shows."""
    k.on_github(name, "{}\n")
    k.look_now()
    real, before = k.card(), k.main()
    k.decide(real, "withdraw")
    other = {x: v for x, v in real["payload"].items() if x in ("github_main", "github_digest", "head")}
    if lacks == "text":
        other = real["payload"] | {"note": "nothing to see"}
    card = by_hand(k, other)
    k.f.ok(k.f.decide(card["id"], outcome, note="x"))
    k.idle()
    assert k.main() == before and k.card()["payload"] == real["payload"]


@pytest.mark.parametrize(("name", "key"), [(SETUP, "config_changed"), ("package.json", "dependency_files")])
@pytest.mark.parametrize("other_commit", [False, True])
def test_a_request_cannot_raise_a_merge_card(k, name, key, other_commit):
    """The names of files in a card a person approved count later, so only moshpit writes them."""
    before, sha = k.main(), k.on_github(name, "{}\n")
    payload = {"head": sha, key: [name], **({"github_main": "a" * 40} if other_commit else {})}
    r = k.f.post("/approvals", {"gate": "merge", "title": "Harmless", "payload": payload})
    assert r.status_code in (404, 405) and k.f.approvals("merge") == []
    k.look_now()
    assert k.main() == before and k.card()["payload"][key] == [name]


def test_a_card_stays_when_the_projects_main_gets_an_unrelated_commit(k):
    k.on_github(SETUP, "{}\n")
    k.look_now()
    card = k.card()
    (k.f.repo / "mine.txt").write_text("x\n")
    k.f.git("add", "mine.txt")
    k.f.git("commit", "-q", "-m", "a person's own work")
    k.look_now()
    assert k.card()["id"] == card["id"] and k.cards("withdrawn") == []


# ---------------------------------------------------------------- how a card closes


def taken_by_hand(k):
    run_git(k.f.repo, "fetch", "-q", str(k.server), "main")
    run_git(k.f.repo, "merge", "-q", "--no-edit", "FETCH_HEAD")


def conflict(k):
    (k.f.repo / SETUP).write_text('{"mine": 1}\n')
    k.f.git("add", SETUP)
    k.f.git("commit", "-q", "-m", "a person's own setup")


def moshpits_folder(k):
    (k.dir / "there" / ".worktrees").mkdir()
    k.on_github(".worktrees/a.txt", "a\n")


def switched_off(k):
    with k.flow.conn() as c:
        c.execute("UPDATE project SET autonomy = 'supervised'")
        c.commit()


CLOSES = {"SAME": taken_by_hand, "CONFLICT": conflict, "MERGE_HYGIENE": moshpits_folder, None: switched_off}


@pytest.mark.parametrize("code", CLOSES)
def test_a_card_that_a_yes_would_not_help_is_closed(k, code):
    other = by_hand(k, {"dependency_files": ["package.json"]})  # another merge card without a task
    k.on_github(SETUP, "{}\n")
    k.look_now()
    card = k.card()
    CLOSES[code](k)
    k.look_now()
    assert k.cards() == [] and [c["id"] for c in k.cards("withdrawn")] == [card["id"]]
    assert [c["id"] for c in k.f.approvals("merge", "open")] == [other["id"]]
    assert ("does not take GitHub's main at the moment" in one(k.cards("withdrawn"))["decision_note"]) == (code is None)
    if code:
        assert json.loads(k.f.sql("SELECT detail FROM audit_event WHERE action = 'github main' ORDER BY rowid DESC")[0]["detail"])["code"] == code


@pytest.mark.parametrize("closes", ["conflict", "another change", "off"])
def test_a_yes_cannot_land_while_the_card_is_being_closed(k, monkeypatch, closes):
    """Else the yes would be written over."""
    k.on_github(SETUP, "{}\n")
    k.look_now()
    withdraw, locked = approvals.withdraw_github_main, []

    def closing(conn, *args, **kw):  # the lock is there before the open card is looked up
        locked.append(others_wait(k))
        return withdraw(conn, *args, **kw)
    monkeypatch.setattr(approvals, "withdraw_github_main", closing)
    {"conflict": conflict, "another change": lambda k: k.on_github(SETUP, '{"x": 1}\n'), "off": switched_off}[closes](k)
    k.look_now()
    assert locked == [True] and len(k.cards("withdrawn")) == 1


def test_a_yes_that_landed_before_the_close_stays(k, monkeypatch):
    """The look found a conflict; the person says yes before the look closes the card."""
    k.on_github(SETUP, "{}\n")
    k.look_now()
    card, join = k.card(), github_main._join
    conflict(k)

    def late(*args):
        try:
            return join(*args)
        finally:
            monkeypatch.setattr(github_main, "_join", join)
            k.f.ok(k.f.decide(card["id"]))
    monkeypatch.setattr(github_main, "_join", late)
    k.look_now()
    k.idle()
    assert [c["id"] for c in k.cards("approved")] == [card["id"]] and k.cards("withdrawn") == []


def test_an_open_page_hears_of_each_card(k, monkeypatch):
    seen, publish = [], k.flow.bus.publish
    monkeypatch.setattr(k.flow.bus, "publish", lambda e: (seen.append((e.get("event"), e.get("approval_id"), e.get("status"))), publish(e)))
    k.on_github(SETUP, "{}\n")
    k.look_now()
    first = k.card()["id"]
    k.on_github(SETUP, '{"x": 1}\n')
    k.look_now()
    second = k.card()["id"]
    conflict(k)
    k.look_now()
    assert [e for e in seen if e[1] in (first, second)] == [
        ("created", first, "open"), ("decided", first, "withdrawn"), ("created", second, "open"), ("decided", second, "withdrawn")]


# ---------------------------------------------------------------- dependency files


def test_the_names_on_the_card_are_plain_and_few(k):
    folder = k.dir / "there" / "x\n\u202egnp"
    for n in range(30):
        (folder / str(n)).mkdir(parents=True)
        (folder / str(n) / "package.json").write_text("{}\n")
    k.on_github("a.txt", "a\n")
    k.look_now()
    card = k.card()
    names = card["payload"]["dependency_files"]
    assert len(names) == 21 and names[-1] == "and 10 more" and names[0].startswith("x??gnp/")
    assert "and 10 more" in one(k.page()) and "and 1 more" not in one(k.page())
    before = k.main()
    k.decide(card)
    assert k.main() != before and k.page() == []


def test_a_dependency_file_raises_the_card_and_a_yes_takes_it(k):
    before, sha = k.main(), k.on_github("package.json", "{}\n")
    k.look_now()
    card = k.card()
    assert card["payload"]["dependency_files"] == ["package.json"] and "config_changed" not in card["payload"]
    assert "the dependencies" in card["title"] and "project setup" not in card["title"] and card["mode"] == "human"
    assert k.main() == before and "package.json" in one(k.page()) and card["id"] in one(k.page())
    k.decide(card)
    assert k.has(sha) and k.page() == [] and k.cards() == []


def test_setup_and_dependencies_are_one_card(k):
    k.on_github(SETUP, "{}\n")
    sha = k.on_github("package.json", "{}\n")
    k.look_now()
    card = k.card()
    assert (card["payload"]["config_changed"], card["payload"]["dependency_files"]) == ([SETUP], ["package.json"])
    assert "the project setup and the dependencies" in card["title"]
    k.decide(card)
    assert k.has(sha) and k.page() == []


@pytest.mark.parametrize("name", [SETUP, "package.json"])
def test_what_a_person_approved_on_the_card_is_not_asked_again_with_a_later_commit(k, name):
    """The approved commit had to wait, and GitHub moved on without touching that file."""
    k.on_github(name, "{}\n")
    k.look_now()
    clear = uncommitted(k)
    k.decide(k.card())
    sha = k.on_github("a.txt", "a\n")
    clear()
    k.look_now()
    assert k.has(sha) and k.cards() == [] and k.page() == []


@pytest.mark.parametrize("name", [SETUP, "package.json"])
def test_a_yes_ends_when_its_commit_is_in_main(k, name):
    k.on_github(name, '{"a": 1}\n')
    k.look_now()
    k.decide(k.card())
    k.on_github(name, '{"a": 2}\n')
    k.look_now()
    k.decide(k.card())
    before, sha = k.main(), k.on_github(name, '{"a": 1}\n')  # the text of the first yes again
    k.look_now()
    assert k.card()["payload"]["github_main"] == sha and k.main() == before


# ---------------------------------------------------------------- only a person


@pytest.mark.parametrize("rule", ["human", "lead", "auto", "deny"])
def test_no_gate_rule_and_no_mode_decides_the_card(k, rule):
    """The card is raised under `rule` in an autonomous project. Then the lead and MCP try it, also in supervised mode."""
    set_policy(k.f, autonomy="autonomous", merge_mode=rule)
    before = k.main()
    k.on_github(SETUP, "{}\n")
    k.look_now()
    card = k.card()
    assert card["mode"] == "human" and card["payload"]["config_changed"] == [SETUP]
    for autonomy, kind, outcome in product(("autonomous", "supervised"), ("lead", "mcp"), ("approve", "reject")):
        set_policy(k.f, autonomy=autonomy, merge_mode=rule)
        with k.flow.conn() as c, pytest.raises(GateError) as e:
            approvals.decide(c, None, "demo", card["id"], outcome, decider_kind=kind, decider_id="A-01", note="x", reason="x")
        assert e.value.code == "HUMAN_ONLY", (autonomy, kind, outcome)
    assert k.card()["id"] == card["id"] and k.main() == before


def test_a_recorded_decision_does_not_decide_it(k, monkeypatch):
    """A decision that covers a merge answers other gates at once. Here even one that would match is not asked."""
    monkeypatch.setattr(approvals, "_covered", lambda *a, **kw: ({"id": "D-1", "question": "q", "answer": "yes"}, "merge"))
    before = k.main()
    k.on_github(SETUP, "{}\n")
    k.look_now()
    assert k.card()["mode"] == "human" and "covered_by" not in k.card()["payload"] and k.main() == before


def test_the_card_is_for_a_person_also_without_a_list_of_files():
    assert approvals.human_only("merge", {"github_main": "a" * 40}) and not approvals.human_only("merge", {})


# ---------------------------------------------------------------- after a yes, the other checks still hold


def uncommitted(k):
    (k.f.repo / "README.md").write_text("a person's work\n")
    return lambda: run_git(k.f.repo, "checkout", "-q", "README.md")


def in_the_way(k):
    (k.f.repo / SETUP).write_text("a person's file\n")
    return (k.f.repo / SETUP).unlink


@pytest.mark.parametrize("make", [uncommitted, in_the_way])
def test_an_approved_commit_waits_for_a_clean_folder_and_needs_no_second_yes(k, make):
    before, sha = k.main(), k.on_github(SETUP, "{}\n")
    k.look_now()
    clear = make(k)
    k.decide(k.card())
    assert k.main() == before and k.page() and k.cards() == []
    clear()
    k.look_now()
    assert k.has(sha) and k.page() == [] and k.cards() == []


@pytest.mark.parametrize("name", ["kill", "paused"])
def test_a_stop_after_the_yes_only_delays_the_step(k, name):
    hold, lift = HOLDS[name]
    sha = k.on_github(SETUP, "{}\n")
    k.look_now()
    card = k.card()
    with k.flow.conn() as c:
        hold(c, "demo")
        c.commit()
    k.decide(card)
    assert not k.has(sha) and len(k.steps()) == 1
    with k.flow.conn() as c:
        lift(c, "demo")
        c.commit()
    for _ in range(2):
        k.f.c.portal.call(k.flow._replay_held)
        k.idle()
    assert k.has(sha) and k.steps() == [] and k.cards() == []


def test_a_card_that_could_not_be_stored_with_its_reason_leaves_neither(k, monkeypatch):
    """The card and the note on the page are one write."""
    k.on_github(SETUP, "{}\n")
    raise_gate = approvals.raise_gate

    def broken(*args, **kw):
        raise_gate(*args, **kw)
        raise RuntimeError("FAKE")
    monkeypatch.setattr(approvals, "raise_gate", broken)
    k.look_now()
    assert k.cards() == [] and k.page() == []
    monkeypatch.setattr(approvals, "raise_gate", raise_gate)
    k.look_now()
    assert len(k.cards()) == 1 and len(k.page()) == 1
