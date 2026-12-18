"""Lead handoff to a fresh session: trigger check, handoff file, setting, and the restart on Sonnet. Fake SDK."""

import asyncio
import json
import time

import pytest

from moshpit.handoff import HandoffConfig, build_handoff, check_trigger, read_config
from moshpit.integrations.config import ConfigError
from tests.test_lead import Crew, env, lead_agent  # noqa: F401  (env is a fixture)

CFG = HandoffConfig()


# trigger -------------------------------------------------------------------------------------------

def trig(**kw):
    base = dict(merged=0, phase_start="build", phase_now="build", context_tokens=None, age_s=1000.0)
    return check_trigger(CFG, **{**base, **kw})


def test_trigger_fires_on_merged_tasks_phase_change_or_context_size():
    assert trig() is None
    assert trig(merged=2) is None and trig(merged=3) == "merged_tasks"
    assert trig(phase_now="review") == "phase_change"
    assert trig(context_tokens=99_999) is None and trig(context_tokens=100_000) == "context_size"


def test_trigger_waits_for_the_minimum_age_so_a_restart_cannot_loop():
    assert trig(merged=5, age_s=10.0) is None
    assert trig(context_tokens=500_000, age_s=299.0) is None
    assert trig(merged=5, age_s=300.0) == "merged_tasks"


def test_trigger_is_off_when_disabled():
    assert check_trigger(HandoffConfig(enabled=False), merged=9, phase_start="a", phase_now="b",
                         context_tokens=10**6, age_s=10**6) is None


# setting -------------------------------------------------------------------------------------------

def write_cfg(tmp_path, text):
    (tmp_path / "integrations.yaml").write_text(text)


def test_setting_defaults_when_file_project_or_section_is_missing(tmp_path):
    assert read_config(None, "demo") == CFG
    assert read_config(tmp_path, "demo") == CFG
    write_cfg(tmp_path, "other: {}\n")
    assert read_config(tmp_path, "demo") == CFG
    write_cfg(tmp_path, "demo:\n  lead_handoff:\n")  # null section
    assert read_config(tmp_path, "demo") == CFG
    assert CFG.enabled and CFG.model == "sonnet" and CFG.context_tokens == 100_000 and CFG.merged_tasks == 3


def test_setting_reads_values(tmp_path):
    write_cfg(tmp_path, "demo:\n  lead_handoff: {enabled: false, model: haiku, merged_tasks: 1,"
                        " context_tokens: 50000, min_age_s: 0}\n")
    c = read_config(tmp_path, "demo")
    assert (c.enabled, c.model, c.merged_tasks, c.context_tokens) == (False, "haiku", 1, 50000)
    assert c.min_age_s == 300 and c.min_age_set == 0  # below the floor: raised, and the configured value is kept


@pytest.mark.parametrize("body", [
    "demo:\n  lead_handoff: yes\n",
    "demo:\n  lead_handoff: {enabled: maybe}\n",
    "demo:\n  lead_handoff: {model: ''}\n",
    "demo:\n  lead_handoff: {context_tokens: 0}\n",
    "demo:\n  lead_handoff: {merged_tasks: true}\n",
    "demo:\n  lead_handoff: {colour: red}\n",
    "demo: [unclosed\n",
])
def test_setting_that_cannot_be_read_is_an_error(tmp_path, body):
    write_cfg(tmp_path, body)
    with pytest.raises(ConfigError):
        read_config(tmp_path, "demo")


# handoff file --------------------------------------------------------------------------------------

def test_handoff_file_is_built_from_the_database(env):
    t1 = env.task("Build the thing", status="review")
    t2 = env.task("Write docs", status="ready")
    env.conn.execute("UPDATE agent SET status = 'running', task_id = ?, step = 'writing tests' "
                     "WHERE project_id = 'demo' AND id = 'A-05'", (t1,))
    env.conn.commit()
    a = build_handoff(env.conn, "demo", reason="merged_tasks")
    b = build_handoff(env.conn, "demo", reason="merged_tasks")
    assert a.split("\n", 3)[2:] == b.split("\n", 3)[2:]  # same state, same text (timestamp line aside)
    assert "merged_tasks" in a
    assert "A-05" in a and "writing tests" in a and t1 in a and t2 in a
    assert "review" in a and "ready" in a
    assert ".moshpit/decisions.md" in a
    assert "Notes from the previous session" not in a


def test_handoff_file_next_steps_follow_the_state(env):
    a = build_handoff(env.conn, "demo", reason="phase_change")
    assert "Nothing is waiting" in a
    t = env.task("Fix it", status="stuck")
    assert f"{t} is stuck" in build_handoff(env.conn, "demo", reason="phase_change")


