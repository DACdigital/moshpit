"""The first-line verdict parser behind the agent-review workflow, and the workflow's security shape."""

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "agent_review_verdict.py"
WORKFLOW = ROOT / ".github" / "workflows" / "agent-review.yml"

_spec = importlib.util.spec_from_file_location("agent_review_verdict", SCRIPT)
assert _spec and _spec.loader
verdict = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verdict)

APPROVE = ("success", "approved round 3 (Opus)")
CHANGES = ("failure", "round 2: changes requested")

CASES = [
    ("approve", "Round 3 (Opus): approve", APPROVE),
    ("changes requested", "Round 2 (Sonnet): changes requested", CHANGES),
    ("approve, body continues", "Round 3 (Opus): approve\n\nNo findings.", APPROVE),
    ("changes, findings follow", "Round 2 (Sonnet): changes requested\nhigh: x (a.py:1), fix y", CHANGES),
    ("CRLF line ending", "Round 3 (Opus): approve\r\nmore", APPROVE),
    ("model with dot and dash", "Round 10 (opus-4.5): approve", ("success", "approved round 10 (opus-4.5)")),
    ("extra text after approve", "Round 3 (Opus): approve, merge next", None),
    ("extra text after changes", "Round 2 (Sonnet): changes requested!", None),
    ("trailing space", "Round 3 (Opus): approve ", None),
    ("trailing tab", "Round 3 (Opus): approve\t", None),
    ("lowercase round", "round 3 (Opus): approve", None),
    ("uppercase verdict", "Round 3 (Opus): APPROVE", None),
    ("mixed case verdict", "Round 3 (Opus): Changes Requested", None),
    ("leading space", " Round 3 (Opus): approve", None),
    ("leading newline", "\nRound 3 (Opus): approve", None),
    ("leading tab", "\tRound 3 (Opus): approve", None),
    ("verdict on second line", "Looks good.\nRound 3 (Opus): approve", None),
    ("verdict on second line after blank", "\n\nRound 3 (Opus): approve", None),
    ("Round x", "Round x (Opus): approve", None),
    ("Round empty", "Round  (Opus): approve", None),
    ("Round negative", "Round -1 (Opus): approve", None),
    ("Round with sign", "Round +1 (Opus): approve", None),
    ("Round too many digits", "Round 1234567 (Opus): approve", None),
    ("non-ASCII digits", "Round \u0663 (Opus): approve", None),
    ("model two words", "Round 3 (Opus 5): approve", None),
    ("model empty", "Round 3 (): approve", None),
    ("model too long", "Round 3 (" + "m" * 33 + "): approve", None),
    ("command substitution in model", "Round 3 ($(id)): approve", None),
    ("backticks in model", "Round 3 (`id`): approve", None),
    ("command substitution after verdict", "Round 3 (Opus): approve $(id)", None),
    ("backticks after verdict", "Round 3 (Opus): approve `id`", None),
    ("semicolon injection", "Round 3 (Opus): approve; rm -rf /", None),
    ("quote injection", 'Round 3 (Opus"): approve', None),
    ("newline inside model", "Round 3 (Op\nus): approve", None),
    ("newline before verdict", "Round 3 (Opus):\napprove", None),
    ("empty body", "", None),
    ("only a newline", "\n", None),
    ("verdict word only", "approve", None),
    ("no space after colon", "Round 3 (Opus):approve", None),
    ("two spaces after colon", "Round 3 (Opus):  approve", None),
    ("changes requested, one word", "Round 3 (Opus): changes-requested", None),
]


@pytest.mark.parametrize(("body", "expected"), [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_parse(body, expected):
    assert verdict.parse(body) == expected


def test_description_is_capped():
    state, description = verdict.parse("Round 999999 (" + "m" * 32 + "): approve")
    assert state == "success"
    assert len(description) <= verdict.MAX_DESCRIPTION


def _run(body: str) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "BODY": body}
    return subprocess.run([sys.executable, "-I", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)


def test_cli_prints_state_and_description():
    r = _run("Round 4 (Opus): approve\nmore")
    assert (r.returncode, r.stdout) == (0, "success\tapproved round 4 (Opus)\n")


def test_cli_no_verdict_prints_nothing():
    r = _run("Round 4 (Opus): approve $(id)")
    assert (r.returncode, r.stdout) == (1, "")


def test_cli_without_body_is_no_verdict():
    r = subprocess.run([sys.executable, "-I", str(SCRIPT)], env={"PATH": os.environ["PATH"]}, capture_output=True,
                       text=True, timeout=30)
    assert (r.returncode, r.stdout) == (1, "")


# --- the workflow's security shape -------------------------------------------------------------------------------

def _workflow_lines() -> list[str]:
    return WORKFLOW.read_text().splitlines()


def test_workflow_denies_all_permissions_at_top_level():
    assert re.search(r"^permissions: \{\}\s*$", WORKFLOW.read_text(), re.M)


def test_workflow_job_permissions_are_minimal():
    granted = set()
    for i, line in enumerate(_workflow_lines()):
        if re.match(r"^    permissions:\s*$", line):
            for nxt in _workflow_lines()[i + 1:]:
                m = re.match(r"^      ([a-z-]+): (\w+)\s*$", nxt)
                if not m:
                    break
                granted.add(m.groups())
    assert granted == {("statuses", "write"), ("pull-requests", "read")}


def test_workflow_has_no_checkout_no_target_trigger_no_third_party_action():
    text = WORKFLOW.read_text()
    assert "pull_request_target" not in text
    assert "checkout" not in text
    assert not re.search(r"^\s*-?\s*uses:", text, re.M)
    assert "workflow_run" not in text


def test_workflow_only_triggers_on_the_three_events():
    text = WORKFLOW.read_text()
    on = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.findall(r"^  ([a-z_]+):", on, re.M) == ["pull_request", "pull_request_review", "issue_comment"]


UNTRUSTED = re.compile(r"github\.(event\.(comment|review|issue|pull_request)\.(body|title|user|head\.ref|head\.label)"
                       r"|head_ref)")


def test_untrusted_text_never_reaches_a_run_block():
    in_run = False
    for line in _workflow_lines():
        if re.match(r"^\s+run: ", line) or re.match(r"^\s+run:\s*\|", line):
            in_run = True
        elif in_run and re.match(r"^\s{0,8}\S", line) and not line.startswith(" " * 10):
            in_run = False
        if in_run:
            assert "${{" not in line, line
    # the body is only ever read into env
    for line in _workflow_lines():
        if UNTRUSTED.search(line):
            assert re.match(r"^\s+BODY: \$\{\{ [^}]*\}\}\s*$", line) or line.lstrip().startswith(("if:", "&&", "||", "#")) \
                or "author_association" in line or "head.repo.full_name" in line, line
