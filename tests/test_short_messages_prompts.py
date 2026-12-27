"""What discovery agents are told: short chat messages, questions in one batch, the architect keeps a draft roadmap."""

import pytest

from moshpit.flow import discovery
from moshpit.loader import load_definition
from moshpit.runs.manager import RULES_FOOTER, build_system_prompt, system_append
from moshpit.template import write_template

DISCOVERY_ROLES = ["analyst", "architect"]
# The short-message rule is stated once, in the footer every agent gets.
SHORT_RULE = ["Keep every chat message to a few lines", "Never restate the brief, the task or the sources", "no reminders"]
# The lines only a discovery role text carries: needle -> what it is.
ROLE_LINES = {
    "moshpit_ask_batch": "questions go in the batch tool",
    "call per turn": "one batch call per turn",
    "3 questions in Open questions": "the one-line chat note",
    "go on with your suggested answers": "do not wait for the answers",
}
ROADMAP_LINE = ("Whenever scope or phases come up, update the architecture section roadmap with "
                "moshpit_architecture_update (phases, short).")


@pytest.fixture
def definition(repo):
    write_template(repo, "demo", commit=False)
    return load_definition(repo)


def built(definition, role: str) -> str:
    """The system prompt of a run, from the manager's own assembly."""
    r = definition.roles[role]
    return build_system_prompt(r.prompt, "", [definition.rule_sets[x] for x in r.rule_sets if x in definition.rule_sets])


@pytest.mark.parametrize("needle", SHORT_RULE)
def test_the_footer_carries_the_short_message_rule(needle):
    assert needle in RULES_FOOTER


@pytest.mark.parametrize("needle", SHORT_RULE)
def test_every_role_gets_the_short_message_rule(definition, needle):
    for role in definition.roles:
        assert needle in built(definition, role), role


@pytest.mark.parametrize("needle", SHORT_RULE)
def test_the_short_message_rule_is_stated_once(definition, needle):
    copies = [definition.roles[r].prompt for r in definition.roles] + list(definition.rule_sets.values())
    assert not [c for c in copies if needle in c]


@pytest.mark.parametrize("role", DISCOVERY_ROLES)
@pytest.mark.parametrize("needle", ROLE_LINES)
def test_each_discovery_role_text_has_its_batch_lines(definition, role, needle):
    assert needle in definition.roles[role].prompt, ROLE_LINES[needle]
    assert needle in built(definition, role)


@pytest.mark.parametrize("role", DISCOVERY_ROLES)
@pytest.mark.parametrize("bad", ["plain text", "answers in the chat", "questions in the chat", "end your turn"])
def test_no_discovery_role_is_told_to_ask_in_the_chat(definition, role, bad):
    assert bad not in built(definition, role)


# The questions are split by subject: a role cannot read the other role's list.
ANALYST_SUBJECTS = "goal, metric, owner, users, scope, acceptance, pre-work, business rules, law, privacy and money"
ARCHITECT_SUBJECTS = "technical limits, existing systems, data, access, quality targets, deployment and running it"


@pytest.mark.parametrize("role, needle", [
    ("analyst", f"Yours are the {ANALYST_SUBJECTS}."),
    ("analyst", f"The architect asks only about {ARCHITECT_SUBJECTS}; do not ask those."),
    ("architect", f"Ask only about {ARCHITECT_SUBJECTS}."),
    ("architect", f"The analyst covers the {ANALYST_SUBJECTS}; do not ask those."),
])
def test_the_questions_are_split_by_subject(definition, role, needle):
    assert needle in built(definition, role)


@pytest.mark.parametrize("role", DISCOVERY_ROLES)
def test_no_discovery_role_is_told_to_read_a_list_it_cannot_read(definition, role):
    assert "in the Open questions list" not in built(definition, role)


@pytest.mark.parametrize("ptype", discovery.read_bank(), ids=lambda t: t["id"])
def test_the_question_bank_gives_each_group_and_question_to_one_role(ptype):
    groups = [{g["group"] for g in ptype[role]} for role in DISCOVERY_ROLES]
    asked = [q for role in DISCOVERY_ROLES for g in ptype[role] for q in g["questions"]]
    assert not groups[0] & groups[1]
    assert len(asked) == len(set(asked))
    assert {"budget", "privacy"} <= groups[0]  # money and law are the analyst's


def test_the_designer_role_text_asks_for_one_page_without_a_user_interface(definition):
    text = definition.roles["designer"].prompt
    assert "A product without a user interface gets one page in total" in text
    assert "one page per command" not in text


def test_the_footer_names_no_batch_tool():
    assert "moshpit_ask_batch" not in RULES_FOOTER


def test_the_architect_keeps_the_roadmap_section(definition):
    assert ROADMAP_LINE in built(definition, "architect")


def test_the_prompt_is_role_text_additions_rules_and_footer_in_order():
    assert build_system_prompt("ROLE", "ADD", ["R1", "R2"]) == "ROLE\n\nADD\n\nR1\n\nR2" + RULES_FOOTER
    assert build_system_prompt("ROLE", "", []) == "ROLE" + RULES_FOOTER


@pytest.mark.parametrize("ptype", [t["id"] for t in discovery.read_bank(None)])
@pytest.mark.parametrize("role", DISCOVERY_ROLES)
def test_the_question_bank_tells_the_agent_to_batch(ptype, role):
    assert "moshpit_ask_batch" in discovery.bank_text(None, [ptype], role)


@pytest.mark.parametrize(("mode", "allow", "told"), [
    ("build", ["Read", "Edit", "Write"], True), ("build", ["Write(*.py)"], True), ("build", ["Read", "Bash"], False),
    ("build", ["Edit(docs/**)"], False), ("plan", ["Read", "Edit"], False)])
def test_a_role_that_may_edit_is_told_what_to_do_when_an_edit_is_refused(mode, allow, told):
    text = system_append({"prompt": "ROLE"}, {"prompt_additions": ""}, {"mode": mode, "tools": {"allow": allow}}, [])
    assert ("a person has to make the change" in text) is told