def test_notes_are_cut_to_the_cap(env):
    text = build_handoff(env.conn, "demo", reason="context_size", notes="word " * 500)
    assert "Notes from the previous session" in text
    assert text.count("word") == 200 and "[cut]" in text
    assert "short note" in build_handoff(env.conn, "demo", reason="context_size", notes="short note")


# restart -------------------------------------------------------------------------------------------

def la(env, **kw):
    return lead_agent(env, **kw)


async def merged(lead, n=1):
    for _ in range(n):
        await lead._on_event({"project_id": "demo", "kind": "merge", "outcome": "merged", "task_id": "T-1"})


def test_merges_hand_the_lead_to_a_fresh_sonnet_session_with_the_file(env):
    crew = Crew(env)

    async def go():
        lead = la(env, clock=lambda: time.time() + env.now - 1_000_000)
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        env.now += 1000
        await merged(lead, 2)
        assert env.mgr.lead_runs("demo")[0][1] == "A-01.1"  # two merges are not a milestone
        await merged(lead, 1)
        await env.until(lambda: len(crew.lead_prompts) == 2)
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    first, second = env.run("A-01.1"), env.run("A-01.2")
    assert first["exit_reason"] == "handoff" and second["handoff_from"] == "A-01.1"
    assert second["model"] == "sonnet" and env.client(-1).options.model == "sonnet"
    p = crew.lead_prompts[1]
    assert p.startswith("You are the lead agent") and "# Project digest" in p
    assert "merged_tasks" in p and "Next steps" in p
    audit = env.q("SELECT action, detail FROM audit_event WHERE action = 'lead handoff'")
    assert len(audit) == 1 and json.loads(audit[0]["detail"])["reason"] == "merged_tasks"


def test_the_merge_count_starts_again_in_the_new_session(env):
    crew = Crew(env)

    async def go():
        lead = la(env, clock=lambda: time.time() + env.now - 1_000_000)
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        env.now += 1000
        await merged(lead, 3)
        await env.until(lambda: len(crew.lead_prompts) == 2)
        await env.settle()
        env.now += 1000
        await merged(lead, 2)
        await env.settle()
        assert env.mgr.lead_runs("demo")[0][1] == "A-01.2"
        await env.mgr.stop_all()

    asyncio.run(go())


