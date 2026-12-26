"""The first-line verdict parser behind the agent-review workflow, and the workflow's security properties."""

import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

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


def test_longest_description_fits_the_github_limit():
    # the regex bounds the round (6 digits) and the model (32 chars), so no truncation is needed; GitHub allows 140
    state, description = verdict.parse("Round 999999 (" + "m" * 32 + "): approve")
    assert state == "success"
    assert len(description) <= 140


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


# --- the workflow's security properties --------------------------------------------------------------------------
# The workflow is parsed with yaml.safe_load. ONE table pins every property per job; a change to any of them
# (a dropped check, a wider permission, a new trigger, text interpolated into a script) fails a row.

def _workflow() -> dict[str, Any]:
    doc = yaml.safe_load(WORKFLOW.read_text())
    doc["triggers"] = doc.pop(True) if True in doc else doc.pop("on")  # YAML 1.1 reads the key `on` as True
    return doc


def _clauses(expr: str) -> set[str]:
    return {" ".join(c.split()) for c in expr.split("&&")}


def _association_list(expr: str) -> list[str] | None:
    m = re.search(r"contains\(fromJSON\('(\[[^']*\])'\), github\.event\.review\.author_association\)", expr)
    return json.loads(m.group(1)) if m else None


def _first_index(steps: list[dict[str, Any]], needle: str) -> int:
    return next(i for i, s in enumerate(steps) if needle in s.get("run", ""))


