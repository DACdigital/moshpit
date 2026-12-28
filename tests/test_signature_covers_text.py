"""A signature covers the text its signer read: every way to approve the Discovery gate sends a fingerprint of the
brief and the architecture, and it is refused when the text is another one now."""

import asyncio
import re
import sqlite3

from moshpit.digest import READ_LIMIT
from moshpit.flow import discovery
from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from tests.test_brief_amend_source import watch_the_lock
from tests.test_flow import flow  # noqa: F401
from tests.waiting import until

NEW = "Card payments too."


def open_gate(f, ready=False, autonomy=None):
    """Fill both documents and raise the Discovery gate; return its id. `ready`: with a ready verdict, so that an
    agent may decide it too."""
    service = f.c.app.state.flow
    if autonomy:
        with service.conn() as c:
            set_autonomy(c, service.bus, "demo", autonomy, actor_id="alex")
    if ready:
        with service.conn() as c:
            discovery.set_state(c, service.project(c, "demo"), service.bus, stage="ready",
                                verdict={"best": True, "summary": "Good.", "tradeoffs": []})
    for sections in discovery.DOCS.values():
        for key, (_, required) in sections.items():
            if required:
                edit(f, key, f"{key} text")
    return f.ok(f.post("/discovery/sign"), 201)["approval"]["id"]


def edit(f, key, text):
    f.ok(f.c.put(f.p + f"/discovery/sections/{key}", json={"text": text, "complete": True}))


def shown(f):
    return f.get("/discovery").json()["fingerprint"]


def approve(f, aid, **body):
    return f.post(f"/approvals/{aid}/decide", {"outcome": "approve", **body})


def estimate(f, title="Search", hours=8):
    service = f.c.app.state.flow
    task = {"id": "E1-T1", "title": title, "role": "backend-dev", "hours": hours, "priority": "must",
            "input": "brief", "output": "code"}
    with service.conn() as c:
        discovery.write_estimate(c, service.bus, service.project(c, "demo"),
                                 {"epics": [{"id": "E1", "title": "MVP", "tasks": [task]}]},
                                 actor_type="human", actor_id="alex")


def refusal(response):
    assert response.status_code == 409, response.text
    return response.json()["error"]


def status(f, aid):
    return f.get(f"/approvals/{aid}").json()["status"]


def refused_by_mcp(m, **call):
    error, said = m.call("decide", **call)
    assert error, said
    return said


def test_no_fingerprint_is_no_signature(flow):
    aid = open_gate(flow)

    error = refusal(approve(flow, aid))

    assert error["code"] == "NOT_READ" and "Discovery page" in error["message"]
    assert status(flow, aid) == "open"


def test_text_changed_after_the_read_is_named_and_not_signed(flow):
    aid = open_gate(flow)
    seen = shown(flow)
    edit(flow, "scope", NEW)
    edit(flow, "costs", "Hosting only.")  # a section that had no text

    error = refusal(approve(flow, aid, seen=seen))

    assert error["code"] == "TEXT_CHANGED"
    assert "The text changed since you opened it. Read it again." in error["message"]
    assert "Scope" in error["message"] and "Non-personnel costs" in error["message"] and "Goal" not in error["message"]
    assert status(flow, aid) == "open"
    flow.ok(approve(flow, aid, seen=shown(flow)))
    assert status(flow, aid) == "approved"


def test_reject_and_withdraw_need_no_fingerprint(flow):
    aid = open_gate(flow)

    flow.ok(flow.post(f"/approvals/{aid}/decide", {"outcome": "withdraw"}))

    assert status(flow, aid) == "withdrawn"