def test_context_size_is_the_fallback_trigger_on_the_tick(env):
    crew = Crew(env)
    env.sdk.contexts = [{"totalTokens": 120_000, "maxTokens": 1_000_000}]

    async def go():
        lead = la(env, clock=lambda: time.time() + env.now - 1_000_000)
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.settle()
        env.now += 1000
        await lead.tick()
        await env.until(lambda: len(crew.lead_prompts) == 2)
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert env.run("A-01.1")["exit_reason"] == "handoff"
    detail = json.loads(env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff'")[0]["detail"])
    assert detail["reason"] == "context_size"


def test_phase_change_is_a_milestone(env):
    crew = Crew(env)

    async def go():
        lead = la(env, clock=lambda: time.time() + env.now - 1_000_000)
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await lead.tick()  # takes the baseline
        env.now += 1000
        env.conn.execute("UPDATE project SET current_phase = 'other' WHERE id = 'demo'")
        env.conn.commit()
        await lead.tick()
        await env.until(lambda: len(crew.lead_prompts) == 2)
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert env.run("A-01.1")["exit_reason"] == "handoff"


def test_switched_off_the_lead_keeps_running(env, tmp_path):
    crew = Crew(env)
    (env.mgr.data_dir).mkdir(parents=True, exist_ok=True)
    (env.mgr.data_dir / "integrations.yaml").write_text("demo:\n  lead_handoff: {enabled: false}\n")

    async def go():
        lead = la(env, clock=lambda: time.time() + env.now - 1_000_000)
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        env.now += 1000
        await merged(lead, 5)
        await lead.tick()
        await env.settle()
        assert env.mgr.lead_runs("demo")[0][1] == "A-01.1"
        await env.mgr.stop_all()

    asyncio.run(go())
    assert len(crew.lead_prompts) == 1


def test_an_unreadable_setting_skips_the_handoff_and_is_audited_once(env):
    crew = Crew(env)
    env.mgr.data_dir.mkdir(parents=True, exist_ok=True)
    (env.mgr.data_dir / "integrations.yaml").write_text("demo:\n  lead_handoff: {merged_tasks: nope}\n")

    async def go():
        lead = la(env, clock=lambda: time.time() + env.now - 1_000_000)
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        env.now += 1000
        await merged(lead, 5)
        await lead.tick()
        await lead.tick()
        await env.settle()
        assert env.mgr.lead_runs("demo")[0][1] == "A-01.1"
        await env.mgr.stop_all()

    asyncio.run(go())
    rows = env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff skipped'")
    assert len(rows) == 1 and json.loads(rows[0]["detail"])["outcome"] == "invalid_config"


def test_a_note_the_lead_saved_goes_into_the_file_capped(env):
    crew = Crew(env)

    async def go():
        lead = la(env, clock=lambda: time.time() + env.now - 1_000_000)
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.settle()
        await env.tools["A-01.1"].handoff("Lead note: watch T-7 closely.")
        env.now += 1000
        await lead.handoff("demo", "requested")
        await env.until(lambda: len(crew.lead_prompts) == 2)
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert "watch T-7 closely" in crew.lead_prompts[1]


# model, failed start, loops, caps ------------------------------------------------------------------

def lead_clock(env):
    return lambda: time.time() + env.now - 1_000_000


def set_model(env, model):
    env.conn.execute("UPDATE agent SET model = ? WHERE project_id = 'demo' AND id = 'A-01'", (model,))
    env.conn.commit()


def one_handoff(env, model=None, cfg_text=None):
    crew = Crew(env)
    if cfg_text:
        env.mgr.data_dir.mkdir(parents=True, exist_ok=True)
        (env.mgr.data_dir / "integrations.yaml").write_text(cfg_text)
    set_model(env, model)

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        env.now += 1000
        await merged(lead, 3)
        await env.until(lambda: len(crew.lead_prompts) == 2)
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_lead_with_its_own_model_keeps_it(env):
    one_handoff(env, model="opus")
    assert env.run("A-01.2")["model"] == "opus" and env.agent("A-01")["model"] == "opus"


def test_a_local_lead_stays_local(env):
    cfg = "demo:\n  models:\n    endpoints:\n      box: {url: 'http://127.0.0.1:9', context: 300000}\n"
    one_handoff(env, model="local:box/qwen", cfg_text=cfg)
    assert env.run("A-01.2")["model"] == "local:box/qwen" and env.agent("A-01")["model"] == "local:box/qwen"


def test_a_seat_lead_gets_the_model_of_the_setting(env):
    one_handoff(env, model=None)
    assert env.run("A-01.2")["model"] == "sonnet"


def test_an_invalid_setting_model_skips_the_handoff_and_leaves_the_agent_alone(env):
    crew = Crew(env)
    env.mgr.data_dir.mkdir(parents=True, exist_ok=True)
    (env.mgr.data_dir / "integrations.yaml").write_text("demo:\n  lead_handoff: {model: 'local:nope/x'}\n")

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        env.now += 1000
        await merged(lead, 3)
        await lead.tick()
        await env.settle()
        assert env.mgr.lead_runs("demo")[0][1] == "A-01.1"
        await env.mgr.stop_all()

    asyncio.run(go())
    assert env.agent("A-01")["model"] is None
    rows = env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff skipped'")
    assert len(rows) == 1 and json.loads(rows[0]["detail"])["outcome"] == "invalid_model"


def test_a_failed_start_leaves_the_old_lead_running_and_audits_once(env, monkeypatch):
    crew = Crew(env)

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        real = env.mgr._launch

        async def broken(e):
            raise RuntimeError("seat login failed")

        monkeypatch.setattr(env.mgr, "_launch", broken)
        env.now += 1000
        await merged(lead, 3)
        await env.settle()
        assert env.mgr.lead_runs("demo")[0][1] == "A-01.1"  # still the old one, still working
        await merged(lead, 3)  # inside the back-off: no second try, no second row
        await lead.tick()
        assert env.mgr.lead_runs("demo")[0][1] == "A-01.1" and len(env.q("SELECT id FROM run")) == 1
        monkeypatch.setattr(env.mgr, "_launch", real)
        env.now += 700  # the back-off is over
        await merged(lead, 3)
        await env.until(lambda: len(crew.lead_prompts) == 2)
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    failed = env.q("SELECT object_id, detail FROM audit_event WHERE action = 'lead handoff failed'")
    assert len(failed) == 1 and failed[0]["object_id"] == "A-01.1" and "seat login" in failed[0]["detail"]
    ok = env.q("SELECT object_id FROM audit_event WHERE action = 'lead handoff'")
    assert [r["object_id"] for r in ok] == ["A-01.3"]  # the new run id (A-01.2 was the one that did not start)
    assert env.run("A-01.1")["exit_reason"] == "handoff" and env.agent("A-01")["model"] == "sonnet"


def test_a_failed_start_does_not_change_the_model(env, monkeypatch):
    crew = Crew(env)

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)

        async def broken(e):
            raise RuntimeError("no")

        monkeypatch.setattr(env.mgr, "_launch", broken)
        env.now += 1000
        await merged(lead, 3)
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert env.agent("A-01")["model"] is None