def _expressions_outside_trusted_places(node: Any) -> list[str]:
    """Every `${{` in a job outside env, if, outputs and concurrency: that is, in run scripts, names, with-blocks."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key not in ("env", "if", "concurrency", "outputs"):
                found += _expressions_outside_trusted_places(value)
    elif isinstance(node, list):
        for item in node:
            found += _expressions_outside_trusted_places(item)
    elif isinstance(node, str) and "${{" in node:
        found.append(node)
    return found


def _observed() -> dict[tuple[str, str], Any]:
    wf = _workflow()
    jobs = wf["jobs"]
    out: dict[tuple[str, str], Any] = {
        ("workflow", "permissions"): wf.get("permissions", "MISSING"),
        ("workflow", "triggers"): set(wf["triggers"]),
        ("workflow", "pull_request.types"): wf["triggers"]["pull_request"]["types"],
        ("workflow", "pull_request_review.types"): wf["triggers"]["pull_request_review"]["types"],
        ("workflow", "env"): wf.get("env"),
        ("workflow", "jobs"): set(jobs),
        ("workflow", "checkout"): "checkout" in WORKFLOW.read_text(),
    }
    for name, job in jobs.items():
        steps = job["steps"]
        envs = [s.get("env", {}) for s in steps]
        run = "\n".join(s.get("run", "") for s in steps)
        expr = job.get("if", "")
        out |= {
            (name, "permissions"): job.get("permissions", "MISSING"),
            (name, "if_clauses"): _clauses(expr) if name != "verdict" else {" ".join(expr.split())},
            (name, "association_list"): _association_list(expr),
            (name, "job_env"): job.get("env"),
            (name, "step_count"): len(steps),
            (name, "if_mentions_association"): "author_association" in expr,
            (name, "step_ifs"): [s.get("if") for s in steps],
            (name, "needs"): job.get("needs"),
            (name, "outputs"): job.get("outputs"),
            (name, "uses"): [s["uses"] for s in steps if "uses" in s],
            (name, "env_names"): {k for e in envs for k in e},
            (name, "env.SHA"): {k: v for e in envs for k, v in e.items()}.get("SHA"),
            (name, "env.REPO"): {k: v for e in envs for k, v in e.items()}.get("REPO"),
            (name, "env.GH_TOKEN"): {k: v for e in envs for k, v in e.items()}.get("GH_TOKEN"),
            (name, "env.DEFAULT_BRANCH"): {k: v for e in envs for k, v in e.items()}.get("DEFAULT_BRANCH"),
            (name, "env.REVIEWER"): {k: v for e in envs for k, v in e.items()}.get("REVIEWER"),
            (name, "env.PR"): {k: v for e in envs for k, v in e.items()}.get("PR"),
            (name, "env.ACTION"): {k: v for e in envs for k, v in e.items()}.get("ACTION"),
            (name, "env.BODY"): {k: v for e in envs for k, v in e.items()}.get("BODY"),
            (name, "untrusted_text_outside_env"): _expressions_outside_trusted_places(job),
            (name, "head_lookup_in_run"): bool(re.search(r"head\.sha|head_sha|pulls(?!/\$PR/reviews)", run)),
            (name, "concurrency"): job.get("concurrency"),
        }
    return out


_PR_CLAUSES = {
    "github.event_name == 'pull_request'",
    "contains(fromJSON('[\"opened\"]'), github.event.action)",
    "github.event.pull_request.head.repo.full_name == github.repository",
}
_REVIEW_CLAUSES = {
    "github.event_name == 'pull_request_review'",
    "github.event.pull_request.head.repo.full_name == github.repository",
}

_VERDICT_IF = (
    "!cancelled() && ( (github.event_name == 'pull_request_review' && needs.reviewer.outputs.allowed == 'true') "
    "|| (github.event_name == 'pull_request' "
    "&& contains(fromJSON('[\"synchronize\",\"reopened\",\"ready_for_review\"]'), github.event.action) "
    "&& github.event.pull_request.head.repo.full_name == github.repository) )")
_REVIEWER_EXPR = ("${{ github.event.action == 'dismissed' && github.event.sender.login "
                  "|| github.event.review.user.login }}")

EXPECTED: dict[tuple[str, str], Any] = {
    ("workflow", "permissions"): {},
    ("workflow", "triggers"): {"pull_request", "pull_request_review"},
    ("workflow", "pull_request.types"): ["opened", "synchronize", "reopened", "ready_for_review"],
    ("workflow", "pull_request_review.types"): ["submitted", "edited", "dismissed"],
    ("workflow", "env"): None,
    ("workflow", "jobs"): {"pending", "reviewer", "verdict"},
    ("workflow", "checkout"): False,
    # pending: set the pending status on the new PR head, same-repo PRs only
    ("pending", "permissions"): {"statuses": "write"},
    ("pending", "if_clauses"): _PR_CLAUSES,
    ("pending", "association_list"): None,
    ("pending", "job_env"): None,
    ("pending", "step_count"): 1,
    ("pending", "if_mentions_association"): False,
    ("pending", "step_ifs"): [None],
    ("pending", "needs"): None,
    ("pending", "outputs"): None,
    ("pending", "env.REVIEWER"): None,
    ("pending", "uses"): [],
    ("pending", "env_names"): {"GH_TOKEN", "REPO", "SHA"},
    ("pending", "env.SHA"): "${{ github.event.pull_request.head.sha }}",
    ("pending", "env.REPO"): "${{ github.repository }}",
    ("pending", "env.GH_TOKEN"): "${{ github.token }}",
    ("pending", "env.DEFAULT_BRANCH"): None,
    ("pending", "env.BODY"): None,
    ("pending", "env.PR"): None,
    ("pending", "env.ACTION"): None,
    ("pending", "untrusted_text_outside_env"): [],
    ("pending", "head_lookup_in_run"): False,
    ("pending", "concurrency"): {"group": "agent-review-pending-${{ github.event.pull_request.number }}",
                                 "cancel-in-progress": True},
    # reviewer: reads the reviewer's repository permission; no concurrency group, so a review by anyone cannot
    # replace a queued verdict of a writer; no statuses scope
    ("reviewer", "permissions"): {},
    ("reviewer", "if_clauses"): _REVIEW_CLAUSES,
    ("reviewer", "association_list"): None,
    ("reviewer", "if_mentions_association"): False,
    ("reviewer", "job_env"): None,
    ("reviewer", "step_count"): 1,
    ("reviewer", "step_ifs"): [None],
    ("reviewer", "needs"): None,
    ("reviewer", "outputs"): {"allowed": "${{ steps.check.outputs.allowed }}"},
    ("reviewer", "uses"): [],
    ("reviewer", "env_names"): {"GH_TOKEN", "REPO", "REVIEWER"},
    ("reviewer", "env.SHA"): None,
    ("reviewer", "env.REPO"): "${{ github.repository }}",
    ("reviewer", "env.GH_TOKEN"): "${{ github.token }}",
    ("reviewer", "env.DEFAULT_BRANCH"): None,
    ("reviewer", "env.REVIEWER"): _REVIEWER_EXPR,
    ("reviewer", "env.BODY"): None,
    ("reviewer", "env.PR"): None,
    ("reviewer", "env.ACTION"): None,
    ("reviewer", "untrusted_text_outside_env"): [],
    ("reviewer", "head_lookup_in_run"): False,
    ("reviewer", "concurrency"): None,
    # verdict: a review by a writer sets the status on the commit the review was made on
    ("verdict", "permissions"): {"statuses": "write", "contents": "read"},
    ("verdict", "if_clauses"): {_VERDICT_IF},
    ("verdict", "association_list"): None,
    ("verdict", "job_env"): None,
    ("verdict", "step_count"): 1,
    ("verdict", "needs"): "reviewer",
    ("verdict", "outputs"): None,
    ("verdict", "if_mentions_association"): False,
    ("verdict", "step_ifs"): [None],
    ("verdict", "env.REVIEWER"): None,
    ("verdict", "uses"): [],
    ("verdict", "env_names"): {"GH_TOKEN", "REPO", "DEFAULT_BRANCH", "SHA", "PR", "ACTION"},
    ("verdict", "env.SHA"): "${{ github.event.review.commit_id || github.event.pull_request.head.sha }}",
    ("verdict", "env.REPO"): "${{ github.repository }}",
    ("verdict", "env.GH_TOKEN"): "${{ github.token }}",
    ("verdict", "env.DEFAULT_BRANCH"): "${{ github.event.repository.default_branch }}",
    ("verdict", "env.BODY"): None,
    ("verdict", "env.PR"): "${{ github.event.pull_request.number }}",
    ("verdict", "env.ACTION"): "${{ github.event.action }}",
    ("verdict", "untrusted_text_outside_env"): [],
    ("verdict", "head_lookup_in_run"): True,
    ("verdict", "concurrency"): {
        "group": "agent-review-${{ github.event.pull_request.number }}",
        "cancel-in-progress": False,
    },
}


def test_the_table_covers_every_observed_property():
    assert set(_observed()) == set(EXPECTED)


@pytest.mark.parametrize("key", sorted(EXPECTED), ids=lambda k: f"{k[0]}:{k[1]}")
def test_workflow_property(key):
    assert _observed()[key] == EXPECTED[key]


# --- the verdict step, run for real with a fake gh ---------------------------------------------------------------

def _verdict_run_text() -> str:
    return _workflow()["jobs"]["verdict"]["steps"][0]["run"]


def _permission_run_text() -> str:
    return _workflow()["jobs"]["reviewer"]["steps"][0]["run"]


def test_the_status_job_waits_for_the_permission_job():
    jobs = _workflow()["jobs"]
    assert "collaborators/$REVIEWER/permission" in jobs["reviewer"]["steps"][0]["run"]
    assert "statuses" not in jobs["reviewer"]["steps"][0]["run"]
    assert "statuses/$sha" in jobs["verdict"]["steps"][0]["run"]
    assert jobs["verdict"]["needs"] == "reviewer"
    assert "needs.reviewer.outputs.allowed == 'true'" in jobs["verdict"]["if"]
    assert jobs["reviewer"]["outputs"]["allowed"] == "${{ steps.check.outputs.allowed }}"
    assert jobs["reviewer"]["steps"][0]["id"] == "check"


def test_only_the_status_job_has_a_concurrency_group():
    jobs = _workflow()["jobs"]
    assert "concurrency" not in jobs["reviewer"]
    # per pull request: every run writes the head's status, so two runs of one pull request never write at once
    assert jobs["verdict"]["concurrency"]["group"] == "agent-review-${{ github.event.pull_request.number }}"


def _run_permission_step(tmp_path: Path, answer: str, rc: int = 0, reviewer: str = "someone"):
    bin_dir = tmp_path / "pbin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f'#!/bin/bash\necho "$*" >> "$GH_LOG"\necho "{answer}"\nexit {rc}\n')
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    out = tmp_path / "out"
    out.write_text("")
    log = tmp_path / "pgh.log"
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "GH_LOG": str(log), "GITHUB_OUTPUT": str(out),
           "GH_TOKEN": "fake", "REPO": "o/r", "REVIEWER": reviewer}
    r = subprocess.run(["bash", "-c", _permission_run_text()], env=env, capture_output=True, text=True, timeout=60)
    return r, out.read_text(), log.read_text() if log.exists() else ""


# The API answers admin, write, read or none only (maintain is reported as write, triage as read).
@pytest.mark.parametrize("permission", ["admin", "write"])
def test_permission_step_allows_a_reviewer_who_can_write(tmp_path, permission):
    r, out, log = _run_permission_step(tmp_path, permission)
    assert r.returncode == 0, r.stderr
    assert out.strip() == "allowed=true"
    assert "repos/o/r/collaborators/someone/permission" in log


@pytest.mark.parametrize(("answer", "rc"), [("read", 0), ("none", 0), ("", 0), ("write", 1),
                                           ("Not Found", 1)])
def test_permission_step_fails_closed_without_a_failure(tmp_path, answer, rc):
    r, out, _ = _run_permission_step(tmp_path, answer, rc)
    assert r.returncode == 0, r.stderr
    assert out == ""


def _review(rid, login, body, when, sha="a" * 40):
    return {"id": rid, "user": {"login": login}, "body": body, "submitted_at": when, "commit_id": sha}


ME = _review(100, "writer", "Round 4 (Opus): approve", "2026-01-01T10:00:00Z")


# A fake gh: logs every call, serves the parser, the review list and a permission per login.
# A permission of "ERROR" makes the call fail; "" answers with nothing.
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
line = " ".join(args)
open(os.environ["GH_LOG"], "a").write(line + "\\n")
if "contents" in line:
    sys.stdout.write(open(os.environ["FAKE_PARSER"]).read())
elif "--slurp" in line and "pulls/7/reviews" in line:
    sys.stdout.write(open(os.environ["FAKE_REVIEWS"]).read())
elif args[1:2] == ["repos/o/r/pulls/7"]:
    if not os.environ["FAKE_HEAD"]:
        sys.exit(1)
    print(os.environ["FAKE_HEAD"])
elif "collaborators/" in line:
    login = line.split("collaborators/")[1].split("/")[0]
    answer = json.load(open(os.environ["FAKE_PERMS"])).get(login, "none")
    if answer == "ERROR":
        sys.exit(1)
    print(answer)
"""


