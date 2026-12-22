"""Exit check of M3: a toy project goes from Discovery to one merged task, driven from the API.

Everything is driven over HTTP. The agents are scripted with the fake SDK client: they call the moshpit
tools (brief_update, design_write, plan_write, done, review_report) like the model would. Run with -s to
see the summary.
"""

from tests.flow_env import BRIEF, GOOD_ADD, MOCKUP, PLAN, _architect_script, _lead_script, builder, make_api


def test_toy_project_from_intake_to_one_merged_task(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    steps = []

    def step(text):
        steps.append(text)

    async def analyst(client, text, tools):
        if text.startswith("Discovery for project"):
            await tools.brief_update("goal", "A function that adds two numbers.", False)
            await tools.brief_update("users", "Developers.", True)
        elif text.startswith("Challenge round"):
            await tools.challenge_write("Serves the goal.", "ok")
        else:  # the human answered
            for k, v in BRIEF.items():
                await tools.brief_update(k, v, True)
            await tools.discovery_ready("brief done")

    async def designer(client, text, tools):
        await tools.design_write("home", MOCKUP if "asks for changes" not in text else MOCKUP.replace("Add", "Sum"), "Home")

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "matches the spec", [])

    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.script.on.update({"analyst": analyst, "architect": _architect_script, "lead": _lead_script,
                            "designer": designer, "reviewer": reviewer,
                            "backend-dev": builder({"add.py": GOOD_ADD})})

        # Discovery: chat with both agents, attachment, documents fill up, challenge, verdict, sign
        f.ok(f.post("/discovery/messages", {"text": "I want an add function."}), 202)
        f.until(lambda: f.get("/discovery").json()["brief"]["required_complete"] == 1, "first answers")
        f.ok(f.post("/discovery/material", params={"filename": "notes.md"}, content=b"# notes\n"), 201)
        f.ok(f.post("/discovery/messages", {"text": "Python only. Scope is just add().", "to": "analyst"}), 202)
        d = f.until(lambda: (d := f.get("/discovery").json())["stage"] == "ready" and d, "discovery ready")
        step(f"discovery: brief {d['brief']['required_complete']}/{d['brief']['required_total']}, architecture "
             f"{d['architecture']['required_complete']}/{d['architecture']['required_total']}, material "
             f"{[m['name'] for m in d['material']]}, verdict best={d['verdict']['best']}")
        sign = f.ok(f.post("/discovery/sign"), 201)["approval"]
        f.ok(f.decide(sign["id"]))
        assert f.phase()["design"] == "active"
        step(f"discovery: signed ({sign['id']}), phase design active")

        # Design: v1, a pinned comment, request changes, v2, approve
        f.ok(f.post("/design/start"), 201)
        f.until(lambda: f.get("/design").json()["versions"][0]["screens"], "v1 screens")
        f.ok(f.post("/design/comments", {"screen": "home", "x": 40, "y": 60, "text": "Say Sum, not Add."}), 201)
        r = f.ok(f.post("/design/request-changes"), 201)
        f.until(lambda: "Design v2: home" in f.git("log", "--format=%s"), "v2 written and rendered")
        d = f.get("/design").json()
        step(f"design: versions {[v['version'] for v in d['versions']]}, v2 requested with {r['comments_sent']} comment, "
             f"png {(f.repo / '.moshpit/design/v2/home.png').exists()}")
        appr = f.ok(f.post("/design/approve", {"version": 2}), 201)["approval"]
        f.ok(f.decide(appr["id"]))
        assert f.phase()["build"] == "active" and f.get("/design").json()["accepted"] == 2
        step("design: v2 accepted, phase build active")

        # Build: plan, spec gate, assign, build, tests, review, merge gate, local merge
        ids = f.plan_and_approve_specs(PLAN)
        tid = ids[0]
        f.until(lambda: f.task(tid)["status"] == "ready", "spec approved")
        step(f"build: plan wrote {len(ids)} task(s), spec gate approved, {tid} ready (role {f.task(tid)['role_id']})")
        f.ok(f.post("/build/dispatch"))
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "tests and review")
        c = f.get(f"/tasks/{tid}/checks").json()
        step(f"build: {tid} built by A-05, tests {[r['outcome'] for r in c['results']]}, review {[r['verdict'] for r in c['reviews']]}")
        m = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
        done = f.ok(f.decide(m["approval"]["id"]))
        assert done["effects"]["merge"]["outcome"] == "merged"
        step(f"build: merge gate approved, merged {done['effects']['merge']['commit'][:8]} into main (local, no push)")

        assert f.task(tid)["status"] == "done"
        assert (f.repo / "add.py").read_text() == GOOD_ADD
        assert f.git("log", "--merges", "--format=%s").startswith(f"Merge task/{tid}")
        assert f.git("remote") == ""
        assert f.get("/roadmap").json()["milestones"][0]["status"] == "done"
        acts = [a["action"] for a in f.get("/audit", params={"limit": 200}).json()["items"]]
        for a in ("updated discovery section", "advanced phase", "wrote mockup", "wrote plan", "ran tests", "reported review", "merged task"):
            assert a in acts, a

    print("\nM3 exit check: discovery -> design -> build -> merged task")
    for s in steps:
        print("  " + s)
