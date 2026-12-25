"""The stuck lines of Discovery: what a person reads when Discovery waits for them to act.

Each stuck line names the way out (Send back or Sign); a wrong one leaves the person waiting for nothing.
Pure function, no database, no clock: the same `next_actor` every view calls, on a state dict it reads directly.
"""

import pytest

from moshpit.flow.discovery_next import next_actor

BOTH = ["analyst", "architect"]


def st(stage, *, ready=(False, False), challenged=(False, False)):
    return {"stage": stage, "ba_ready": ready[0], "architect_ready": ready[1],
            "ba_challenged": challenged[0], "architect_challenged": challenged[1]}


# an open gate whose decider is not in the table ---------------------------------------------------------------

def test_an_open_gate_with_a_decider_the_table_does_not_know_is_unknown_and_never_you():
    """A mode GATE_DECIDERS does not know must not fall through to the human line: the person is told it is unknown."""
    res = next_actor(st("working"), BOTH, False, True, gate_decider="oracle")
    assert res == {"actor": "unknown", "text": "The Discovery gate has a decider moshpit does not know",
                   "can_act": False}


# both agents done but the stage did not move --------------------------------------------------------------------

@pytest.mark.parametrize("stage, ready, challenged", [
    ("working", (True, True), (False, False)),
    ("challenge", (True, True), (True, True)),
])
def test_both_agents_done_but_the_stage_did_not_move_is_a_stuck_line(stage, ready, challenged):
    """A crash between the two writes leaves both flags set and the stage where it was: the person gets the way out."""
    res = next_actor(st(stage, ready=ready, challenged=challenged), BOTH, False, False)
    assert res == {"actor": "human",
                   "text": "Stuck: both agents are done but the stage did not move. Waiting for you: Send back or Sign",
                   "can_act": True}


# a fix note that never arrived ---------------------------------------------------------------------------------

def test_one_lost_fix_note_names_only_the_role_that_lost_it():
    """The analyst lost its note; the line names the analyst only, not the architect that is still to act."""
    res = next_actor(st("working"), BOTH, False, False, lost=frozenset({"analyst"}))
    assert res == {"actor": "human",
                   "text": "Stuck: the analyst did not get the note. Waiting for you: Send back or Sign",
                   "can_act": True}


def test_a_lost_note_wins_over_not_running_for_the_same_role():
    """The analyst both lost its note and is not running: the line says the note never arrived, not that it stopped."""
    res = next_actor(st("working"), ["architect"], False, False, lost=frozenset({"analyst"}))
    assert res == {"actor": "human",
                   "text": "Stuck: the analyst did not get the note. Waiting for you: Send back or Sign",
                   "can_act": True}