def _run_verdict_step(tmp_path: Path, parser_source: str, reviews=None, permissions=None, *, pages=None,
                      action="submitted", sha="a" * 40, head=None, list_fails=False, head_answer=None):
    reviews = [ME] if reviews is None else reviews
    permissions = {"writer": "write"} if permissions is None else permissions
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh.log"
    parser = tmp_path / "fake_parser.py"
    parser.write_text(parser_source)
    gh = bin_dir / "gh"
    (tmp_path / "fake_reviews.json").write_text(json.dumps([reviews] if pages is None else pages))
    (tmp_path / "fake_perms.json").write_text(json.dumps(permissions))
    gh.write_text(FAKE_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}", "GH_LOG": str(log), "FAKE_PARSER": str(parser),
        "RUNNER_TEMP": str(tmp_path), "GH_TOKEN": "fake", "REPO": "o/r", "DEFAULT_BRANCH": "main",
        "SHA": sha, "FAKE_HEAD": (head or sha) if head_answer is None else head_answer, "ACTION": action, "BODY": "Round 9 (Poison): approve",  # the triggering body must never be used
        "PR": "7", "FAKE_REVIEWS": str(tmp_path / ("missing.json" if list_fails else "fake_reviews.json")),
        "FAKE_PERMS": str(tmp_path / "fake_perms.json"),
    }
    r = subprocess.run(["bash", "-c", _verdict_run_text()], env=env, capture_output=True, text=True, timeout=60)
    calls = log.read_text().splitlines() if log.exists() else []
    return r, [c for c in calls if "statuses" in c], calls