def test_no_writer_gets_in_between_the_check_and_the_signature(flow, monkeypatch):
    aid = open_gate(flow)
    seen = shown(flow)
    looked, real = [], discovery.changed_since
    path = flow.sql("PRAGMA database_list")[0]["file"]

    def watched(repo, read):
        other = sqlite3.connect(path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            looked.append("another writer got in")
        except sqlite3.OperationalError:
            looked.append("locked")
        finally:
            other.close()
        return real(repo, read)

    monkeypatch.setattr(discovery, "changed_since", watched)
    flow.ok(approve(flow, aid, seen=seen))

    assert looked == ["locked"]


def test_the_lead_signs_only_the_text_it_read(flow):
    """An autonomous project: the lead reads the gate whole, then decides, with no person."""
    said = {}
    aid = open_gate(flow, ready=True, autonomy="autonomous")
    assert flow.get(f"/approvals/{aid}").json()["mode"] == "lead"

    async def decide(tools, step):
        try:
            said[step] = await tools.decide(aid, "approve", "all checks pass")
        except GateError as e:
            said[step] = e.code, e.message

    async def lead(client, text, tools):
        if "Sign?" not in text:
            return
        await decide(tools, "unread")
        await tools.approval_read(aid)
        await asyncio.to_thread(edit, flow, "scope", NEW)  # off the loop the request runs on
        await decide(tools, "stale")
        said["read"] = await tools.approval_read(aid)
        await decide(tools, "again")

    flow.script.on["lead"] = lead
    flow.c.portal.call(flow.c.app.state.runs.start_lead, "demo", "Sign?")
    until(lambda: "again" in said, "the lead's calls", observe=lambda: said)

    assert said["unread"][0] == "NOT_READ" and f"moshpit_approval_read({aid})" in said["unread"][1]
    assert said["stale"][0] == "TEXT_CHANGED" and "Scope" in said["stale"][1]
    assert "goal text" in said["read"] and NEW in said["read"]
    assert status(flow, aid) == "approved"


def test_the_control_api_signs_with_the_fingerprint_of_what_it_returned(flow):
    from tests.test_control_mcp import Mcp

    aid = open_gate(flow, ready=True)
    flow.ok(flow.c.put(flow.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    m = Mcp(flow)
    got = m.ok("get_approval", project_id="demo", approval_id=aid)
    call = dict(project_id="demo", approval_id=aid, outcome="approve", reason="checked")
    assert "get_approval" in refused_by_mcp(m, **call)
    edit(flow, "scope", NEW)
    assert "Scope" in refused_by_mcp(m, **call, seen=got["seen"])
    again = m.ok("get_approval", project_id="demo", approval_id=aid)
    assert NEW in again["documents"]
    m.ok("decide", **call, seen=again["seen"])

    assert status(flow, aid) == "approved"


def test_documents_that_cannot_be_read_are_not_signed(flow):
    aid = open_gate(flow)
    seen = shown(flow)
    (flow.repo / ".moshpit/discovery/brief.md").write_bytes(b"\xff\xfe not text")

    r = approve(flow, aid, seen=seen)

    assert r.status_code == 422 and r.json()["error"]["code"] == "DOCS_UNREADABLE"
    assert status(flow, aid) == "open"


def test_a_persons_edit_cannot_land_between_the_check_and_the_signature(flow, monkeypatch):
    looked = watch_the_lock(monkeypatch, "update_section")

    edit(flow, "goal", "One search.")

    assert looked == ["locked"]  # the edit holds the lock the signature takes too


def test_a_lead_that_read_only_parts_of_a_long_gate_has_not_read_it(flow):
    said = {}
    aid = open_gate(flow, ready=True, autonomy="autonomous")
    for key in ("goal", "scope", "requirements", "users", "acceptance"):
        edit(flow, key, f"{key} " + "long " * 3000)

    async def lead(client, text, tools):
        if "Sign?" not in text:
            return
        first = await tools.approval_read(aid)
        whole = READ_LIMIT + int(re.search(r"\((\d+) more characters", first)[1])
        await tools.approval_read(aid, offset=whole - 100)  # the end alone: the middle was never read
        try:
            await tools.decide(aid, "approve", "all checks pass")
        except GateError as e:
            said["partly"] = e.code
        for offset in range(READ_LIMIT, whole, READ_LIMIT):
            await tools.approval_read(aid, offset=offset)
        await tools.decide(aid, "approve", "all checks pass")
        said["whole"] = True

    flow.script.on["lead"] = lead
    flow.c.portal.call(flow.c.app.state.runs.start_lead, "demo", "Sign?")
    until(lambda: "whole" in said, "the lead's calls", observe=lambda: said)

    assert said["partly"] == "NOT_READ" and status(flow, aid) == "approved"


def test_only_the_discovery_gate_comes_with_the_documents(flow):
    from tests.test_control_mcp import Mcp

    service = flow.c.app.state.flow
    with service.conn() as c:
        other = approvals.raise_gate(c, service.bus, "demo", "risky", "Run it?", role="backend-dev").approval["id"]

    got = Mcp(flow).ok("get_approval", project_id="demo", approval_id=other)

    assert "seen" not in got and "documents" not in got


def test_an_estimate_that_appears_or_changes_after_the_read_is_not_signed(flow):
    aid = open_gate(flow)
    seen = shown(flow)  # no estimate yet is a state too
    estimate(flow)

    assert "Changed: Estimate." in refusal(approve(flow, aid, seen=seen))["message"]
    seen = shown(flow)
    estimate(flow, hours=40)
    assert "Changed: Estimate." in refusal(approve(flow, aid, seen=seen))["message"]
    flow.ok(approve(flow, aid, seen=shown(flow)))


def test_an_estimate_that_cannot_be_read_is_not_signed(flow):
    aid = open_gate(flow)
    estimate(flow)
    seen = shown(flow)
    (flow.repo / ".moshpit/discovery/estimate.yaml").write_text("epics: [")

    r = approve(flow, aid, seen=seen)

    assert r.status_code == 422 and r.json()["error"]["code"] == "DOCS_UNREADABLE"
    assert status(flow, aid) == "open"


def test_the_lead_and_the_control_api_read_the_estimate_they_sign(flow):
    from tests.test_control_mcp import Mcp

    aid = open_gate(flow, ready=True, autonomy="autonomous")
    m = Mcp(flow)
    assert "No estimate yet" in m.ok("get_approval", project_id="demo", approval_id=aid)["documents"]
    estimate(flow, title="Search the mail")
    said = {}

    async def lead(client, text, tools):
        if "Sign?" not in text:
            return
        said["read"] = await tools.approval_read(aid)
        await asyncio.to_thread(estimate, flow, "Search the mail", 40)
        try:
            await tools.decide(aid, "approve", "all checks pass")
        except GateError as e:
            said["stale"] = e.message

    flow.script.on["lead"] = lead
    flow.c.portal.call(flow.c.app.state.runs.start_lead, "demo", "Sign?")
    until(lambda: "stale" in said, "the lead's calls", observe=lambda: said)

    assert "Search the mail" in said["read"] and "Changed: Estimate." in said["stale"]
    got = m.ok("get_approval", project_id="demo", approval_id=aid)
    assert "Search the mail" in got["documents"] and "estimate" in got["seen"]


def test_parts_of_two_texts_do_not_add_up_to_a_read(flow):
    said = {}
    aid = open_gate(flow, ready=True, autonomy="autonomous")
    for key in ("goal", "scope", "requirements"):
        edit(flow, key, f"{key} " + "long " * 3000)

    async def lead(client, text, tools):
        if "Sign?" not in text:
            return
        first = await tools.approval_read(aid)
        whole = READ_LIMIT + int(re.search(r"\((\d+) more characters", first)[1])
        await asyncio.to_thread(edit, flow, "goal", "goal " + "news " * 3000)  # the same length
        for offset in range(READ_LIMIT, whole, READ_LIMIT):
            await tools.approval_read(aid, offset=offset)
        try:
            await tools.decide(aid, "approve", "all checks pass")
            said["decided"] = "signed"
        except GateError as e:
            said["decided"] = e.code

    flow.script.on["lead"] = lead
    flow.c.portal.call(flow.c.app.state.runs.start_lead, "demo", "Sign?")
    until(lambda: "decided" in said, "the lead's calls", observe=lambda: said)

    assert said["decided"] == "NOT_READ" and status(flow, aid) == "open"


def test_the_digest_sends_the_signer_to_the_read_that_counts(flow):
    from moshpit.digest import lead_prompt

    aid = open_gate(flow, ready=True, autonomy="autonomous")
    with flow.c.app.state.flow.conn() as c:
        text = lead_prompt(c, "demo")
    line = next(line for line in text.splitlines() if line.startswith(f"- {aid} ") or f"{aid} [phase]" in line)

    assert f"read it to the end with moshpit_approval_read({aid}) before you approve" in line
    assert "brief.md" not in line and "Read tool" not in line
    assert flow.get(f"/approvals/{aid}").json()["title"] == "Sign the brief, architecture and estimate"


def test_a_person_gets_the_print_of_the_section_they_saved(flow):
    open_gate(flow)

    saved = flow.ok(flow.c.put(flow.p + "/discovery/sections/scope", json={"text": NEW}))

    assert saved["fingerprint"] == {"scope": shown(flow)["scope"]}


def test_a_save_answers_with_the_print_of_the_sent_text_not_of_a_later_write(flow, monkeypatch):
    open_gate(flow)
    real = discovery.update_section

    def overwritten(conn, bus, project, section, text=None, complete=None, **kw):
        real(conn, bus, project, section, text, complete, **kw)
        return real(conn, bus, project, section, "Another writer's text.", None, **kw)

    monkeypatch.setattr(discovery, "update_section", overwritten)

    saved = flow.ok(flow.c.put(flow.p + "/discovery/sections/scope", json={"text": NEW}))

    assert saved["fingerprint"] == discovery.print_of({"scope": NEW})
