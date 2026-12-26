"""The rows that count a new Discovery round name who caused it: only a person's own act is booked as a person's."""

import pytest

from tests.test_autopilot_discovery import autonomous, flow, no_reminders, switch_on, talk  # noqa: F401
from tests.test_control_mcp import Mcp

PERSON, OUTSIDE = ("human", "po"), ("mcp", "orchestrator")


def lead_id(f):
    return f.sql("SELECT id FROM agent WHERE role_id = 'lead'")[0]["id"]


def rounds(f, after):
    return f.sql("SELECT id, actor_type, actor_id FROM audit_event WHERE action LIKE 'started discovery_%' AND id > ?"
                 " ORDER BY id", after)


def newest(f):
    return f.sql("SELECT COALESCE(MAX(id), 0) AS id FROM audit_event")[0]["id"]


def person_writes(f):
    f.ok(f.post("/discovery/messages", {"text": "One more thing."}), 202)


def outside_agent_writes(f):
    Mcp(f).ok("discovery_post", project_id="demo", text="One more thing.", to="both")


def person_sends_back(f):
    f.ok(f.post("/discovery/send-back", {"note": "Too wide"}), 201)


@pytest.mark.parametrize("act,who", [
    (person_writes, PERSON), (person_sends_back, PERSON), (outside_agent_writes, OUTSIDE),
], ids=lambda v: getattr(v, "__name__", ""))
def test_a_new_round_names_who_caused_it(flow, monkeypatch, act, who):
    f = flow
    talk(f)
    autonomous(f)
    switch_on(monkeypatch)
    before = newest(f)
    act(f)
    f.until(lambda: len(rounds(f, before)) >= 2, "a row for each role")
    assert [(r["actor_type"], r["actor_id"]) for r in rounds(f, before)[:2]] == [who, who]


def test_the_fix_round_of_the_lead_is_the_leads(flow, monkeypatch):
    f = flow

    async def says_not_yet(client, text, tools):
        if "Discovery verdict" in text:
            await tools.verdict_write(False, "Not yet.", ["Narrow it"])

    f.script.on["lead"] = says_not_yet
    autonomous(f)
    switch_on(monkeypatch)
    f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    noted = ("SELECT actor_type, actor_id FROM audit_event WHERE action LIKE 'started discovery_%'"
             " AND json_extract(detail, '$.note') IS NOT NULL ORDER BY id")
    f.until(lambda: len(f.sql(noted)) >= 2, "a fix round")
    want = ("agent", lead_id(f))
    assert [(r["actor_type"], r["actor_id"]) for r in f.sql(noted)[:2]] == [want, want]