REAL_PARSER = SCRIPT.read_text()


@pytest.mark.parametrize(("body", "state"), [("Round 4 (Opus): approve", "success"),
                                             ("Round 4 (Opus): changes requested", "failure")])
def test_verdict_step_sets_the_status_on_the_reviewed_commit(tmp_path, body, state):
    r, statuses, calls = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[_review(100, "writer", body, T1)])
    assert r.returncode == 0, r.stderr
    assert len(statuses) == 1
    assert statuses[0].startswith(f"api repos/o/r/statuses/{'a' * 40} ")
    assert f"state={state}" in statuses[0]
    assert "Poison" not in statuses[0]
    assert all("pulls/7/reviews" in c or c.startswith("api repos/o/r/pulls/7 ") for c in calls if "pulls" in c)


def _only_status(statuses):
    assert len(statuses) == 1
    return statuses[0]


def test_verdict_step_without_any_verdict_sets_pending(tmp_path):
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[_review(100, "writer", "looks fine", T1)])
    assert r.returncode == 0, r.stderr
    st = _only_status(statuses)
    assert "state=pending" in st and "description=no verdict" in st
    assert st.startswith(f"api repos/o/r/statuses/{'a' * 40} ")


@pytest.mark.parametrize("code", [2, 3, 127, 137])
def test_verdict_step_fails_when_the_parser_fails_for_any_other_reason(tmp_path, code):
    r, statuses, _ = _run_verdict_step(tmp_path, f"import sys\nsys.exit({code})\n")
    assert r.returncode != 0
    assert statuses == []


@pytest.mark.parametrize("login", ["", "a b", "x/../y", "bot[bot]", "a\nwrite", "a;b", "$(id)", "é"])
def test_permission_step_rejects_a_login_of_an_unexpected_shape(tmp_path, login):
    r, out, log = _run_permission_step(tmp_path, "admin", reviewer=login)
    assert r.returncode == 0, r.stderr
    assert (out, log) == ("", "")


# --- the newest verdict wins ----------------------------------------------------------------------------------

SHA = "a" * 40
T1, T2, T3 = "2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", "2026-01-01T10:09:00Z"
OK, NO = "Round 1 (Opus): approve", "Round 1 (Opus): changes requested"


def win(reviews, allowed=("w", "x"), sha=SHA):
    return verdict.winning_review(reviews, set(allowed), sha)


def test_newest_review_wins():
    assert win([_review(1, "w", OK, T1), _review(2, "w", NO, T2)]) == 2


def test_an_older_approve_after_a_newer_changes_requested_is_not_the_winner():
    assert win([_review(2, "w", NO, T2), _review(1, "x", OK, T1)]) == 2


def test_reviews_on_another_commit_are_ignored():
    assert win([_review(1, "w", OK, T1), _review(2, "w", NO, T2, sha="b" * 40)]) == 1


@pytest.mark.parametrize("body", ["looks fine", "", "Round 1 (Opus): approve!", None])
def test_unparseable_reviews_are_ignored(body):
    assert win([_review(1, "w", OK, T1), _review(2, "w", body, T2)]) == 1


def test_non_writers_are_ignored():
    assert win([_review(1, "w", OK, T1), _review(2, "out", NO, T2)]) == 1


def test_author_names_compare_without_case():
    assert win([_review(1, "Writer", OK, T1)], allowed=("writer",)) == 1


def test_a_tie_goes_to_the_highest_id():
    assert win([_review(5, "w", OK, T1), _review(9, "x", NO, T1), _review(7, "w", OK, T1)]) == 9


def test_no_reviews_means_no_winner():
    assert win([]) is None
    assert win([_review(1, "out", OK, T1)]) is None


@pytest.mark.parametrize("broken", [
    {"id": 1, "user": None, "body": OK, "submitted_at": T1, "commit_id": SHA},
    {"id": 1, "user": {"login": "w"}, "body": OK, "submitted_at": None, "commit_id": SHA},
    {"id": "1", "user": {"login": "w"}, "body": OK, "submitted_at": T1, "commit_id": SHA},
    {"id": 1, "user": {"login": "w[bot]"}, "body": OK, "submitted_at": T1, "commit_id": SHA},
    {"id": True, "user": {"login": "w"}, "body": OK, "submitted_at": T1, "commit_id": SHA},
])
def test_malformed_reviews_are_ignored(broken):
    assert win([broken]) is None


def test_dismissed_reviews_are_not_candidates_or_winners():
    dismissed = {**_review(2, "w", NO, T2), "state": "DISMISSED"}
    assert win([_review(1, "w", OK, T1), dismissed]) == 1
    assert verdict.candidate_authors([dismissed], SHA) == []


