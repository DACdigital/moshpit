"""A rule that names any accepted spelling of a restore holds for every spelling. A file of its own: each row is a
whole run, and one test file has a time limit in the fail-to-pass check."""

import threading

import pytest

from moshpit.workers.claude import PermissionResultAllow
from tests.test_accepted_test_command import calls
from tests.test_flow import build_flow  # noqa: F401  (a fixture)
from tests.test_harmless_commands import role_tools, rule, with_file
from tests.waiting import until

SPELLINGS = ["git checkout index.js", "git checkout -- index.js", "git restore index.js", "git restore -- index.js"]


@pytest.mark.parametrize("call", SPELLINGS)
@pytest.mark.parametrize("named", SPELLINGS)
@pytest.mark.parametrize("kind", ["deny", "lead", "role"])
def test_a_rule_on_any_spelling_of_a_restore_holds_for_every_spelling(build_flow, kind, named, call):  # noqa: F811
    def change(f):
        with_file(f)
        if kind != "role":
            rule(kind, f"Bash({named})")(f)

    early = role_tools("deny", f'["Bash({named})"]') if kind == "role" else None  # a run reads its role at its start
    release = threading.Event()
    answer, cards = calls(build_flow, {"command": call}, change, early, release=release)
    until(lambda: answer or cards(), "asked or answered")
    assert cards() or not isinstance(answer[0], PermissionResultAllow)
    # An open card or a live run keeps the close of the app waiting for seconds, in each row of the table.
    for card in cards():
        build_flow.post(f"/approvals/{card['id']}/decide", {"outcome": "reject"})
    release.set()


@pytest.mark.parametrize("named", ["git restore index.js *", "git restore index.js:*"])
@pytest.mark.parametrize("kind", ["deny", "lead", "role"])
def test_a_rule_that_also_covers_the_bare_command_holds_for_another_spelling(build_flow, kind, named):  # noqa: F811
    def change(f):
        with_file(f)
        if kind != "role":
            rule(kind, f"Bash({named})")(f)

    early = role_tools("deny", f'["Bash({named})"]') if kind == "role" else None
    release = threading.Event()
    answer, cards = calls(build_flow, {"command": "git checkout index.js"}, change, early, release=release)
    until(lambda: answer or cards(), "asked or answered")
    assert cards() or not isinstance(answer[0], PermissionResultAllow)
    for card in cards():
        build_flow.post(f"/approvals/{card['id']}/decide", {"outcome": "reject"})
    release.set()
