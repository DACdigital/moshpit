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


def test_missing_folder(tmp_path):
    with pytest.raises(LoadError, match="folder not found"):
        load_definition(tmp_path)


@pytest.mark.parametrize("value", ["/etc/wts", "'..'", "../out", "a//b", "''"])
def test_a_worktree_dir_that_leaves_the_repo_is_a_problem_of_project_yaml(repo, proj, value):
    f = proj / "project.yaml"
    f.write_text(f.read_text().replace("worktree_dir: .worktrees", f"worktree_dir: {value}"))
    assert [p for p in problems(repo) if "worktree_dir" in p] == [
        "project.yaml: worktree_dir: worktree_dir must be a relative path of plain folder names inside the repo"]


def test_a_worktree_dir_through_a_link_is_a_problem_of_project_yaml(repo, proj, tmp_path):
    (repo / "wt").symlink_to(tmp_path)
    f = proj / "project.yaml"
    f.write_text(f.read_text().replace("worktree_dir: .worktrees", "worktree_dir: wt/x"))
    assert problems(repo) == ["project.yaml: worktree_dir: worktree_dir has a link or a file in its path"]


def test_bad_yaml_names_the_file(proj):
    (proj / "project.yaml").write_text("id: [unclosed\n")
    assert any(p.startswith("project.yaml: invalid YAML") for p in problems(proj.parent))


def test_unknown_field_in_role_is_reported(proj):
    f = proj / "roles" / "qa.md"
    f.write_text(f.read_text().replace("mode: build", "mode: build\nbogus: 1", 1))
    assert any("roles/qa.md" in p and "bogus" in p for p in problems(proj.parent))


def test_role_without_front_matter(proj):
    (proj / "roles" / "qa.md").write_text("just text")
    assert any("roles/qa.md: missing YAML front matter" in p for p in problems(proj.parent))


def test_role_id_must_match_file_name(proj):
    (proj / "roles" / "qa.md").rename(proj / "roles" / "tester.md")
    assert any("must match the file name" in p for p in problems(proj.parent))


def test_unknown_references(proj):
    f = proj / "agents" / "A-05.md"
    f.write_text(f.read_text().replace("role: backend-dev", "role: ghost"))
    g = proj / "roles" / "qa.md"
    g.write_text(g.read_text().replace("[process, security]", "[process, nope]"))
    ps = problems(proj.parent)
    assert any("unknown role 'ghost'" in p for p in ps)
    assert any("unknown rule set 'nope'" in p for p in ps)


def test_phase_with_unknown_role(proj):
    f = proj / "project.yaml"
    f.write_text(f.read_text().replace("[analyst, architect, lead]", "[analyst, architect, wizard]"))
    assert any("unknown role 'wizard'" in p for p in problems(proj.parent))


def test_duplicate_stage_name(proj):
    a = (proj / "agents" / "A-01.md").read_text()
    stage = [ln for ln in a.splitlines() if ln.startswith("stage_name:")][0]
    f = proj / "agents" / "A-02.md"
    lines = [stage if ln.startswith("stage_name:") else ln for ln in f.read_text().splitlines()]
    f.write_text("\n".join(lines) + "\n")
    assert any("already used" in p for p in problems(proj.parent))


def test_deny_only_for_risky_and_reviewer_needs_role(proj):
    (proj / "gates.yaml").write_text(
        "gates:\n  merge: { mode: deny }\n  spec: { mode: reviewer }\n")
    ps = problems(proj.parent)
    assert any("deny is only allowed for the risky gate" in p for p in ps)
    assert any("no reviewer_role" in p for p in ps)


def test_limits_default_when_absent(proj):
    f = proj / "project.yaml"
    f.write_text(f.read_text().split("limits:")[0])
    d = load_definition(proj.parent)
    assert d.project.limits.max_parallel_agents == 6 and d.project.limits.queue_at == 0.85


def test_gate_rule_levels(proj):
    (proj / "gates.yaml").write_text(
        "gates:\n  merge: { mode: human }\n  risky:\n    default: human\n    actions:\n"
        "      'Bash(rm -rf*)': deny\n"
        "roles:\n  qa:\n    merge: { mode: auto }\n    risky:\n      actions:\n        'Bash(pip*)': auto\n")
    rules = {(r["gate"], r["role_id"], r["action_pattern"]): r["level"]
             for r in load_definition(proj.parent).gate_rules}
    assert rules[("risky", "qa", "Bash(pip*)")] == 1
    assert rules[("risky", None, "Bash(rm -rf*)")] == 2
    assert rules[("merge", "qa", None)] == 3
    assert rules[("merge", None, None)] == 4


def test_agent_setup_accepts_mcp_servers(proj):
    f = proj / "agents" / "A-05.md"
    f.write_text(f.read_text().replace("setup: {}", "setup:\n  mcp_servers: [github]"))
    assert load_definition(proj.parent).agents["A-05"].setup.mcp_servers == ["github"]