def test_the_winning_verdict_comes_from_the_winning_review_body():
    reviews = [_review(1, "w", OK, T1), _review(2, "w", "Round 5 (Opus): changes requested", T2)]
    assert verdict.winning_verdict(reviews, {"w"}, SHA) == ("failure", "round 5: changes requested")
    assert verdict.winning_verdict([], {"w"}, SHA) is None


def test_pages_from_slurp_are_flattened():
    pages = [[_review(1, "w", OK, T1)], [_review(2, "w", NO, T2)]]
    assert verdict.winning_review(pages, {"w"}, SHA) == 2


def test_candidates_are_the_distinct_logins_with_a_verdict_on_the_commit():
    reviews = [_review(1, "b", OK, T1), _review(2, "B", NO, T2), _review(3, "a", "hi", T1),
               _review(4, "c", OK, T1, sha="b" * 40)]
    assert verdict.candidate_authors(reviews, SHA) == ["b"]


def test_cli_modes(tmp_path):
    reviews = tmp_path / "r.json"
    reviews.write_text(json.dumps([[_review(1, "w", OK, T1), _review(2, "out", NO, T2)]]))
    allowed = tmp_path / "a.txt"
    allowed.write_text("w\n")
    run = lambda *a: subprocess.run([sys.executable, "-I", str(SCRIPT), *a], capture_output=True, text=True)  # noqa: E731
    assert run("candidates", str(reviews), SHA).stdout.split() == ["out", "w"]
    assert run("winner", str(reviews), SHA, str(allowed)).stdout.strip() == "1"
    allowed.write_text("")
    r = run("winner", str(reviews), SHA, str(allowed))
    assert (r.returncode, r.stdout) == (0, "")
    assert run("nonsense").returncode == 2


# --- the verdict step: the status comes from the newest verdict, not from the triggering review -------------

def test_a_review_without_a_verdict_still_sets_the_newest_verdict(tmp_path):
    reply = _review(102, "writer", "", T3)
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[ME, reply])
    assert r.returncode == 0, r.stderr
    assert len(statuses) == 1 and "state=success" in statuses[0] and "round 4" in statuses[0]


def test_the_newest_verdict_is_set_even_when_an_older_review_triggered_the_run(tmp_path):
    newer = _review(101, "writer", NO, T2)
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[ME, newer])
    assert r.returncode == 0, r.stderr
    assert len(statuses) == 1 and "state=failure" in statuses[0]


def test_verdict_step_ignores_a_newer_review_by_a_non_writer(tmp_path):
    newer = _review(101, "outsider", NO, T2)
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[ME, newer])
    assert r.returncode == 0 and len(statuses) == 1 and "state=success" in statuses[0]


def test_verdict_step_ignores_a_dismissed_review(tmp_path):
    newer = {**_review(101, "writer", NO, T2), "state": "DISMISSED"}
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[ME, newer])
    assert r.returncode == 0 and len(statuses) == 1 and "state=success" in statuses[0]


def test_verdict_step_sets_pending_when_there_is_no_review(tmp_path):
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[])
    assert r.returncode == 0, r.stderr
    assert "state=pending" in _only_status(statuses)


def test_a_dismissed_only_approval_ends_in_pending(tmp_path):
    dismissed = {**ME, "state": "DISMISSED"}
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[dismissed])
    assert r.returncode == 0, r.stderr
    assert "state=pending" in _only_status(statuses)


def test_an_edited_approval_that_lost_its_verdict_line_ends_in_pending(tmp_path):
    edited = {**ME, "body": "Round 4 (Opus) approve"}
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[edited])
    assert r.returncode == 0, r.stderr
    assert "state=pending" in _only_status(statuses)


def test_a_remaining_writer_verdict_is_kept_when_a_newer_one_is_dismissed(tmp_path):
    dismissed = {**_review(101, "writer", NO, T2), "state": "DISMISSED"}
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[ME, dismissed])
    assert r.returncode == 0, r.stderr
    assert "state=success" in _only_status(statuses)


@pytest.mark.parametrize("answer", ["read", "none", "triage"])
def test_a_clear_non_writer_answer_skips_the_author(tmp_path, answer):
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, permissions={"writer": answer})
    assert r.returncode == 0, r.stderr
    assert "state=pending" in _only_status(statuses)


@pytest.mark.parametrize("answer", ["ERROR", ""])
def test_a_failed_permission_lookup_stops_the_job_with_no_status(tmp_path, answer):
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, permissions={"writer": answer})
    assert r.returncode != 0
    assert statuses == []


def test_a_failed_lookup_for_any_one_author_stops_the_job(tmp_path):
    other = _review(101, "other", NO, T2)
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[ME, other],
                                       permissions={"writer": "write", "other": "ERROR"})
    assert r.returncode != 0
    assert statuses == []


def test_the_shell_loop_refuses_a_bad_login_before_any_lookup(tmp_path):
    fake = 'import sys\nprint("bad;login" if sys.argv[1] == "candidates" else "")\n'
    r, statuses, calls = _run_verdict_step(tmp_path, fake, permissions={"bad;login": "admin"})
    assert r.returncode == 0, r.stderr
    assert "state=pending" in _only_status(statuses)
    assert not [c for c in calls if "collaborators" in c]


