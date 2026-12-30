"""The timer of the server takes the plan pull request one step on before the task merges of a project. The repository on
the server is a real bare one; `gh` is fake and holds the task's pull request and the plan's. No network, no wall clock."""

from tests.test_flow import build_flow  # noqa: F401  (build_flow is a fixture)
from tests.test_github_merge import said
from tests.test_github_wait import waiting_task
from tests.test_plan_merge import Server
from tests.test_plan_pr import GitHub
from tests.test_pr_ready import app  # noqa: F401  (app is a fixture)
from tests.test_push_caller import forge, needs_sandbox  # noqa: F401  (forge is a fixture)
from tests.test_push_task import run_git

pytestmark = needs_sandbox

WAITS = ("The plan pull request is not merged. It changes files that moshpit does not merge by itself: "
         ".moshpit/gates.yaml. A person merges it on GitHub. Task merges wait for it.")


class Both:
    """GitHub with the pull request of the task and those of the plan. The checks are the task's."""

    def __init__(self, task, number):
        self.task, self.number = task, number
        self.gh = GitHub(task.app.server)
        self.gh.pulls[number] = {"branch": f"task/{task.tid}", "pull": task.pull}
        self.plan = Server(self.gh)

    def __call__(self, argv, stdin=None, cwd=None, env=None):
        parts = argv[2].split("?")[0].split("/")
        of_the_task = str(self.number) in parts if "pulls" in parts[:-1] else parts[-1] != "pulls"
        return (self.task if of_the_task else self.plan)(argv, stdin=stdin, cwd=cwd, env=env)


def world(app):  # noqa: F811
    """A task at its merge gate, green on GitHub, in a project whose plan files GitHub's main does not have yet."""
    m = waiting_task(app, plan_merged=False)
    m.runs = [said()]
    number = app.f.sql("SELECT pr_number FROM task WHERE id = ?", m.tid)[0]["pr_number"]
    m.both = app.flow.pr_runner = Both(m, number)
    m.plan_page = lambda: [e["text"] for e in app.f.ok(app.f.c.get("/v1/projects/demo/next"))["merge_waits"]
                           if e["id"] == ""]
    m.plan_branches = lambda: [r for r in run_git(app.server, "for-each-ref", "--format=%(refname)").split()
                               if "plan/" in r]
    return m


def test_a_task_is_merged_only_after_the_first_plan_pull_request(app):  # noqa: F811
    m = world(app)
    m.decide()
    m.look()
    m.look(after=120)
    assert m.plan_branches() == ["refs/heads/plan/1"] and len(m.both.gh.pulls) == 2
    # GitHub's main was read for the plan; nothing of the task was read, and no merge call was sent
    assert m.status() == "review" and {end for end, _ in m.calls} == {"branch"}
    assert not m.both.plan.merges and m.plan_page() == [WAITS]  # it changes the gate rules: a person merges it
    plan = next(n for n, p in m.both.gh.pulls.items() if p["branch"] == "plan/1")
    m.both.gh.close(plan, merged=True)  # the person merges it on GitHub
    m.look()
    assert m.plan_page() == [] and m.status() == "review"  # the task's green has to last
    m.look(after=120)
    assert m.status() == "done" and m.merge_calls() == [{"sha": m.sha, "merge_method": "merge"}]
    run_git(app.f.repo, "merge-base", "--is-ancestor", m.both.gh.pulls[plan]["pull"]["head"]["sha"], "main")


def test_switched_off_the_timer_calls_nothing_for_the_plan(app):  # noqa: F811
    m = world(app)
    app.flow.merge_on_github = False
    m.look()
    m.look(after=3 * 3600)
    assert not m.calls and not m.both.gh.calls and m.plan_branches() == []
    assert not app.f.sql("SELECT 1 FROM audit_event WHERE action LIKE 'plan p%'")
    assert app.f.ok(app.f.c.get("/v1/projects/demo/next"))["merge_waits"] == []
