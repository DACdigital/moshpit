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
            (name, "if_clauses"): _clauses(expr),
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
            (name, "env.BODY"): {k: v for e in envs for k, v in e.items()}.get("BODY"),
            (name, "untrusted_text_outside_env"): _expressions_outside_trusted_places(job),
            (name, "head_lookup_in_run"): bool(re.search(r"pulls|head\.sha|head_sha", run)),
            (name, "concurrency"): job.get("concurrency"),
        }
    return out


_PR_CLAUSES = {
    "github.event_name == 'pull_request'",
    "github.event.pull_request.head.repo.full_name == github.repository",
}
_REVIEW_CLAUSES = {
    "github.event_name == 'pull_request_review'",
    "github.event.pull_request.head.repo.full_name == github.repository",
}

EXPECTED: dict[tuple[str, str], Any] = {
    ("workflow", "permissions"): {},
    ("workflow", "triggers"): {"pull_request", "pull_request_review"},
    ("workflow", "pull_request.types"): ["opened", "synchronize", "reopened", "ready_for_review"],
    ("workflow", "pull_request_review.types"): ["submitted"],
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
    ("pending", "untrusted_text_outside_env"): [],
    ("pending", "head_lookup_in_run"): False,
    ("pending", "concurrency"): None,
    # reviewer: reads the reviewer's repository permission; no concurrency group, so a review by anyone cannot
    # replace a queued verdict of a writer; no statuses scope
    ("reviewer", "permissions"): {"contents": "read"},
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
    ("reviewer", "env.REVIEWER"): "${{ github.event.review.user.login }}",
    ("reviewer", "env.BODY"): None,
    ("reviewer", "untrusted_text_outside_env"): [],
    ("reviewer", "head_lookup_in_run"): False,
    ("reviewer", "concurrency"): None,
    # verdict: a review by a writer sets the status on the commit the review was made on
    ("verdict", "permissions"): {"statuses": "write", "contents": "read"},
    ("verdict", "if_clauses"): {"needs.reviewer.outputs.allowed == 'true'"},
    ("verdict", "association_list"): None,
    ("verdict", "job_env"): None,
    ("verdict", "step_count"): 1,
    ("verdict", "needs"): "reviewer",
    ("verdict", "outputs"): None,
    ("verdict", "if_mentions_association"): False,
    ("verdict", "step_ifs"): [None],
    ("verdict", "env.REVIEWER"): None,
    ("verdict", "uses"): [],
    ("verdict", "env_names"): {"GH_TOKEN", "REPO", "DEFAULT_BRANCH", "SHA", "BODY"},
    ("verdict", "env.SHA"): "${{ github.event.review.commit_id }}",
    ("verdict", "env.REPO"): "${{ github.repository }}",
    ("verdict", "env.GH_TOKEN"): "${{ github.token }}",
    ("verdict", "env.DEFAULT_BRANCH"): "${{ github.event.repository.default_branch }}",
    ("verdict", "env.BODY"): "${{ github.event.review.body }}",
    ("verdict", "untrusted_text_outside_env"): [],
    ("verdict", "head_lookup_in_run"): False,
    ("verdict", "concurrency"): {
        "group": "agent-review-${{ github.event.review.commit_id }}",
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
    assert "statuses/$SHA" in jobs["verdict"]["steps"][0]["run"]
    assert jobs["verdict"]["needs"] == "reviewer"
    assert jobs["verdict"]["if"] == "needs.reviewer.outputs.allowed == 'true'"
    assert jobs["reviewer"]["outputs"]["allowed"] == "${{ steps.check.outputs.allowed }}"
    assert jobs["reviewer"]["steps"][0]["id"] == "check"


def test_only_the_status_job_has_a_concurrency_group():
    jobs = _workflow()["jobs"]
    assert "concurrency" not in jobs["reviewer"]
    assert jobs["verdict"]["concurrency"]["group"] == "agent-review-${{ github.event.review.commit_id }}"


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


def _run_verdict_step(tmp_path: Path, parser_source: str, body: str = "Round 4 (Opus): approve"):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh.log"
    parser = tmp_path / "fake_parser.py"
    parser.write_text(parser_source)
    gh = bin_dir / "gh"
    gh.write_text('#!/bin/bash\necho "$*" >> "$GH_LOG"\ncase "$*" in *contents*) cat "$FAKE_PARSER" ;; esac\n')
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}", "GH_LOG": str(log), "FAKE_PARSER": str(parser),
        "RUNNER_TEMP": str(tmp_path), "GH_TOKEN": "fake", "REPO": "o/r", "DEFAULT_BRANCH": "main",
        "SHA": "a" * 40, "BODY": body,
    }
    r = subprocess.run(["bash", "-c", _verdict_run_text()], env=env, capture_output=True, text=True, timeout=60)
    calls = log.read_text().splitlines() if log.exists() else []
    return r, [c for c in calls if "statuses" in c], calls


REAL_PARSER = SCRIPT.read_text()


@pytest.mark.parametrize(("body", "state"), [("Round 4 (Opus): approve", "success"),
                                             ("Round 4 (Opus): changes requested", "failure")])
def test_verdict_step_sets_the_status_on_the_reviewed_commit(tmp_path, body, state):
    r, statuses, calls = _run_verdict_step(tmp_path, REAL_PARSER, body)
    assert r.returncode == 0, r.stderr
    assert len(statuses) == 1
    assert statuses[0].startswith(f"api repos/o/r/statuses/{'a' * 40} ")
    assert f"state={state}" in statuses[0]
    assert not [c for c in calls if "pulls" in c]


def test_verdict_step_without_a_verdict_is_a_quiet_success(tmp_path):
    r, statuses, _ = _run_verdict_step(tmp_path, REAL_PARSER, "looks fine to me")
    assert (r.returncode, statuses) == (0, [])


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