def test_a_dismissed_or_edited_review_event_is_not_short_circuited_by_its_state():
    # No job condition or script looks at the review's own state, so a dismissed event runs the same newest-verdict
    # lookup as a submitted one (the lookup ignores dismissed reviews, tested above). The event action is used in
    # exactly four places: which pull_request actions go to `pending` and to the recompute (two job conditions,
    # tested below), the choice of who is checked on a review event (below), and the push in the verdict step.
    text = WORKFLOW.read_text()
    assert "review.state" not in text
    assert text.count("github.event.action") == 4
    types = _workflow()["triggers"]["pull_request_review"]["types"]
    assert {"submitted", "edited", "dismissed"} <= set(types)


def _reviewer_login(action: str, sender: str, author: str) -> str:
    """Evaluate the REVIEWER expression the way Actions does for `a == b && x || y` (x is a non-empty login)."""
    expr = _workflow()["jobs"]["reviewer"]["steps"][0]["env"]["REVIEWER"]
    m = re.fullmatch(r"\$\{\{ github\.event\.action == '(\w+)' && github\.event\.sender\.login "
                     r"\|\| github\.event\.review\.user\.login \}\}", expr)
    assert m, expr
    return sender if action == m.group(1) and sender else author


@pytest.mark.parametrize(("action", "who"), [("dismissed", "sender"), ("submitted", "author"), ("edited", "author")])
def test_the_checked_login_is_the_dismisser_on_dismissed_and_the_author_otherwise(action, who):
    assert _reviewer_login(action, "sender", "author") == who


@pytest.mark.parametrize(("login", "answer", "allowed"), [("bad;login", "admin", False), ("dismisser", "read", False),
                                                          ("dismisser", "write", True)])
def test_the_dismisser_login_goes_through_the_same_regex_and_fail_closed_lookup(tmp_path, login, answer, allowed):
    r, out, _ = _run_permission_step(tmp_path, answer, reviewer=login)
    assert r.returncode == 0, r.stderr
    assert out == ("allowed=true\n" if allowed else "")


# --- ready_for_review and reopened recompute instead of writing a blind pending -----------------------------

def _action_list(expr: str) -> set[str]:
    m = re.search(r"contains\(fromJSON\('(\[[^']*\])'\), github\.event\.action\)", expr)
    assert m, expr
    return set(json.loads(m.group(1)))


def test_every_pull_request_action_goes_to_exactly_one_job():
    wf = _workflow()
    to_pending = _action_list(wf["jobs"]["pending"]["if"])
    to_recompute = _action_list(wf["jobs"]["verdict"]["if"])
    assert to_pending == {"opened"}
    assert to_recompute == {"synchronize", "reopened", "ready_for_review"}
    assert to_pending.isdisjoint(to_recompute)
    assert to_pending | to_recompute == set(wf["triggers"]["pull_request"]["types"])


def test_the_recompute_path_is_the_verdict_job_and_does_not_need_a_reviewer_check():
    job = _workflow()["jobs"]["verdict"]
    # the reviewer job is skipped on pull_request events, so the job must not be skipped with it (!cancelled()).
    # The exact condition is pinned: the review path needs the writer check, the pull_request path is same-repo only.
    assert " ".join(job["if"].split()) == _VERDICT_IF
    assert job["if"].count("needs.reviewer.outputs.allowed") == 1


def test_the_pending_step_writes_pending_only_for_a_new_head_and_never_over_a_verdict():
    step = _workflow()["jobs"]["pending"]["steps"][0]
    assert "state=pending" in step["run"] and "awaiting review" in step["run"]
    assert step["env"]["SHA"] == "${{ github.event.pull_request.head.sha }}"


def test_pending_has_its_own_per_pr_group_where_the_newest_run_wins():
    jobs = _workflow()["jobs"]
    pending, verdict = jobs["pending"]["concurrency"], jobs["verdict"]["concurrency"]
    assert pending == {"group": "agent-review-pending-${{ github.event.pull_request.number }}",
                       "cancel-in-progress": True}
    # never the verdict group, and no prefix relation, so a pending run cannot cancel or replace a verdict run
    assert pending["group"] != verdict["group"]
    assert not verdict["group"].startswith(pending["group"].split("$")[0])
    assert verdict["cancel-in-progress"] is False
    assert "concurrency" not in jobs["reviewer"]


# A fake gh for the pending step. The statuses read is checked for real: the URL must hold the exact head sha
# (any other sha fails the call), and the --jq expression of the workflow is applied with the real jq to a
# newest-first fixture list.
FAKE_PENDING_GH = """#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
open(os.environ["GH_LOG"], "a").write(" ".join(args) + "\\n")
if len(args) >= 2 and "/commits/" in args[1] and args[1].endswith("/statuses"):
    if os.environ.get("FAKE_READ_FAILS") or args[1] != "repos/o/r/commits/" + os.environ["SHA"] + "/statuses":
        sys.exit(1)
    expr = args[args.index("--jq") + 1]
    out = subprocess.run(["jq", "-r", expr], input=os.environ["FAKE_STATUS_LIST"], capture_output=True, text=True)
    sys.stderr.write(out.stderr)
    sys.stdout.write(out.stdout)
    sys.exit(out.returncode)
"""


