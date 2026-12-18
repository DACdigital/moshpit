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
    assert (c.enabled, c.model, c.merged_tasks, c.context_tokens, c.min_age_s) == (False, "haiku", 1, 50000, 0)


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
