"""The loader refusals that tests/test_loader.py does not cover: one case per problem text, the numeric
limits at their bound (accepted) and just over it (refused), and two bad files at once. No gate merging here."""

import pytest

from moshpit.loader import LoadError, load_definition
from moshpit.template import write_template


@pytest.fixture
def proj(repo):
    write_template(repo, "demo", commit=False)
    return repo / ".moshpit"


def problems(repo):
    with pytest.raises(LoadError) as e:
        load_definition(repo)
    return e.value.problems


def test_missing_project_yaml(repo, proj):
    (proj / "project.yaml").unlink()
    assert problems(repo) == ["project.yaml: file not found"]


def test_project_yaml_top_level_not_a_mapping(repo, proj):
    (proj / "project.yaml").write_text("- one\n- two\n")
    assert problems(repo) == ["project.yaml: expected a mapping at the top level"]


def test_role_front_matter_not_closed(repo, proj):
    # an unreferenced role file: its front matter problem is then the only problem
    (proj / "roles" / "extra.md").write_text("---\nid: extra\nname: Extra\n")
    assert problems(repo) == ["roles/extra.md: front matter is not closed with ---"]


def test_role_front_matter_invalid_yaml(repo, proj):
    # the YAML error text is the library's; only the loader's own prefix is stable
    (proj / "roles" / "extra.md").write_text("---\nid: [oops\n---\nbody\n")
    assert any(p.startswith("roles/extra.md: invalid YAML in front matter") for p in problems(repo))


def test_role_front_matter_not_a_mapping(repo, proj):
    (proj / "roles" / "extra.md").write_text("---\n- one\n- two\n---\nbody\n")
    assert problems(repo) == ["roles/extra.md: front matter must be a mapping"]


def test_agent_id_must_match_file_name(repo, proj):
    f = proj / "agents" / "A-01.md"
    f.write_text(f.read_text().replace("id: A-01", "id: A-17"))
    assert problems(repo) == ["agents/A-01.md: id 'A-17' must match the file name"]


def test_agent_unknown_rule_set(repo, proj):
    f = proj / "agents" / "A-05.md"
    f.write_text(f.read_text().replace("setup: {}", "setup:\n  rule_sets: [no-such-rules]"))
    assert problems(repo) == ["agents/A-05.md: unknown rule set 'no-such-rules'"]


def test_duplicate_phase_ids(repo, proj):
    f = proj / "project.yaml"
    f.write_text(f.read_text().replace("current_phase: discovery",
                                       "  - id: discovery\n    name: Discovery again\ncurrent_phase: discovery"))
    assert problems(repo) == ["project.yaml: phase ids must be unique"]


def test_unknown_current_phase(repo, proj):
    f = proj / "project.yaml"
    f.write_text(f.read_text().replace("current_phase: discovery", "current_phase: nowhere"))
    assert problems(repo) == ["project.yaml: current_phase 'nowhere' is not a phase"]


# needle, replacement ({v} is the value), the loaded field, the value at the bound, the value just over it,
# the exact refusal just over it. max_parallel_agents has only a lower bound: 1 is the bound, 0 is just under.
LIMIT_ROWS = [
    ("max-parallel-agents", "max_parallel_agents: 6", "max_parallel_agents: {v}",
     "limits.max_parallel_agents", 1, 0,
     "project.yaml: limits.max_parallel_agents: Input should be greater than or equal to 1"),
    ("queue-at", "queue_at: 0.85", "queue_at: {v}",
     "limits.queue_at", 1, 1.01,
     "project.yaml: limits.queue_at: Input should be less than or equal to 1"),
    ("share", "queue_at: 0.85", "queue_at: 0.85\n  share: {v}",
     "limits.share", 100, 100.01,
     "project.yaml: limits.share: Input should be less than or equal to 100"),
    ("answer-timeout-min", "queue_at: 0.85", "queue_at: 0.85\nlead:\n  answer_timeout_min: {v}",
     "lead.answer_timeout_min", 1440, 1441,
     "project.yaml: lead.answer_timeout_min: Input should be less than or equal to 1440"),
    ("max-task-hours", "max_task_hours: 40", "max_task_hours: {v}",
     "discovery.max_task_hours", 200, 200.01,
     "project.yaml: discovery.max_task_hours: Input should be less than or equal to 200"),
    ("overhead-pm", "overhead: { pm: 0.20, qa: 0.15, risk: 0.15 }", "overhead: {{ pm: {v}, qa: 0.15, risk: 0.15 }}",
     "discovery.overhead.pm", 0.30, 0.31,
     "project.yaml: discovery.overhead.pm: Input should be less than or equal to 0.3"),
    ("overhead-qa", "overhead: { pm: 0.20, qa: 0.15, risk: 0.15 }", "overhead: {{ pm: 0.20, qa: {v}, risk: 0.15 }}",
     "discovery.overhead.qa", 0.50, 0.51,
     "project.yaml: discovery.overhead.qa: Input should be less than or equal to 0.5"),
    ("overhead-risk", "overhead: { pm: 0.20, qa: 0.15, risk: 0.15 }", "overhead: {{ pm: 0.20, qa: 0.15, risk: {v} }}",
     "discovery.overhead.risk", 0.30, 0.31,
     "project.yaml: discovery.overhead.risk: Input should be less than or equal to 0.3"),
]


@pytest.mark.parametrize(("needle", "repl", "path", "at_bound", "over", "refusal"),
                         [(r[1], r[2], r[3], r[4], r[5], r[6]) for r in LIMIT_ROWS],
                         ids=[r[0] for r in LIMIT_ROWS])
def test_limit_at_the_bound_and_just_over_it(repo, proj, needle, repl, path, at_bound, over, refusal):
    f = proj / "project.yaml"
    text = f.read_text()
    assert needle in text  # the template changed otherwise: say so instead of a confusing value mismatch
    f.write_text(text.replace(needle, repl.format(v=at_bound)))
    value = load_definition(repo).project
    for part in path.split("."):
        value = getattr(value, part)
    assert value == at_bound
    f.write_text(text.replace(needle, repl.format(v=over)))
    assert problems(repo) == [refusal]


def test_two_bad_files_give_both_problems(repo, proj):
    (proj / "project.yaml").write_text("- one\n- two\n")
    (proj / "roles" / "extra.md").write_text("---\n- one\n- two\n---\nbody\n")
    assert problems(repo) == ["project.yaml: expected a mapping at the top level",
                              "roles/extra.md: front matter must be a mapping"]