def test_min_age_zero_cannot_cause_a_restart_loop_and_is_audited_once(env):
    crew = Crew(env)
    env.sdk.contexts = [{"totalTokens": 120_000, "maxTokens": 1_000_000}]  # every session is over the limit at once
    env.mgr.data_dir.mkdir(parents=True, exist_ok=True)
    (env.mgr.data_dir / "integrations.yaml").write_text("demo:\n  lead_handoff: {min_age_s: 0, context_tokens: 1000}\n")

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.settle()
        for _ in range(5):  # ticks without time passing: the floor holds
            await lead.tick()
            await env.settle()
        assert len(crew.lead_prompts) == 1
        env.now += 301
        await lead.tick()
        await env.until(lambda: len(crew.lead_prompts) == 2)
        await env.settle()
        env.now -= 301  # run start times are real time in this test: the new session is brand new again
        for _ in range(5):
            await lead.tick()
            await env.settle()
        assert len(crew.lead_prompts) == 2
        await env.mgr.stop_all()

    asyncio.run(go())
    rows = env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff config'")
    assert len(rows) == 1 and json.loads(rows[0]["detail"])["configured"] == 0


def test_no_more_than_three_handoffs_an_hour(env):
    crew = Crew(env)
    env.sdk.contexts = [{"totalTokens": 120_000, "maxTokens": 1_000_000}]

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        for i in range(6):
            env.now += 301
            await lead.tick()
            await env.until(lambda: len(env.mgr.lead_runs("demo")) == 1)
            await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert len(env.q("SELECT id FROM audit_event WHERE action = 'lead handoff'")) == 3
    caps = env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff skipped'")
    assert len(caps) == 1 and json.loads(caps[0]["detail"])["outcome"] == "cap"


# the file at the switch, caps, paths, the switch off ------------------------------------------------

def test_the_file_is_built_at_the_turn_end_and_keeps_the_note_in_its_own_section(env):
    crew = Crew(env)

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.settle()
        tid = env.task("Early task", status="ready")
        live = env.mgr.live[("demo", "A-01.1")]
        live.turn_active = True  # a turn is running
        await env.tools["A-01.1"].handoff("Lead note: watch the late task.")
        env.now += 1000
        assert await lead.handoff("demo", "requested")
        env.conn.execute("UPDATE task SET status = 'stuck' WHERE project_id = 'demo' AND id = ?", (tid,))
        env.conn.commit()
        late = env.task("Late task", status="review")  # changed by the same turn
        assert env.mgr.lead_runs("demo")[0][1] == "A-01.1"  # nothing happens before the turn ends
        await env.mgr._on_turn_end(live, {})
        await env.until(lambda: len(crew.lead_prompts) == 2)
        await env.settle()
        await env.mgr.stop_all()
        return tid, late

    tid, late = asyncio.run(go())
    p = crew.lead_prompts[1]
    assert f"{tid} is stuck" in p and late in p and "Late task" in p
    assert p.index("## Open tasks") < p.index("Notes from the previous session") and "watch the late task" in p


def test_the_file_has_caps_and_says_how_many_are_left_out(env):
    for i in range(100):
        env.task(f"Task number {i} " + "x" * 400, status="ready")
    text = build_handoff(env.conn, "demo", reason="merged_tasks")
    assert "70 more open tasks not shown" in text
    assert len(text) < 12_500 and "x" * 250 not in text  # every line is cut


def test_the_file_has_a_total_cap(env):
    for i in range(100):
        env.task(f"t{i}", status="stuck")
    text = build_handoff(env.conn, "demo", reason="merged_tasks")
    assert "more next steps not shown" in text and len(text) < 12_500


def test_home_paths_are_scrubbed_from_the_file(env, monkeypatch):
    monkeypatch.setattr("moshpit.privacy.os_user", lambda: "alex")
    monkeypatch.setattr("moshpit.privacy.Path.home", classmethod(lambda cls: type(cls("/")) ("/home/alex")))
    env.task("Fix /home/alex/secret/plan.md", status="ready")
    text = build_handoff(env.conn, "demo", reason="x", notes="see /home/alex/notes.txt")
    assert "/home/alex" not in text and "~/secret/plan.md" in text and "~/notes.txt" in text


def test_a_requested_handoff_respects_a_switched_off_setting_unless_forced(env):
    crew = Crew(env)
    env.mgr.data_dir.mkdir(parents=True, exist_ok=True)
    (env.mgr.data_dir / "integrations.yaml").write_text("demo:\n  lead_handoff: {enabled: false}\n")

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        assert not await lead.handoff("demo", "requested")
        assert not await lead.handoff("demo", "requested")
        assert env.mgr.lead_runs("demo")[0][1] == "A-01.1"
        assert await lead.handoff("demo", "requested", force=True)
        await env.until(lambda: len(crew.lead_prompts) == 2)
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    rows = env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff skipped'")
    assert len(rows) == 1 and json.loads(rows[0]["detail"])["outcome"] == "disabled"