def _status_list(newest_agent_review: str) -> str:
    """Newest-first commit statuses: other contexts, an older agent-review entry of the opposite kind, and the
    newest agent-review entry (empty: none at all). Each wrong read form (first/last entry, no context filter)
    then gives a different answer."""
    verdict = newest_agent_review in ("success", "failure", "error")
    other = "pending" if verdict else "success"       # newest overall, a different context
    older = "pending" if verdict else "success"       # older agent-review entry, opposite kind
    entries = [{"context": "ci", "state": other}]
    if newest_agent_review:
        entries.append({"context": "agent-review", "state": newest_agent_review})
        entries.append({"context": "agent-review", "state": older})
    return json.dumps(entries)


def _require_jq() -> None:
    """The pending-step tests run the workflow's --jq expression with the real jq. A missing jq must fail loudly:
    skipping would silently drop the pin on the newest-first read, the context filter and the sha. The runner image
    has jq; the git-matrix container installs it in tests.yml."""
    try:
        ok = subprocess.run(["jq", "--version"], capture_output=True, timeout=30).returncode == 0
    except OSError:
        ok = False
    if not ok:
        pytest.fail("jq is required for the agent-review pending-step tests (apt install jq); it was not found")


def _run_pending_step(tmp_path: Path, current: str, read_fails: bool = False):
    _require_jq()
    bin_dir = tmp_path / "pending_bin"
    bin_dir.mkdir()
    log = tmp_path / "pending.log"
    gh = bin_dir / "gh"
    gh.write_text(FAKE_PENDING_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "GH_LOG": str(log), "GH_TOKEN": "x", "REPO": "o/r",
           "SHA": "a" * 40, "FAKE_STATUS_LIST": _status_list(current)}
    if read_fails:
        env["FAKE_READ_FAILS"] = "1"
    run = _workflow()["jobs"]["pending"]["steps"][0]["run"]
    r = subprocess.run(["bash", "-c", run], env=env, capture_output=True, text=True, timeout=60)
    calls = log.read_text().splitlines() if log.exists() else []
    reads = [c for c in calls if "/commits/" in c]
    assert len(reads) == 1 and reads[0].startswith(f"api repos/o/r/commits/{'a' * 40}/statuses ")
    return r, [c for c in calls if c.startswith("api repos/o/r/statuses/")]


@pytest.mark.parametrize("current", ["success", "failure", "error"])
def test_a_late_pending_does_not_reset_a_verdict_already_set_on_the_sha(tmp_path, current):
    r, writes = _run_pending_step(tmp_path, current)
    assert (r.returncode, writes) == (0, [])


@pytest.mark.parametrize("current", ["", "pending"])
def test_pending_is_written_when_the_sha_has_no_verdict(tmp_path, current):
    r, writes = _run_pending_step(tmp_path, current)
    assert r.returncode == 0, r.stderr
    assert len(writes) == 1 and "state=pending" in writes[0] and "awaiting review" in writes[0]


def test_pending_is_written_when_the_status_read_fails(tmp_path):
    r, writes = _run_pending_step(tmp_path, "success", read_fails=True)
    assert r.returncode == 0, r.stderr
    assert len(writes) == 1 and "state=pending" in writes[0]


def test_ready_for_review_on_a_sha_with_a_writer_approval_keeps_success(tmp_path):
    # the verdict step is what a ready_for_review run executes (SHA is the head sha)
    r, statuses, calls = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[ME])
    assert r.returncode == 0, r.stderr
    st = _only_status(statuses)
    assert "state=success" in st and "state=pending" not in st
    assert not [c for c in calls if "awaiting review" in c]


def test_ready_for_review_with_no_verdict_gives_pending_no_verdict(tmp_path):
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[])
    assert r.returncode == 0, r.stderr
    st = _only_status(statuses)
    assert "state=pending" in st and "description=no verdict" in st


# --- after a push: an approval stays green ---------------------------------------------------------------------------

NEW = "b" * 40
OK2, NO2 = "Round 2 (Opus): approve", "Round 2 (Opus): changes requested"
EARLIER = ("success", "approved on an earlier commit")
PENDING = ("pending", "no verdict")


def _old(rid, body, when, login="writer", **extra):
    return {**_review(rid, login, body, when), **extra}


def _new(rid, body, when):
    return _review(rid, "writer", body, when, sha=NEW)


GONE = {"state": "DISMISSED"}
PUSH_CASES = [
    ("newest is approve", [_old(1, OK, T1)], EARLIER),
    ("approve, then changes requested", [_old(1, OK, T1), _old(2, NO2, T2)], PENDING),
    ("changes requested, then approve", [_old(1, NO, T1), _old(2, OK2, T2)], EARLIER),
    ("newest is chosen by time, not by place", [_old(2, NO2, T2), _old(1, OK, T1)], PENDING),
    ("drafted first, submitted last", [_old(1, NO2, T2), _old(2, OK, T1)], PENDING),
    ("a reply after the approval", [_old(1, OK, T1), _old(2, "thanks", T2)], EARLIER),
    ("only approval dismissed", [_old(1, OK, T1, **GONE)], PENDING),
    ("dismissed approval, older valid one", [_old(1, OK, T1), _old(2, OK2, T2, **GONE)], EARLIER),
    ("dismissed approval, older changes requested", [_old(1, NO, T1), _old(2, OK2, T2, **GONE)], PENDING),
    ("approval by a non-writer", [_old(1, OK, T1, login="outsider")], PENDING),
    ("non-writer objects after an approval", [_old(1, OK, T1), _old(2, NO2, T2, login="outsider")], EARLIER),
    ("no review", [], PENDING),
    ("red on the new commit", [_old(1, OK, T1), _new(2, NO2, T2)], ("failure", "round 2: changes requested")),
    ("green on the new commit", [_old(1, NO, T1), _new(2, OK2, T2)], ("success", "approved round 2 (Opus)")),
    ("the new commit's own verdict beats a later one elsewhere", [_new(1, NO2, T1), _old(2, OK, T2)],
     ("failure", "round 2: changes requested")),
]


