import pytest

from moshpit.loader import load_definition
from moshpit.template import TemplateError, slugify, write_template
from tests.conftest import run_git

ROLES = {"lead", "analyst", "designer", "planner", "backend-dev", "frontend-dev", "reviewer", "qa",
         "devops", "docs-writer", "agentic-engineer", "architect", "fetcher", "advisor", "po-agent", "test-agent"}

# role id -> (allow, deny), exactly as the template role files name them. The appraiser template role is not
# here: appraisal_writer.py fixes its one tool by role id in code, whatever its file says.
ROLE_TOOLS = {
    "advisor": (["Read", "Grep", "Glob"],
                ["Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch"]),
    "agentic-engineer": (["Read", "Edit", "Write", "Grep", "Glob", "Bash(pytest*)", "Bash(uv run*)",
                          "Bash(git add*)", "Bash(git commit*)"],
                         ["Bash(git push*)", "Bash(rm -rf*)"]),
    "analyst": (["Read", "Grep", "Glob", "WebFetch"], ["Bash(git push*)", "Bash(rm -rf*)"]),
    "architect": (["Read", "Grep", "Glob", "WebFetch"], ["Bash(git push*)", "Bash(rm -rf*)"]),
    "backend-dev": (["Read", "Edit", "Write", "Grep", "Glob", "Bash(pytest*)", "Bash(uv run*)",
                     "Bash(git add*)", "Bash(git commit*)"],
                    ["Bash(git push*)", "Bash(rm -rf*)"]),
    "designer": (["Read", "Grep", "Glob"], ["Bash(git push*)", "Bash(rm -rf*)"]),
    "devops": (["Read", "Edit", "Write", "Grep", "Glob", "Bash(pytest*)", "Bash(uv run*)",
                "Bash(git add*)", "Bash(git commit*)"],
               ["Bash(git push*)", "Bash(rm -rf*)"]),
    "docs-writer": (["Read", "Edit", "Write", "Grep", "Glob", "Bash(pytest*)", "Bash(uv run*)",
                     "Bash(git add*)", "Bash(git commit*)"],
                    ["Bash(git push*)", "Bash(rm -rf*)"]),
    "fetcher": (["ToolSearch", "WebFetch"], ["Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "WebSearch"]),
    "frontend-dev": (["Read", "Edit", "Write", "Grep", "Glob", "Bash(npm test*)", "Bash(npm run*)",
                      "Bash(git add*)", "Bash(git commit*)"],
                     ["Bash(git push*)", "Bash(rm -rf*)"]),
    "lead": (["Read", "Grep", "Glob"], ["Bash(git push*)", "Bash(rm -rf*)"]),
    "planner": (["Read", "Grep", "Glob"], ["Bash(git push*)", "Bash(rm -rf*)"]),
    "po-agent": (["Read", "Grep", "Glob"], ["Bash(git push*)", "Bash(rm -rf*)"]),
    "qa": (["Read", "Edit", "Write", "Grep", "Glob", "Bash(pytest*)", "Bash(npm test*)"],
           ["Bash(git push*)", "Bash(rm -rf*)"]),
    "reviewer": (["Read", "Grep", "Glob", "Bash(git diff*)", "Bash(git log*)", "Bash(git show*)"],
                 ["Bash(git push*)", "Bash(rm -rf*)"]),
    "test-agent": (["Read", "Edit", "Write", "Grep", "Glob", "Bash(pytest*)", "Bash(uv run*)",
                    "Bash(git add*)", "Bash(git commit*)"],
                   ["Bash(git push*)", "Bash(rm -rf*)"]),
}


def test_slugify():
    assert slugify("My Cool App!") == "my-cool-app"
    with pytest.raises(TemplateError):
        slugify("!!!")


def test_template_writes_valid_definition_and_commits(repo):
    pid = write_template(repo, "Demo App")
    assert pid == "demo-app"
    d = load_definition(repo)
    assert d.project.name == "Demo App"
    assert [p.id for p in d.project.phases] == ["discovery", "design", "build"]
    assert d.project.current_phase == "discovery"
    assert d.project.limits.max_parallel_agents == 6
    assert d.project.limits.queue_at == 0.85
    assert set(d.roles) == ROLES
    assert set(d.rule_sets) == {"process", "security", "mobile"}
    assert run_git(repo, "log", "-1", "--format=%s") == "Add moshpit project definition"
    assert run_git(repo, "status", "--porcelain") == ""


def test_roles_have_label_band_avatar_and_empty_mcp(repo):
    write_template(repo, "x")
    for r in load_definition(repo).roles.values():
        assert r.label and r.band_name
        assert r.avatar_family.base and r.avatar_family.color and r.avatar_family.glyph
        assert r.mcp_servers == []


def test_the_reviewer_reads_and_runs_no_code(repo):
    write_template(repo, "x")
    role = load_definition(repo).roles["reviewer"]
    assert role.mode == "plan"
    rules = list(role.tools.allow)
    assert rules and not any(r.startswith("Bash(") and not r.startswith(("Bash(git diff", "Bash(git log",
                                                                         "Bash(git show")) for r in rules), rules
    assert "Bash" not in rules
    assert "pytest" not in role.prompt and "uv run" not in role.prompt
    assert "test_command" in role.prompt


@pytest.mark.parametrize("role_id", sorted(ROLE_TOOLS))
def test_each_template_role_names_exactly_its_tools(repo, role_id):
    """The tool lists of the template role files, exact: a tool removed from or added to any role turns one row red."""
    assert set(ROLE_TOOLS) == ROLES  # a role added or dropped without its row here fails too
    write_template(repo, "x")
    allow, deny = ROLE_TOOLS[role_id]
    tools = load_definition(repo).roles[role_id].tools
    assert list(tools.allow) == allow, role_id
    assert list(tools.deny) == deny, role_id


def test_one_agent_per_role_with_stage_names(repo):
    d = load_definition((write_template(repo, "x"), repo)[1])
    assert sorted(a.role for a in d.agents.values()) == sorted(ROLES)
    assert len({a.stage_name for a in d.agents.values()}) == 16


def test_new_roles_agents_and_build_phase(repo):
    write_template(repo, "x")
    d = load_definition(repo)
    new = {"devops": ("DEVOPS", "Amp Room", "Rollback Riot"), "docs-writer": ("DOCS", "Liner Notes", "Liner Lou"),
           "agentic-engineer": ("AGENTIC", "Synths", "Prompt Injection"),
           "advisor": ("ADVISOR", "Tour Manager", "Detour Dee")}
    stage = {a.role: a.stage_name for a in d.agents.values()}
    for rid, (label, band, name) in new.items():
        assert (d.roles[rid].label, d.roles[rid].band_name, stage[rid]) == (label, band, name)
    families = [(r.avatar_family.color, r.avatar_family.glyph) for r in d.roles.values()]
    assert len(set(families)) == 16
    build = next(p for p in d.project.phases if p.id == "build")
    assert {"devops", "docs-writer", "agentic-engineer"} <= set(build.roles)
    assert "eval suite" in d.roles["agentic-engineer"].prompt


def test_gate_defaults(repo):
    write_template(repo, "x")
    g = load_definition(repo).gates
    assert g.autonomy == "supervised" and g.lead_role == "lead"
    assert g.gates["phase"].mode == g.gates["spec"].mode == g.gates["merge"].mode == "human"
    assert g.gates["risky"].actions["Bash(rm -rf*)"] == "deny"
    assert "Bash(git push*)" in g.gates["risky"].actions


def test_name_with_quotes_is_safe(repo):
    write_template(repo, 'Say "hi": a #1')
    assert load_definition(repo).project.name == 'Say "hi": a #1'


def test_refuses_existing_and_non_git(repo, tmp_path):
    write_template(repo, "x")
    with pytest.raises(TemplateError, match="already exists"):
        write_template(repo, "x")
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(TemplateError, match="not a git"):
        write_template(plain, "x")


def test_discovery_phase_architect_and_question_bank(repo):
    """Acceptance 1: phases discovery, design, build; twelve roles; A-12 Monolith Mayhem is the architect."""
    write_template(repo, "x")
    d = load_definition(repo)
    phases = {p.id: p for p in d.project.phases}
    assert list(phases) == ["discovery", "design", "build"]
    assert phases["discovery"].roles == ["analyst", "architect", "lead"] and phases["discovery"].outputs == ["brief", "architecture"]
    assert phases["discovery"].exit_gate == "phase" and "architect" in phases["design"].roles
    assert len(d.roles) == 16 and d.agents["A-12"].stage_name == "Monolith Mayhem" and d.agents["A-12"].role == "architect"
    a, b = d.roles["analyst"], d.roles["architect"]
    assert (a.name, a.label, a.band_name, a.model, a.mode) == ("Business analyst", "ANALYST", "Talent scout", "sonnet", "plan")
    assert (a.avatar_family.base, a.avatar_family.color, a.avatar_family.glyph, a.avatar_family.prop) == ("ticket", "teal", "chat", "mic")
    assert (b.label, b.band_name, b.model, b.mode) == ("ARCHITECT", "Blueprint", "opus", "plan")
    assert (b.avatar_family.base, b.avatar_family.color, b.avatar_family.glyph, b.avatar_family.prop) == ("arch", "violet", "layers", "setsquare")
    assert b.tools.allow == ["Read", "Grep", "Glob", "WebFetch"] and "Bash(git push*)" in b.tools.deny
    disc = d.project.discovery
    assert disc.type == ["generic"] and disc.max_task_hours == 40
    assert (disc.overhead.pm, disc.overhead.qa, disc.overhead.risk) == (0.20, 0.15, 0.15)
    import yaml
    bank = yaml.safe_load((repo / ".moshpit/discovery/question-bank.yaml").read_text())["types"]
    assert [t["id"] for t in bank] == ["generic", "ai", "llm", "integration", "mobile", "small"]
    for t in bank:
        assert t["name"] and t["description"]
        assert [g["group"] for g in t["analyst"]] == ["goal and request", "metric", "owner", "users", "scope and phases",
                                                      "acceptance", "pre-work", "budget", "privacy"]
        assert {"existing systems", "data", "access", "quality targets", "deployment"} <= {
            g["group"] for g in t["architect"]}


def test_process_rule_names_the_recorded_main_branch(repo):
    write_template(repo, "Demo", main_branch="trunk")
    process = (repo / ".moshpit" / "rules" / "process.md").read_text()
    assert "git merge trunk" in process and "git merge main" not in process
    assert load_definition(repo).project.main_branch == "trunk"


def test_process_rule_defaults_to_main(repo):
    write_template(repo, "Demo")
    assert "git merge main" in (repo / ".moshpit" / "rules" / "process.md").read_text()


@pytest.mark.parametrize("branch", ["-x", "", "a b", 'a"b', "a\\b", "a`b", "a#b", "a:b", "a\nb"])
def test_write_template_refuses_a_main_branch_it_cannot_use(repo, branch):
    with pytest.raises(TemplateError, match="main branch"):
        write_template(repo, "Demo", main_branch=branch)
    assert not (repo / ".moshpit").exists()


@pytest.mark.parametrize("branch", ["release/1.0", "v2_x", "trunk"])
def test_write_template_accepts_good_main_branches(repo, branch):
    write_template(repo, "Demo", main_branch=branch)
    process = (repo / ".moshpit" / "rules" / "process.md").read_text()
    assert f"git merge {branch}" in process
    assert load_definition(repo).project.main_branch == branch


def test_discovery_block_is_validated(repo):
    import pytest
    from moshpit.loader import LoadError
    write_template(repo, "x")
    f = repo / ".moshpit" / "project.yaml"
    f.write_text(f.read_text().replace("type: generic", "type: nonsense"))
    with pytest.raises(LoadError, match="discovery.type"):
        load_definition(repo)
    f.write_text(f.read_text().replace("type: nonsense", "type: ai").replace("pm: 0.20", "pm: 0.90"))
    with pytest.raises(LoadError, match="discovery.overhead.pm"):
        load_definition(repo)
