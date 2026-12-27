"""After the signature the analyst and the architect no longer write the brief and the architecture."""

import pytest

from moshpit.flow import discovery
from moshpit.gates.errors import GateError
from tests.test_flow import flow  # noqa: F401

WRITES = [("A-02", "brief", "scope"), ("A-12", "architecture", "decisions")]
NEW = "Card payments too."


def sign(f):
    """Fill both documents and approve the Discovery gate; return the gate's id."""
    for sections in discovery.DOCS.values():
        for key, (_, required) in sections.items():
            if required:
                f.ok(f.c.put(f.p + f"/discovery/sections/{key}", json={"text": f"{key} text", "complete": True}))
    aid = f.ok(f.post("/discovery/sign"), 201)["approval"]["id"]
    f.ok(f.decide(aid))
    return aid


def write(f, agent_id, doc, section, text=NEW, complete=None):
    return f.c.portal.call(f.c.app.state.flow.doc_update, "demo", agent_id, doc, section, text, complete)


def text_of(f, doc, section):
    return discovery.read_sections(f.repo, doc)[section]


def refused(f, *args, **kwargs):
    with pytest.raises(GateError) as e:
        write(f, *args, **kwargs)
    assert e.value.code == "BRIEF_SIGNED"


def test_signed_documents_change_only_through_the_lead(flow):
    aid = sign(flow)

    for agent_id, doc, section in WRITES:
        refused(flow, agent_id, doc, section)
        refused(flow, agent_id, doc, section, text=None, complete=False)  # the flag alone is a write too
        assert text_of(flow, doc, section) == f"{section} text"
    assert {r["complete"] for r in flow.sql("SELECT complete FROM brief_section")} == {1}

    flow.c.portal.call(flow.c.app.state.flow.brief_amend, "demo", "A-01", aid, "scope", NEW)
    assert text_of(flow, "brief", "scope") == NEW


def test_a_signature_taken_back_opens_the_documents_again(flow):
    aid = sign(flow)
    refused(flow, *WRITES[0])
    with flow.c.app.state.flow.conn() as c:  # only a signature that an agent gave can be taken back
        c.execute("UPDATE approval SET decider_kind = 'lead' WHERE project_id = 'demo' AND id = ?", (aid,))
        c.commit()

    flow.ok(flow.post(f"/approvals/{aid}/reverse", {"note": "not yet"}))

    for agent_id, doc, section in WRITES:
        write(flow, agent_id, doc, section)
        assert text_of(flow, doc, section) == NEW
