"""The fail-to-pass job: a change of docs alone installs and runs nothing."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
JOB = yaml.safe_load((ROOT / ".github" / "workflows" / "fail-to-pass.yml").read_text(encoding="utf-8"))["jobs"][
    "fail-to-pass"]


def test_every_step_after_the_docs_question_waits_for_its_answer():
    ids = [step.get("id") for step in JOB["steps"]]
    asked = ids.index("docs")
    assert "tools.ci_select --docs-only" in JOB["steps"][asked]["run"] and "if" not in JOB["steps"][asked]
    assert all(step["if"] == "steps.docs.outputs.docs_only != 'true'" for step in JOB["steps"][asked + 1:])
    assert "fail-to-pass.sh" in JOB["steps"][-1]["run"]