def _state_and_description(status: str) -> tuple[str, str]:
    m = re.search(r"-f state=(\w+) -f context=agent-review -f description=(.*)$", status)
    assert m, status
    return m.group(1), m.group(2)


def _push(tmp_path, reviews=None, **kwargs):
    kwargs = {"action": "synchronize", "sha": NEW, **kwargs}
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews, **kwargs)
    assert all(s.startswith(f"api repos/o/r/statuses/{NEW} ") for s in statuses)
    return r, [_state_and_description(s) for s in statuses]


@pytest.mark.parametrize(("reviews", "expected"), [c[1:] for c in PUSH_CASES], ids=[c[0] for c in PUSH_CASES])
def test_the_status_of_a_pushed_commit(tmp_path, reviews, expected):
    r, statuses = _push(tmp_path, reviews)
    assert r.returncode == 0, r.stderr
    assert statuses == [("pending", "awaiting review"), expected]


@pytest.mark.parametrize(("first", "second", "expected"), [(OK, NO2, PENDING), (NO, OK2, EARLIER)],
                         ids=["objection on page two", "approval on page two"])
def test_the_newest_verdict_is_found_across_pages(tmp_path, first, second, expected):
    r, statuses = _push(tmp_path, pages=[[_old(1, first, T1)], [_old(2, second, T2)]])
    assert r.returncode == 0, r.stderr
    assert statuses[-1] == expected


BROKEN = [("permission lookup", REAL_PARSER, {"permissions": {"writer": "ERROR"}}),
          ("review list", REAL_PARSER, {"list_fails": True}),
          ("parser", "import sys\nsys.exit(3)\n", {})]


@pytest.mark.parametrize(("parser", "how"), [c[1:] for c in BROKEN], ids=[c[0] for c in BROKEN])
def test_a_push_with_a_failed_read_stays_pending(tmp_path, parser, how):
    r, statuses, _ = _run_verdict_step(tmp_path, parser, reviews=[_old(1, OK, T1)], action="synchronize", sha=NEW, **how)
    assert r.returncode != 0
    assert [_state_and_description(s) for s in statuses] == [("pending", "awaiting review")]


@pytest.mark.parametrize("action", ["submitted", "edited", "dismissed", "reopened", "ready_for_review"])
def test_a_later_event_on_the_head_keeps_the_earlier_approval(tmp_path, action):
    reply = _new(2, "", T2)
    r, statuses = _push(tmp_path, [_old(1, OK, T1), reply], action=action)
    assert r.returncode == 0, r.stderr
    assert statuses == [EARLIER]


def _by_commit(statuses) -> dict[str, tuple[str, str]]:
    """The one status written per commit."""
    out = {s.split()[1].rsplit("/", 1)[1]: _state_and_description(s) for s in statuses}
    assert len(out) == len(statuses)
    return out


def test_a_commit_that_is_not_the_head_inherits_nothing(tmp_path):
    newer = _new(2, OK2, T2)
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[newer], head=NEW)
    assert r.returncode == 0, r.stderr
    assert _by_commit(statuses) == {SHA: PENDING, NEW: ("success", "approved round 2 (Opus)")}


# a verdict event on the older commit, after the head moved: it must reach the head too
LATE = [
    ("changes requested on the old commit", "submitted", [_old(1, OK, T1), _old(2, NO2, T2)],
     ("failure", "round 2: changes requested"), PENDING),
    ("approval on the old commit dismissed", "dismissed", [_old(1, OK, T1, **GONE)], PENDING, PENDING),
    ("approval on the old commit after the push", "submitted", [_old(1, OK, T1)],
     ("success", "approved round 1 (Opus)"), EARLIER),
]


@pytest.mark.parametrize(("action", "reviews", "old", "head"), [c[1:] for c in LATE], ids=[c[0] for c in LATE])
def test_a_late_event_on_an_older_commit_sets_the_head_too(tmp_path, action, reviews, old, head):
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=reviews, action=action, head=NEW)
    assert r.returncode == 0, r.stderr
    assert _by_commit(statuses) == {SHA: old, NEW: head}
    assert statuses[0].startswith(f"api repos/o/r/statuses/{NEW} ")  # the head first


@pytest.mark.parametrize("answer", ["", "null"], ids=["failed", "no sha"])
def test_a_push_without_a_head_answer_stays_pending(tmp_path, answer):
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, reviews=[_old(1, OK, T1)], action="synchronize",
                                       sha=NEW, head_answer=answer)
    assert r.returncode != 0
    assert [_state_and_description(s) for s in statuses] == [("pending", "awaiting review")]
