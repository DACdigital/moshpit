"""What discovery agents are told: short chat messages, questions in one batch, the architect keeps a draft roadmap."""

import pytest

from moshpit.flow import discovery
from moshpit.loader import load_definition
from moshpit.runs.manager import RULES_FOOTER
from moshpit.template import write_template

DISCOVERY_ROLES = ["analyst", "architect"]


@pytest.fixture
def definition(repo):
    write_template(repo, "demo", commit=False)
    return load_definition(repo)


def received(definition, role: str) -> str:
    """The system prompt text of a run: the role text, its rule sets and the footer."""
    r = definition.roles[role]
    rules = [definition.rule_sets[x] for x in r.rule_sets if x in definition.rule_sets]
    return "\n\n".join([r.prompt, *rules]) + RULES_FOOTER


@pytest.mark.parametrize("role", DISCOVERY_ROLES)
@pytest.mark.parametrize("needle", [
    "moshpit_ask_batch",
    "a few lines",
    "Never restate the brief",
    "no reminders",
    "call per turn",
    "Open questions",
])
def test_discovery_roles_get_the_batch_and_short_message_rules(definition, role, needle):
    assert needle in received(definition, role)


@pytest.mark.parametrize("role", DISCOVERY_ROLES)
@pytest.mark.parametrize("bad", ["plain text", "answers in the chat", "questions in the chat", "write them as plain"])
def test_no_discovery_role_is_told_to_ask_in_the_chat(definition, role, bad):
    assert bad not in received(definition, role)


def test_every_role_gets_the_short_message_rule(definition):
    for role in definition.roles:
        text = received(definition, role)
        assert "a few lines" in text, role
        assert "Never restate the brief" in text, role


def test_the_architect_keeps_the_roadmap_section(definition):
    text = received(definition, "architect")
    assert "moshpit_architecture_update" in text
    assert "scope or phases" in text
    assert "roadmap" in text


def test_the_question_bank_tells_the_agent_to_batch(repo):
    text = discovery.bank_text(None, ["generic"], "analyst")
    assert "moshpit_ask_batch" in text
