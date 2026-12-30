"""Lead handoff to a fresh session: trigger check, handoff file, setting, and the restart on Sonnet. Fake SDK."""

import asyncio
import json
import time

import pytest

from moshpit import commands, db
from moshpit.handoff import HandoffConfig, build_handoff, check_trigger, read_config
from moshpit.integrations.config import ConfigError
from tests.command_store import set_setting
from tests.test_lead import Crew, env, lead_agent  # noqa: F401  (env is a fixture)
from tests.waiting import WAIT_S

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


def test_a_setting_file_that_is_not_utf8_or_is_a_directory_is_an_error_without_the_path(tmp_path):
    (tmp_path / "integrations.yaml").write_bytes(b"demo:\n  lead_handoff: {model: \xff\xfe}\n")
    with pytest.raises(ConfigError) as e:
        read_config(tmp_path, "demo")
    assert str(e.value).startswith("integrations.yaml cannot be read: UnicodeDecodeError")
    (tmp_path / "integrations.yaml").unlink()
    (tmp_path / "integrations.yaml").mkdir()
    with pytest.raises(ConfigError) as e:
        read_config(tmp_path, "demo")
    assert "IsADirectoryError" in str(e.value) and str(tmp_path) not in str(e.value)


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
        lead = la(env, clock=lead_clock(env))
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
        lead = la(env, clock=lead_clock(env))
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
        lead = la(env, clock=lead_clock(env))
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
        lead = la(env, clock=lead_clock(env))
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
        lead = la(env, clock=lead_clock(env))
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
        lead = la(env, clock=lead_clock(env))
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
        lead = la(env, clock=lead_clock(env))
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


def test_a_note_that_cannot_be_read_stops_the_handoff_instead_of_dropping_the_note(env):
    crew = Crew(env)

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.settle()
        await env.tools["A-01.1"].handoff("Lead note: watch T-7 closely.")
        note = env.mgr.data_dir / "handoff" / "lead-demo" / "A-01.1.md"
        note.write_bytes(b"watch T-7 \xff\xfe closely")  # not UTF-8
        env.now += 1000
        await lead.handoff("demo", "requested")
        await env.settle()
        assert env.mgr.lead_runs("demo")[0][1] == "A-01.1" and len(crew.lead_prompts) == 1  # the old lead stays
        await env.mgr.stop_all()

    asyncio.run(go())
    failed = env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff failed'")
    assert len(failed) == 1
    err = json.loads(failed[0]["detail"])["error"]
    assert "A-01.1.md cannot be read: UnicodeDecodeError" in err and str(env.mgr.data_dir) not in err


# model, failed start, loops, caps ------------------------------------------------------------------

def lead_clock(env):
    return lambda: time.time() + env.now - 1_000_000  # noqa: TID251  a timestamp value shifted by the fake clock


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


def test_a_seat_lead_whose_file_names_a_model_outside_the_setting_list_is_handed_off(env):
    env.conn.execute("UPDATE agent SET setup = json_set(setup, '$.model', 'sonnet[1m]') WHERE project_id = 'demo' AND id = 'A-01'")
    one_handoff(env, model=None)
    assert env.run("A-01.2")["model"] == "sonnet[1m]"  # what a run start accepts


def test_a_seat_lead_gets_the_model_of_the_setting(env):
    one_handoff(env, model=None)
    assert env.run("A-01.2")["model"] == "sonnet"


def test_the_model_a_person_gave_the_lead_outlives_a_handoff(env):
    env.conn.execute("UPDATE agent SET setup = json_set(setup, '$.model', 'opus') WHERE project_id = 'demo' AND id = 'A-01'")
    one_handoff(env, model=None)
    assert env.run("A-01.2")["model"] == "opus" and env.agent("A-01")["model"] is None
    [said] = env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff'")
    assert json.loads(said["detail"])["model"] == "opus"  # not the model of the hand-off setting


def test_a_model_a_person_gives_the_lead_during_a_handoff_is_not_written_over(env):
    real = env.mgr.handoff_now

    async def meanwhile(*args):  # after the handoff chose its model, before the fresh run is made
        env.conn.execute("UPDATE agent SET setup = json_set(setup, '$.model', 'opus') WHERE id = 'A-01'")
        env.conn.commit()
        return await real(*args)

    env.mgr.handoff_now = meanwhile
    one_handoff(env, model=None)
    assert env.run("A-01.2")["model"] == "opus" and env.agent("A-01")["model"] is None
    [said] = env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff'")
    assert json.loads(said["detail"])["model"] == "opus"  # what the new run used, not what was chosen before it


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


def break_second_start(monkeypatch, env, before=None):
    """The second SDK client fails in connect(): a real failing start, through _drive, _finish and the queue."""
    from tests.fakes import FakeClient
    real = FakeClient.connect

    async def connect(self):
        if len(env.sdk.clients) >= 2 and self is env.sdk.clients[-1]:
            if before:
                before()
            raise RuntimeError("connect failed")
        await real(self)

    monkeypatch.setattr(FakeClient, "connect", connect)


async def queue_texts(env, run_id, texts):
    lv = env.mgr.live[("demo", run_id)]
    await env.until(lambda: not lv.turn_active)  # the first turn is over
    lv.turn_active = True
    for t in texts:
        await env.mgr.send_message("demo", run_id, t)
    lv.turn_active = False
    return lv


def test_a_start_that_fails_leaves_the_agent_row_and_the_restart_budget_alone(env, monkeypatch):
    crew = Crew(env)
    break_second_start(monkeypatch, env)
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        env.now += 1000
        await merged(lead, 3)
        await env.until(lambda: env.q("SELECT id FROM audit_event WHERE action = 'lead handoff failed'"))
        await env.settle()
        seen["restarts"] = list(lead._restarts["demo"])
        seen["agent"] = env.agent("A-01")
        assert env.mgr.lead_runs("demo")[0][1] == "A-01.1"
        await env.mgr.stop_all()

    asyncio.run(go())
    assert env.run("A-01.2")["status"] == "failed"  # the new run really failed through _finish
    assert seen["restarts"] == []
    assert env.q("SELECT id FROM audit_event WHERE action = 'restarted lead'") == []
    assert seen["agent"]["status"] != "failed" and seen["agent"]["step"] != "queued"
    assert seen["agent"]["session_id"] == env.run("A-01.1")["session_id"]
    assert len(env.q("SELECT id FROM audit_event WHERE action = 'lead handoff failed'")) == 1


def test_a_failed_switch_writes_one_error_event_with_the_scrubbed_reason(env, monkeypatch):
    """The fresh run's connect fails mid-switch: the agent row is as it was before the switch, and exactly one
    error event carries the exception's reason, scrubbed of the home path."""
    from pathlib import Path

    from tests.fakes import FakeClient
    crew = Crew(env)
    home = str(Path.home())
    real = FakeClient.connect

    async def connect(self):
        if len(env.sdk.clients) >= 2 and self is env.sdk.clients[-1]:
            raise RuntimeError(f"connect failed for {home}/.claude/projects/demo")
        await real(self)

    monkeypatch.setattr(FakeClient, "connect", connect)
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        lv = env.mgr.live[("demo", "A-01.1")]
        await env.until(lambda: not lv.turn_active)
        before = env.agent("A-01")
        env.now += 1000
        await merged(lead, 3)
        await env.settle()
        await env.until(lambda: env.q("SELECT id FROM audit_event WHERE action = 'lead handoff failed'")
                        and not env.mgr.switching)
        seen["before"] = before
        seen["agent"] = env.agent("A-01")
        seen["live"] = env.mgr.lead_runs("demo")
        seen["switching"] = dict(env.mgr.switching)
        seen["wanted"], seen["note"] = lv.handoff_wanted, lv.note_path
        seen["errors"] = env.q("SELECT run_id, payload FROM run_event"
                               " WHERE project_id = 'demo' AND kind = 'error' ORDER BY seq")
        seen["audits"] = env.q("SELECT object_id, detail FROM audit_event WHERE action = 'lead handoff failed'")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["agent"] == seen["before"]  # the row is as before the switch: nothing stuck mid-way
    assert seen["live"] == [("demo", "A-01.1")] and seen["switching"] == {}
    assert seen["wanted"] is False and seen["note"] is None
    assert len(seen["audits"]) == 1 and seen["audits"][0]["object_id"] == "A-01.1"
    assert len(seen["errors"]) == 1  # one error event for the failed switch, not one per run
    (err,) = seen["errors"]
    assert err["run_id"] == "A-01.1"  # on the old lead that keeps running
    message = json.loads(err["payload"])["message"]
    assert "connect failed" in message  # the real reason is not swallowed
    assert home not in message and "<path>" in message  # a start failure is scrubbed once: every path is `<path>`
    assert len(message) <= 300  # a short reason


# failure injection: a switch that fails at any step leaves the agent row as it was, with one error row ------

def failed_switch(env, monkeypatch, inject):
    """Make one lead switch (3 merges) and let it fail where `inject(env, monkeypatch)` says. Returns what the
    agent row, the live runs, the error events and the audit rows looked like before and after."""
    crew = Crew(env)
    seen: dict = {"raised": None}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        lv = env.mgr.live[("demo", "A-01.1")]
        await env.until(lambda: not lv.turn_active)
        seen["before"] = env.agent("A-01")
        inject(env, monkeypatch)
        env.now += 1000
        try:
            await merged(lead, 3)
        except Exception as ex:  # the caller of the switch sees the original error
            seen["raised"] = ex
        await env.settle()
        await env.until(lambda: env.q("SELECT id FROM audit_event WHERE action = 'lead handoff failed'")
                        and not env.mgr.switching)
        seen["agent"] = env.agent("A-01")
        seen["live"] = env.mgr.lead_runs("demo")
        seen["switching"] = dict(env.mgr.switching)
        seen["start_error"], seen["queue"] = dict(env.mgr._start_error), list(env.mgr.queue)
        seen["wanted"], seen["note"] = lv.handoff_wanted, lv.note_path
        seen["errors"] = env.q("SELECT run_id, payload FROM run_event WHERE project_id = 'demo' AND kind = 'error'")
        seen["audits"] = env.q("SELECT object_id, detail FROM audit_event WHERE action = 'lead handoff failed'")
        await env.mgr.stop_all()

    asyncio.run(go())
    return seen


def same_row(a, b):
    """The agent rows are equal, but for the time of the last activity (a reset writes the row)."""
    return {k: v for k, v in a.items() if k != "last_event_at"} == {k: v for k, v in b.items() if k != "last_event_at"}


def assert_state_unchanged(seen):
    assert same_row(seen["agent"], seen["before"])  # the row is as before the switch: nothing stuck mid-way
    assert seen["live"] == [("demo", "A-01.1")] and seen["switching"] == {}
    assert seen["wanted"] is False and seen["note"] is None


def inject_build(env, monkeypatch):  # the note cannot be built: before any model or seat change
    from moshpit import handoff

    def broken(*a, **kw):
        raise RuntimeError("no note")

    monkeypatch.setattr(handoff, "build_handoff", broken)


def inject_before(env, monkeypatch):  # the adapter raises before the seat is taken
    async def broken(e):
        raise RuntimeError("no seat")

    monkeypatch.setattr(env.mgr, "_launch", broken)


def inject_during(env, monkeypatch):  # the adapter raises while it connects
    break_second_start(monkeypatch, env)


def inject_after(env, monkeypatch):
    """The adapter connects and the fresh run goes live (it takes the agent row), then its first prompt fails and it
    is gone before the switch looks."""
    from tests.fakes import FakeClient
    real = FakeClient.query
    handoff_run = env.mgr._handoff_run

    async def slow(live, overlap=False):
        new_id = await handoff_run(live, overlap)
        await env.until(lambda: ("demo", new_id) not in env.mgr.live)
        return new_id

    monkeypatch.setattr(env.mgr, "_handoff_run", slow)

    async def query(self, text):
        if len(env.sdk.clients) >= 2 and self is env.sdk.clients[-1]:
            raise RuntimeError("prompt failed")
        await real(self, text)

    monkeypatch.setattr(FakeClient, "query", query)


@pytest.mark.parametrize("inject, reason", [(inject_build, "no note"), (inject_before, "no seat"),
                                            (inject_during, "connect failed"), (inject_after, "prompt failed")])
def test_a_switch_that_fails_in_the_adapter_resets_the_agent_and_writes_one_error(env, monkeypatch, inject, reason):
    seen = failed_switch(env, monkeypatch, inject)
    assert_state_unchanged(seen)
    assert len(seen["audits"]) == 1 and reason in seen["audits"][0]["detail"]
    assert len(seen["errors"]) == 1  # one error event for the failed switch, not one per run
    run = "A-01.2" if inject is inject_after else "A-01.1"  # a fresh run that died holds the one error itself
    assert seen["errors"][0]["run_id"] == run and reason in json.loads(seen["errors"][0]["payload"])["message"]
    assert env.agent("A-01")["model"] is None  # the model that build() wrote is back to what it was


ANTHROPIC_FAKE = "sk-ant-FAKEabcdefghijklmnopqrstu"
GH_FAKE = "ghp_FAKEabcdefghijklmnopqrstuvwx"
LEAKY = f"cannot open /tmp/x/y with {ANTHROPIC_FAKE} and {GH_FAKE}"
# The note's path and the starts of the two fake tokens: a random temp path cannot hold these either, and a clipped
# or half-redacted token is caught.
LEAKED = ("/tmp/x", "sk-ant-FAKE", "ghp_FAKE")


def assert_no_raw_text(name, text):
    assert "ConnectionError" in text, (name, text)
    for secret in LEAKED:
        assert secret not in text, (name, secret, text)


def test_a_switch_whose_launch_raises_leaks_no_path_or_token_anywhere(env, monkeypatch):
    """The launch itself raises in the lead switch: the handoff event, the audit row (what on_switch hears) and the
    agent row carry the type and a scrubbed reason, never the path or a token."""
    def inject(env, monkeypatch):
        async def broken(e):
            raise ConnectionError(LEAKY)

        monkeypatch.setattr(env.mgr, "_launch", broken)

    seen = failed_switch(env, monkeypatch, inject)
    assert_state_unchanged(seen)
    assert len(seen["errors"]) == 1 and len(seen["audits"]) == 1
    assert_no_raw_text("event", seen["errors"][0]["payload"])
    assert_no_raw_text("audit", seen["audits"][0]["detail"])
    for k, v in seen["agent"].items():
        for secret in LEAKED:
            assert secret not in str(v), ("agent", k, secret)


def test_a_failed_switch_that_ended_the_old_lead_writes_the_agent_row_without_raw_text(env, monkeypatch):
    """The old run is over when the switch fails: the agent row says `failed` with the reason. It is scrubbed."""
    def inject(env, monkeypatch):
        async def broken(e):
            lv = env.mgr.live.get(("demo", "A-01.1"))
            if lv:
                lv.exit_reason = "crashed"
            raise ConnectionError(LEAKY)

        monkeypatch.setattr(env.mgr, "_launch", broken)

    seen = failed_switch(env, monkeypatch, inject)
    for k, v in seen["agent"].items():
        for secret in LEAKED:
            assert secret not in str(v), ("agent", k, secret)
    assert_no_raw_text("audit", seen["audits"][0]["detail"])


def test_a_context_handoff_whose_launch_raises_leaks_nothing_and_records_the_failure(env, monkeypatch):
    """The `_finish` route (a task run's own handoff, no overlap): the launch raises. The failure is recorded once
    as a handoff error event with the type and a scrubbed reason, not left to propagate as raw text."""
    from tests.test_runs import handoff_behavior
    env.sdk.behavior = handoff_behavior()
    env.sdk.contexts[:] = [{"totalTokens": 800, "maxTokens": 1000, "percentage": 80.0},
                           {"totalTokens": 820, "maxTokens": 1000, "percentage": 82.0}]
    tid = env.task()
    real = env.mgr._launch
    calls = []

    async def broken(e):
        calls.append(e.run_id)
        if len(calls) == 2:
            raise ConnectionError(LEAKY)
        await real(e)

    monkeypatch.setattr(env.mgr, "_launch", broken)

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["status"] != "running")
        await env.settle()
        await env.until(lambda: any(e["kind"] == "handoff" for e in env.events("A-05.1", "error")))

    asyncio.run(go())
    errs = [e for e in env.events("A-05.1", "error") if e.get("kind") == "handoff"]
    assert len(errs) == 1, env.events("A-05.1", "error")
    assert_no_raw_text("event", errs[0]["message"])
    everything = json.dumps([dict(r) for r in env.q("SELECT payload FROM run_event")]) + \
        json.dumps([dict(r) for r in env.q("SELECT detail FROM audit_event")]) + json.dumps(env.agent("A-05"), default=str)
    for secret in LEAKED:
        assert secret not in everything, secret


def test_a_switch_whose_note_cannot_be_read_writes_one_error_and_does_not_stick_the_agent(env, monkeypatch):
    from moshpit.runs import manager
    from moshpit.safe_read import ReadError
    real = manager.read_text_safe

    def inject(env, monkeypatch):
        def read(path, *a, **kw):
            if str(path).endswith(".handoff.md"):
                raise ReadError("note cannot be read: damaged")
            return real(path, *a, **kw)

        monkeypatch.setattr(manager, "read_text_safe", read)

    seen = failed_switch(env, monkeypatch, inject)
    assert_state_unchanged(seen)
    assert len(seen["errors"]) == 1 and "damaged" in json.loads(seen["errors"][0]["payload"])["message"]
    assert len(seen["audits"]) == 1


def test_a_db_error_on_the_error_write_still_resets_the_model_and_is_not_swallowed(env, monkeypatch):
    import sqlite3
    real = env.mgr._event

    def inject(env, monkeypatch):
        inject_during(env, monkeypatch)

        def event(live_or_pid, run_id, kind, payload=None):
            if kind == "error":
                raise sqlite3.OperationalError("database is locked")
            return real(live_or_pid, run_id, kind, payload)

        monkeypatch.setattr(env.mgr, "_event", event)

    seen = failed_switch(env, monkeypatch, inject)
    assert isinstance(seen["raised"], sqlite3.OperationalError)  # the original error reaches the caller
    assert same_row(seen["agent"], seen["before"]) and env.agent("A-01")["model"] is None
    assert seen["switching"] == {} and seen["wanted"] is False
    assert seen["errors"] == [] and len(seen["audits"]) == 1  # the one error row is the audit row


def test_a_concurrent_model_change_survives_a_failed_switch(env, monkeypatch):
    def inject(env, monkeypatch):
        break_second_start(monkeypatch, env, before=lambda: set_model(env, "opus"))

    seen = failed_switch(env, monkeypatch, inject)
    assert seen["live"] == [("demo", "A-01.1")] and seen["switching"] == {}
    assert seen["agent"]["status"] == seen["before"]["status"] and seen["agent"]["step"] == seen["before"]["step"]
    assert seen["agent"]["model"] == "opus"  # the other writer's value is kept, not rolled back
    assert len(seen["errors"]) == 1 and len(seen["audits"]) == 1


def test_a_start_that_cannot_queue_leaves_the_agent_row_and_the_messages_alone(env, monkeypatch):
    crew = Crew(env)
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        tid = env.task("Work")
        await env.mgr.start_run("demo", "A-05", tid)  # lead and worker are live
        env.conn.execute("UPDATE project SET max_parallel_agents = 1")  # the cap is full, also with the overlap
        env.conn.commit()
        await queue_texts(env, "A-01.1", ["first message", "second message"])
        env.now += 1000
        await merged(lead, 3)
        await env.settle()
        seen["agent"] = env.agent("A-01")
        seen["queued"] = [m["text"] for m in env.mgr.outbox("demo", "A-01.1")]
        seen["sent"] = "\n".join(env.sdk.clients[0].prompts[1:])
        seen["queue"] = list(env.mgr.queue)
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["agent"]["status"] != "starting" and seen["agent"]["step"] != "queued"
    assert seen["queued"] == []  # the old lead got them, once
    assert seen["sent"].count("first message") == 1
    assert seen["sent"].index("first message") < seen["sent"].index("second message")  # in order
    assert seen["queue"] == []
    assert len(env.q("SELECT id FROM audit_event WHERE action = 'lead handoff failed'")) == 1
    assert env.q("SELECT id FROM audit_event WHERE action = 'restarted lead'") == []


def test_messages_stay_on_the_old_lead_when_the_new_one_does_not_start(env, monkeypatch):
    crew = Crew(env)
    break_second_start(monkeypatch, env)
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await queue_texts(env, "A-01.1", ["approve AP-7", "watch T-1"])
        env.now += 1000
        await merged(lead, 3)
        await env.settle()
        await env.until(lambda: "approve AP-7" in " ".join(env.sdk.clients[0].prompts)
                        and "watch T-1" in " ".join(env.sdk.clients[0].prompts)
                        and not env.mgr.outbox("demo", "A-01.1"))
        seen["queued"] = [m["text"] for m in env.mgr.outbox("demo", "A-01.1")]
        seen["sent"] = "\n".join(env.sdk.clients[0].prompts[1:])
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["queued"] == []  # sent to the old lead, once
    assert seen["sent"].count("approve AP-7") == 1
    assert seen["sent"].index("approve AP-7") < seen["sent"].index("watch T-1")
    assert not [e for e in env.events("A-01.1", "system") if e.get("event") == "message_carried"]


def test_messages_move_to_the_new_lead_in_order_when_it_is_live(env):
    crew = Crew(env)
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await queue_texts(env, "A-01.1", ["approve AP-7", "watch T-1"])
        env.now += 1000
        await merged(lead, 3)
        await env.until(lambda: len(crew.lead_prompts) == 2)
        await env.settle()
        seen["prompt"] = crew.lead_prompts[1]
        await env.mgr.stop_all()

    asyncio.run(go())
    p = seen["prompt"]
    assert p.index("approve AP-7") < p.index("watch T-1")
    carried = [e for e in env.events("A-01.1", "system") if e.get("event") == "message_carried"]
    assert len(carried) == 1 and carried[0]["ids"] == ["m1", "m2"]
    assert not [e for e in env.events("A-01.1", "system") if e.get("event") == "messages_undelivered"]


def test_a_full_project_cap_does_not_stop_the_handoff(env):
    crew = Crew(env)
    env.conn.execute("UPDATE project SET max_parallel_agents = 1")  # the lead alone fills it
    env.conn.commit()
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        env.now += 1000
        await merged(lead, 3)
        await env.until(lambda: len(crew.lead_prompts) == 2)
        await env.settle()
        seen["live"] = env.mgr.lead_runs("demo")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["live"] == [("demo", "A-01.2")]
    assert env.run("A-01.1")["exit_reason"] == "handoff"
    assert env.q("SELECT id FROM audit_event WHERE action = 'lead handoff failed'") == []


def test_a_full_global_cap_does_not_stop_the_handoff(env):
    crew = Crew(env)
    env.mgr.global_cap = 1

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
    assert env.run("A-01.2")["handoff_from"] == "A-01.1"


def test_the_model_restore_does_not_overwrite_a_change_made_in_between(env, monkeypatch):
    crew = Crew(env)
    break_second_start(monkeypatch, env, before=lambda: set_model_sync(env, "opus"))

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        env.now += 1000
        await merged(lead, 3)
        await env.until(lambda: env.q("SELECT id FROM audit_event WHERE action = 'lead handoff failed'"))
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert env.agent("A-01")["model"] == "opus"  # set by a person during the launch: kept


def set_model_sync(env, model):
    c = db.connect(env.db_path)
    c.execute("UPDATE agent SET model = ? WHERE project_id = 'demo' AND id = 'A-01'", (model,))
    c.commit()
    c.close()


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
        for _ in range(6):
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


# the overlap window: the fresh run is connecting while the old lead is still live ----------------

def gate_second_connect(monkeypatch, env):
    """The second SDK client waits in connect() until the gate is set: the overlap stays open for the test."""
    from tests.fakes import FakeClient
    real = FakeClient.connect
    gate = asyncio.Event()

    async def connect(self):
        if len(env.sdk.clients) >= 2 and self is env.sdk.clients[1]:
            await gate.wait()
        await real(self)

    monkeypatch.setattr(FakeClient, "connect", connect)
    return gate


async def open_overlap(env, crew):
    """A lead that is idle, with a handoff that waits for the second connect. Returns (lead agent, handoff task)."""
    lead = la(env, clock=lead_clock(env))
    await lead.ensure("demo")
    await env.until(lambda: crew.lead_prompts)
    await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
    env.now += 1000
    task = asyncio.create_task(merged(lead, 3))
    await env.until(lambda: len(env.sdk.clients) == 2)
    return lead, task


def new_lead_prompts(env):
    return [p for c in env.sdk.clients[1:2] for p in c.prompts]


def test_a_message_during_the_overlap_does_not_start_a_second_switch(env, monkeypatch):
    crew = Crew(env)
    gate = gate_second_connect(monkeypatch, env)
    seen = {}

    async def go():
        _, task = await open_overlap(env, crew)
        await env.mgr.send_message("demo", "A-01.1", "x")
        await env.settle()
        gate.set()
        await task
        await env.settle()
        await env.until(lambda: env.mgr.lead_runs("demo") == [("demo", "A-01.2")]
                        and env.run("A-01.1")["status"] != "running")
        await env.settle()  # a second switch would have started its client by now
        seen["live"] = env.mgr.lead_runs("demo")
        seen["clients"] = len(env.sdk.clients)
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["live"] == [("demo", "A-01.2")]
    assert seen["clients"] == 2


def test_messages_sent_in_the_overlap_reach_the_new_lead_in_order(env, monkeypatch):
    crew = Crew(env)
    gate = gate_second_connect(monkeypatch, env)
    seen = {}

    async def go():
        lead, task = await open_overlap(env, crew)
        await env.mgr.send_message("demo", "A-01.1", "PO says: approve X")  # while the new run connects
        await env.mgr.send_message("demo", "A-01.1", "PO says: then Y")
        gate.set()
        await task
        await env.until(lambda: "then Y" in " ".join(new_lead_prompts(env)))
        seen["prompts"] = new_lead_prompts(env)
        await env.mgr.stop_all()

    asyncio.run(go())
    text = "\n".join(seen["prompts"])
    assert text.index("approve X") < text.index("then Y")


def test_a_message_of_the_overlap_keeps_its_ref(env, monkeypatch):
    """The sender of a message with a ref waits to hear that a lead answered it, whichever lead that is."""
    crew = Crew(env)
    gate = gate_second_connect(monkeypatch, env)
    seen = {}

    def delivered():
        return [e["chat"] for e in env.events("A-01.2", "system") if e.get("event") == "chat_delivered"]

    async def go():
        _, task = await open_overlap(env, crew)
        seen["takes"] = env.mgr.takes_now("demo", "A-01.1")  # no turn runs, but the switch is on its way
        await env.mgr.send_message("demo", "A-01.1", "x", "chat-1")
        gate.set()
        await task
        await env.until(delivered)
        seen["delivered"] = delivered()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen == {"takes": False, "delivered": [["chat-1"]]}


def test_a_message_that_arrives_right_before_the_old_run_stops_is_not_lost(env, monkeypatch):
    crew = Crew(env)
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)

        async def on_switch(new_id, error):  # the last step before the old run is stopped
            await env.mgr.send_message("demo", "A-01.1", "last words")

        await env.mgr.handoff_now("demo", "A-01.1", lambda: "note", on_switch)
        await env.until(lambda: "last words" in " ".join(new_lead_prompts(env)))
        seen["live"] = env.mgr.lead_runs("demo")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["live"] == [("demo", "A-01.2")]


def test_a_switch_does_not_write_its_note_through_a_linked_folder(env, tmp_path):
    crew = Crew(env)
    outside, seen = tmp_path / "outside", {}
    outside.mkdir()

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        folder = env.mgr.data_dir / "handoff"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "lead-demo").symlink_to(outside)

        async def on_switch(new_id, error):
            seen["switch"] = (new_id, error)

        await env.mgr.handoff_now("demo", "A-01.1", lambda: "note", on_switch)
        await env.until(lambda: "switch" in seen)
        seen["live"] = env.mgr.lead_runs("demo")
        await env.mgr.stop_all()

    asyncio.run(go())
    new_id, error = seen["switch"]
    assert new_id is None and error and str(tmp_path) not in error
    assert seen["live"] == [("demo", "A-01.1")]  # the old lead goes on
    assert list(outside.iterdir()) == []


def test_a_stop_during_the_overlap_stops_the_new_lead_too(env, monkeypatch):
    crew = Crew(env)
    gate = gate_second_connect(monkeypatch, env)
    seen = {}

    async def go():
        _, task = await open_overlap(env, crew)
        await env.mgr.stop("demo", "A-01.1")
        gate.set()
        await task
        await env.settle()
        await env.until(lambda: env.run("A-01.1")["status"] != "running"
                        and env.run("A-01.2")["status"] != "running" and env.mgr.lead_runs("demo") == [])
        await env.settle()
        seen["live"] = env.mgr.lead_runs("demo")
        seen["clients"] = len(env.sdk.clients)

    asyncio.run(go())
    assert seen["live"] == []
    assert seen["clients"] == 2  # no replacement was started


def test_a_kill_all_during_the_overlap_stops_the_new_lead_too(env, monkeypatch):
    crew = Crew(env)
    gate = gate_second_connect(monkeypatch, env)
    seen = {}

    async def go():
        _, task = await open_overlap(env, crew)
        await env.mgr.kill_all()
        gate.set()
        await task
        await env.settle()
        await env.until(lambda: env.run("A-01.1")["status"] != "running"
                        and env.run("A-01.2")["status"] != "running" and env.mgr.lead_runs("demo") == [])
        await env.settle()
        seen["live"] = env.mgr.lead_runs("demo")

    asyncio.run(go())
    assert seen["live"] == []


def test_kept_messages_go_to_the_old_lead_in_order_after_a_failed_switch(env, monkeypatch):
    crew = Crew(env)
    from tests.fakes import FakeClient
    real = FakeClient.connect
    gate = asyncio.Event()

    async def connect(self):
        if len(env.sdk.clients) >= 2 and self is env.sdk.clients[1]:
            await gate.wait()
            raise RuntimeError("connect failed")
        await real(self)

    monkeypatch.setattr(FakeClient, "connect", connect)
    seen = {}

    async def go():
        _, task = await open_overlap(env, crew)
        await env.mgr.send_message("demo", "A-01.1", "kept-one")
        await env.mgr.send_message("demo", "A-01.1", "kept-two")
        gate.set()
        await task
        await env.settle()
        await env.mgr.send_message("demo", "A-01.1", "kept-three")
        await env.settle()
        seen["prompts"] = list(env.sdk.clients[0].prompts)
        seen["outbox"] = env.mgr.outbox("demo", "A-01.1")
        await env.mgr.stop_all()

    asyncio.run(go())
    sent = "\n".join(seen["prompts"][1:])
    assert sent.index("kept-one") < sent.index("kept-two") < sent.index("kept-three")
    assert sum(p.count("kept-one") for p in seen["prompts"]) == 1
    assert seen["outbox"] == []


def crash_run(env, run_id):
    async def crash():
        lv = env.mgr.live[("demo", run_id)]
        lv.exit_reason = "crashed"
        await env.mgr.adapter.stop(lv.run_handle, "crashed")
    return crash()


def test_a_new_lead_that_crashes_while_the_old_one_is_live_keeps_the_old_lead(env):
    crew = Crew(env)
    seen = {}

    async def go():
        lead = la(env, auto_start=True)
        lead.restart_base_s = 0.0
        env.mgr.lead_exit_hook = lead.on_lead_exit
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)

        async def on_switch(new_id, error):
            await crash_run(env, new_id)
            await env.until(lambda: ("demo", new_id) not in env.mgr.live)
            await env.until(lambda: env.run(new_id)["status"] != "running")

        await env.mgr.handoff_now("demo", "A-01.1", lambda: "note", on_switch)
        await env.settle()
        await env.until(lambda: env.mgr.lead_runs("demo") == [("demo", "A-01.1")]
                        and env.run("A-01.2")["status"] != "running")
        await env.settle()  # a wrong replacement would have started by now
        seen["live"] = env.mgr.lead_runs("demo")
        seen["clients"] = len(env.sdk.clients)
        seen["agent"] = env.q("SELECT status FROM agent WHERE project_id = 'demo' AND id = 'A-01'")[0]["status"]
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["live"] == [("demo", "A-01.1")]
    assert seen["clients"] == 2
    assert seen["agent"] != "failed"


def test_a_new_lead_that_crashes_while_the_old_one_stops_gets_a_replacement(env, monkeypatch):
    crew = Crew(env)
    seen = {}
    release = asyncio.Event()
    real_stop = env.mgr.adapter.stop

    async def stop(handle, reason):
        if reason == "handoff":
            await release.wait()
        await real_stop(handle, reason)

    async def go():
        lead = la(env, auto_start=True)
        lead.restart_base_s = 0.0
        env.mgr.lead_exit_hook = lead.on_lead_exit
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        monkeypatch.setattr(env.mgr.adapter, "stop", stop)
        t = asyncio.create_task(env.mgr.handoff_now("demo", "A-01.1", lambda: "note"))
        await env.until(lambda: ("demo", "A-01.2") in env.mgr.live and env.mgr.live[("demo", "A-01.1")].successor)
        lv = env.mgr.live[("demo", "A-01.2")]
        lv.exit_reason = "crashed"
        await real_stop(lv.run_handle, "crashed")
        await env.until(lambda: ("demo", "A-01.2") not in env.mgr.live)
        release.set()
        await t
        await env.until(lambda: env.mgr.lead_runs("demo") not in ([], [("demo", "A-01.1")]))
        await env.settle()
        seen["live"] = env.mgr.lead_runs("demo")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert len(seen["live"]) == 1 and seen["live"][0][1] not in ("A-01.1", "A-01.2")


# messages are never lost when the old run ends or the new one dies --------------------------------

def hold_handoff_stop(monkeypatch, env):
    """adapter.stop(old, "handoff") waits until the returned event is set: the old run is 'being stopped'."""
    release = asyncio.Event()
    real_stop = env.mgr.adapter.stop

    async def stop(handle, reason):
        if reason == "handoff":
            await release.wait()
        await real_stop(handle, reason)

    monkeypatch.setattr(env.mgr.adapter, "stop", stop)
    return release


def undelivered(env):
    return env.q("SELECT run_id FROM run_event WHERE kind = 'system' AND payload LIKE '%messages_undelivered%'")


def test_messages_sent_while_the_old_run_is_being_stopped_reach_the_new_lead_in_order(env, monkeypatch):
    crew = Crew(env)
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        release = hold_handoff_stop(monkeypatch, env)
        t = asyncio.create_task(env.mgr.handoff_now("demo", "A-01.1", lambda: "note"))
        await env.until(lambda: env.mgr.live[("demo", "A-01.1")].stopping)
        await env.mgr.send_message("demo", "A-01.1", "LATE-MSG-1")
        await env.mgr.send_message("demo", "A-01.1", "LATE-MSG-2")
        release.set()
        await t
        await env.until(lambda: "LATE-MSG-2" in " ".join(new_lead_prompts(env)))
        seen["text"] = "\n".join(new_lead_prompts(env))
        seen["live"] = env.mgr.lead_runs("demo")
        seen["undelivered"] = undelivered(env)
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["text"].index("LATE-MSG-1") < seen["text"].index("LATE-MSG-2")
    assert seen["text"].count("LATE-MSG-1") == 1
    assert seen["live"] == [("demo", "A-01.2")]
    assert seen["undelivered"] == []


def test_messages_queued_for_a_paused_seat_stay_queued_for_the_new_lead_and_go_out_when_it_is_free(env, monkeypatch):
    crew = Crew(env)
    seen = {}
    paused = {"on": False}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)

        async def on_switch(new_id, error):
            await env.mgr.send_message("demo", "A-01.1", "PAUSED-MSG-1")
            await env.mgr.send_message("demo", "A-01.1", "PAUSED-MSG-2")
            paused["on"] = True

        monkeypatch.setattr(env.mgr, "seat_paused", lambda k: paused["on"])
        await env.mgr.handoff_now("demo", "A-01.1", lambda: "note", on_switch)
        await env.until(lambda: ("demo", "A-01.1") not in env.mgr.live)
        await env.settle()
        seen["while_paused"] = " ".join(new_lead_prompts(env))
        seen["queued"] = [m["text"] for m in env.mgr.outbox("demo", "A-01.2")]
        seen["undelivered"] = undelivered(env)
        env.mgr.live[("demo", "A-01.2")].paused = True
        paused["on"] = False
        env.mgr.seats["default"] = {"windows": {}, "fails": 1, "paused_until": env.now}
        await env.mgr._resume_seat("default")
        await env.until(lambda: "PAUSED-MSG-2" in " ".join(new_lead_prompts(env)))
        seen["text"] = "\n".join(new_lead_prompts(env))
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["queued"] == ["PAUSED-MSG-1", "PAUSED-MSG-2"]
    assert "PAUSED-MSG" not in seen["while_paused"]
    assert seen["undelivered"] == []
    assert seen["text"].index("PAUSED-MSG-1") < seen["text"].index("PAUSED-MSG-2")


def die_after_live(env, carried_and_overlap=True):
    """A handoff whose new lead crashes in on_switch, after it went live. One message is carried, one sent in on_switch."""
    async def on_switch(new_id, error):
        if new_id:
            await env.mgr.send_message("demo", "A-01.1", "DURING-ONSWITCH")
            await crash_run(env, new_id)
            await env.until(lambda: ("demo", new_id) not in env.mgr.live)
            await env.until(lambda: env.run(new_id)["status"] != "running")
    return on_switch


def test_when_the_new_lead_dies_after_it_is_live_the_old_lead_gets_all_its_messages_in_order(env):
    crew = Crew(env)
    seen = {}

    async def go():
        lead = la(env, auto_start=True)
        lead.restart_base_s = 0.0
        env.mgr.lead_exit_hook = lead.on_lead_exit
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        env.mgr.live[("demo", "A-01.1")].turn_active = True  # a turn is running: the next message is queued
        await env.mgr.send_message("demo", "A-01.1", "CARRIED-MSG")
        env.mgr.live[("demo", "A-01.1")].turn_active = False
        await env.mgr.handoff_now("demo", "A-01.1", lambda: "note", die_after_live(env))
        await env.settle()
        await env.until(lambda: "CARRIED-MSG" in " ".join(env.sdk.clients[0].prompts)
                        and "DURING-ONSWITCH" in " ".join(env.sdk.clients[0].prompts)
                        and not env.mgr.outbox("demo", "A-01.1"))
        seen["old_prompts"] = list(env.sdk.clients[0].prompts)
        seen["outbox"] = env.mgr.outbox("demo", "A-01.1")
        seen["live"] = env.mgr.lead_runs("demo")
        await env.mgr.stop_all()

    asyncio.run(go())
    sent = "\n".join(seen["old_prompts"][1:])
    assert sent.index("CARRIED-MSG") < sent.index("DURING-ONSWITCH")
    assert sum(p.count("CARRIED-MSG") for p in seen["old_prompts"]) == 1
    assert sum(p.count("DURING-ONSWITCH") for p in seen["old_prompts"]) == 1
    assert seen["outbox"] == []
    assert seen["live"] == [("demo", "A-01.1")]


def test_a_new_lead_that_dies_after_it_is_live_starts_the_back_off_and_is_audited(env):
    crew = Crew(env)
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        env.now += 1000
        orig = lead.get_mgr().handoff_now

        async def spy(pid, rid, build, on_switch=None, *a, **kw):
            return await orig(pid, rid, build, _chain(on_switch), *a, **kw)

        def _chain(real):
            async def both(new_id, error):
                await real(new_id, error)
                if new_id:
                    await crash_run(env, new_id)
                    await env.until(lambda: ("demo", new_id) not in env.mgr.live)
                    await env.until(lambda: env.run(new_id)["status"] != "running")
            return both

        env.mgr.handoff_now = spy
        seen["first"] = await lead.handoff("demo", "requested", force=True)
        await env.settle()
        await env.until(lambda: env.q("SELECT id FROM audit_event WHERE action = 'lead handoff failed'"))
        n = len(env.sdk.clients)
        seen["second"] = await lead.handoff("demo", "requested", force=True)
        await env.settle()
        seen["no_new_client"] = len(env.sdk.clients) == n
        seen["live"] = env.mgr.lead_runs("demo")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["first"] is True
    assert seen["second"] is False and seen["no_new_client"]
    assert seen["live"] == [("demo", "A-01.1")]
    rows = env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff failed'")
    assert len(rows) == 1 and "died" in json.loads(rows[0]["detail"])["error"]


def test_a_new_lead_that_crashes_while_the_old_one_stops_calls_the_exit_hook_once(env, monkeypatch):
    crew = Crew(env)
    seen = {}

    async def go():
        lead = la(env, auto_start=True)
        lead.restart_base_s = 0.0
        calls = []
        real_hook = lead.on_lead_exit

        async def hook(pid, rid, reason):
            calls.append(rid)
            return await real_hook(pid, rid, reason)

        env.mgr.lead_exit_hook = hook
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        release = hold_handoff_stop(monkeypatch, env)
        t = asyncio.create_task(env.mgr.handoff_now("demo", "A-01.1", lambda: "note"))
        await env.until(lambda: ("demo", "A-01.2") in env.mgr.live and env.mgr.live[("demo", "A-01.1")].stopping)
        lv = env.mgr.live[("demo", "A-01.2")]
        lv.exit_reason = "crashed"
        await env.mgr.adapter.stop(lv.run_handle, "crashed")
        await env.until(lambda: ("demo", "A-01.2") not in env.mgr.live)
        release.set()
        await t
        await env.until(lambda: env.mgr.lead_runs("demo") not in ([], [("demo", "A-01.1")]))
        await env.settle()
        await env.until(lambda: env.q("SELECT 1 FROM audit_event WHERE action = 'restarted lead'")
                        and env.run("A-01.1")["status"] != "running")
        await env.settle()  # the old run's end has had its chance to call the hook again
        seen["calls"] = calls
        seen["restarts"] = len(lead._restarts["demo"])
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["calls"] == ["A-01.2"]
    assert seen["restarts"] == 1
    assert len(env.q("SELECT 1 FROM audit_event WHERE action = 'restarted lead'")) == 1


# queued messages never depend on a timer ----------------------------------------------------------

async def paused_handoff(env, crew, monkeypatch):
    """The handoff ends with two messages queued for the new lead while its seat is paused. Returns (flag, new lead)."""
    flag = {"on": False}
    await env.until(lambda: crew.lead_prompts)
    await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)

    async def on_switch(new_id, error):
        await env.mgr.send_message("demo", "A-01.1", "PAUSED-MSG-1")
        await env.mgr.send_message("demo", "A-01.1", "PAUSED-MSG-2")
        flag["on"] = True
        env.mgr.live[("demo", new_id)].paused = True

    monkeypatch.setattr(env.mgr, "seat_paused", lambda k: flag["on"])
    await env.mgr.handoff_now("demo", "A-01.1", lambda: "note", on_switch)
    await env.until(lambda: ("demo", "A-01.1") not in env.mgr.live)
    await env.settle()
    return flag, env.mgr.live[("demo", "A-01.2")]


async def resume(env, flag, nl):
    flag["on"] = False
    env.mgr.seats[nl.seat_key] = {"windows": {}, "fails": 1, "paused_until": env.now}
    await env.mgr._resume_seat(nl.seat_key)
    await env.settle()


def test_messages_for_a_paused_seat_go_out_on_resume_however_long_it_lasts(env, monkeypatch):
    crew = Crew(env)
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        flag, nl = await paused_handoff(env, crew, monkeypatch)
        for _ in range(5):  # far past the old 10 minute give-up
            await asyncio.sleep(0.05)
        env.sleeps.clear()
        await resume(env, flag, nl)
        seen["text"] = "\n".join(new_lead_prompts(env))
        seen["queued"] = env.mgr.outbox("demo", "A-01.2")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["text"].index("PAUSED-MSG-1") < seen["text"].index("PAUSED-MSG-2")
    assert seen["queued"] == []


def test_a_message_sent_after_a_queue_goes_behind_it(env, monkeypatch):
    crew = Crew(env)
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        flag, nl = await paused_handoff(env, crew, monkeypatch)
        flag["on"], nl.paused = False, False  # free again, but nothing flushed the queue yet
        await env.mgr.send_message("demo", "A-01.2", "LATER-MSG")
        await env.settle()
        seen["text"] = "\n".join(new_lead_prompts(env))
        await env.mgr.stop_all()

    asyncio.run(go())
    t = seen["text"]
    assert t.index("PAUSED-MSG-1") < t.index("PAUSED-MSG-2") < t.index("LATER-MSG")


def test_a_take_back_with_a_paused_seat_ends_the_dead_run_and_frees_its_slot_at_once(env, monkeypatch):
    crew = Crew(env)
    seen = {}
    real_sleep = env.mgr._sleep

    async def slow_sleep(s):  # a poll of the paused seat would wait here
        if s == 5.0:
            await asyncio.Event().wait()
        await real_sleep(s)

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        monkeypatch.setattr(env.mgr, "_sleep", slow_sleep)
        flag = {"on": False}
        monkeypatch.setattr(env.mgr, "seat_paused", lambda k: flag["on"])

        async def on_switch(new_id, error):
            if new_id:
                await env.mgr.send_message("demo", "A-01.1", "DURING-ONSWITCH")
                flag["on"] = True
                await crash_run(env, new_id)
                await env.until(lambda: ("demo", new_id) not in env.mgr.live)
                await env.until(lambda: env.run(new_id)["status"] != "running")

        # the usual wait (tests/waiting.py)
        await asyncio.wait_for(env.mgr.handoff_now("demo", "A-01.1", lambda: "note", on_switch), WAIT_S)
        seen["status"] = env.q("SELECT status FROM run WHERE id = 'A-01.2'")[0]["status"]
        seen["live"] = env.mgr.lead_runs("demo")
        flag["on"] = False
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["status"] != "running"
    assert seen["live"] == [("demo", "A-01.1")]


def test_a_new_lead_that_dies_after_the_old_one_ended_hands_its_queue_to_the_replacement(env, monkeypatch):
    crew = Crew(env)
    seen = {}

    async def go():
        lead = la(env, auto_start=True)
        lead.restart_base_s = 0.0
        env.mgr.lead_exit_hook = lead.on_lead_exit
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        release = hold_handoff_stop(monkeypatch, env)
        t = asyncio.create_task(env.mgr.handoff_now("demo", "A-01.1", lambda: "note"))
        await env.until(lambda: ("demo", "A-01.2") in env.mgr.live and env.mgr.live[("demo", "A-01.1")].stopping)
        await env.mgr.send_message("demo", "A-01.1", "ORPHAN-MSG-1")
        await env.mgr.send_message("demo", "A-01.1", "ORPHAN-MSG-2")
        await crash_run(env, "A-01.2")
        await env.until(lambda: ("demo", "A-01.2") not in env.mgr.live)
        release.set()
        await t
        await env.until(lambda: env.mgr.lead_runs("demo") not in ([], [("demo", "A-01.1")]))
        await env.settle()
        seen["prompts"] = "\n".join(p for c in env.sdk.clients[2:] for p in c.prompts)
        seen["undelivered"] = undelivered(env)
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["prompts"].index("ORPHAN-MSG-1") < seen["prompts"].index("ORPHAN-MSG-2")
    assert seen["undelivered"] == []


def test_message_ids_are_unique_per_lead_agent_across_a_take_back(env):
    crew = Crew(env)
    seen = {}

    async def go():
        lead = la(env, auto_start=True)
        lead.restart_base_s = 0.0
        env.mgr.lead_exit_hook = lead.on_lead_exit
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)

        async def on_switch(new_id, error):
            if new_id:
                await env.mgr.send_message("demo", "A-01.1", "TO-OLD")
                env.mgr.live[("demo", new_id)].turn_active = True  # a turn runs: the message is queued
                await env.mgr.send_message("demo", new_id, "TO-NEW")
                await crash_run(env, new_id)
                await env.until(lambda: ("demo", new_id) not in env.mgr.live)
                await env.until(lambda: env.run(new_id)["status"] != "running")

        await env.mgr.handoff_now("demo", "A-01.1", lambda: "note", on_switch)
        await env.settle()
        # both messages are queued inside on_switch already: wait for the take-back to send them on
        await env.until(lambda: not env.mgr.outbox("demo", "A-01.1"))
        rows = env.q("SELECT payload FROM run_event WHERE kind = 'system' AND payload LIKE '%message_queued%'")
        seen["ids"] = [json.loads(r["payload"])["id"] for r in rows]
        await env.mgr.stop_all()

    asyncio.run(go())
    assert len(seen["ids"]) >= 2 and len(seen["ids"]) == len(set(seen["ids"]))


def _orphans_scenario(env, monkeypatch, decline):
    """A lead dies after its predecessor ended, with two messages queued; the exit hook then declines to start one."""
    Crew(env)
    seen = {}

    async def go():
        lead = la(env, auto_start=True)
        lead.restart_base_s = 0.0
        env.mgr.lead_exit_hook = lead.on_lead_exit
        await lead.ensure("demo")
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        decline(lead)
        release = hold_handoff_stop(monkeypatch, env)
        t = asyncio.create_task(env.mgr.handoff_now("demo", "A-01.1", lambda: "note"))
        await env.until(lambda: ("demo", "A-01.2") in env.mgr.live and env.mgr.live[("demo", "A-01.1")].stopping)
        await env.mgr.send_message("demo", "A-01.1", "ORPHAN-MSG-1")
        await env.mgr.send_message("demo", "A-01.1", "ORPHAN-MSG-2")
        await crash_run(env, "A-01.2")
        await env.until(lambda: ("demo", "A-01.2") not in env.mgr.live)
        release.set()
        await t
        await env.settle()
        await env.until(lambda: undelivered(env))
        seen["events"] = [json.loads(r["payload"]) for r in env.q(
            "SELECT payload FROM run_event WHERE kind = 'system' AND (payload LIKE '%messages_undelivered%'"
            " OR payload LIKE '%message_carried%')")]
        seen["orphans"] = list(env.mgr.lead_orphans.get("demo", []))
        await env.mgr.stop_all()

    asyncio.run(go())
    return seen


def _check_reported(seen):
    assert not [e for e in seen["events"] if e["event"] == "message_carried"]  # not even an empty one
    (report,) = [e for e in seen["events"] if e["event"] == "messages_undelivered"]
    assert [m["text"] for m in report["messages"]] == ["ORPHAN-MSG-1", "ORPHAN-MSG-2"]
    assert seen["orphans"] == []


def test_orphans_are_reported_undelivered_when_the_exit_hook_is_cancelled(env, monkeypatch):
    def cancelled_hook(lead):
        async def hook(pid, rid, reason):
            asyncio.current_task().cancel()  # stop_all cancels the exit timers: here, in the middle of the hook
            await asyncio.sleep(10)
        env.mgr.lead_exit_hook = hook

    _check_reported(_orphans_scenario(env, monkeypatch, cancelled_hook))


def test_orphans_are_reported_undelivered_when_auto_start_is_off(env, monkeypatch):
    _check_reported(_orphans_scenario(env, monkeypatch, lambda lead: setattr(lead, "auto_start", False)))


def test_orphans_are_reported_undelivered_when_the_restart_budget_is_used_up(env, monkeypatch):
    _check_reported(_orphans_scenario(env, monkeypatch, lambda lead: setattr(lead, "max_restarts", 0)))


def test_a_flush_cancelled_during_the_send_puts_the_messages_back_in_order(env, monkeypatch):
    Crew(env)
    seen = {}

    async def go():
        lead = la(env, auto_start=True)
        await lead.ensure("demo")
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        lv = env.mgr.live[("demo", "A-01.1")]
        lv.turn_active = True
        await env.mgr.send_message("demo", "A-01.1", "FIRST")
        await env.mgr.send_message("demo", "A-01.1", "SECOND")
        lv.turn_active = False
        entered = asyncio.Event()

        async def gated(live, text):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(env.mgr, "_send", gated)
        t = asyncio.create_task(env.mgr._flush_outbox(lv))
        await entered.wait()
        assert lv.outbox == []  # in flight
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        seen["texts"] = [m["text"] for m in lv.outbox]
        monkeypatch.undo()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["texts"] == ["FIRST", "SECOND"]


@pytest.mark.parametrize("wrong", ["mismatch", "owner taken back"])
def test_a_wrong_or_waiting_seat_refuses_the_handoff_through_the_real_switch_and_the_old_lead_keeps_running(env, wrong):
    crew = Crew(env)
    for uid, name in (("ada", "Ada Owner"), ("bob", "Bob Other")):
        env.conn.execute("INSERT INTO user (id, uid, name, claude_config_dir, created_at) VALUES (?, ?, ?, ?, 'now')",
                         (uid, "uid-" + uid, name, "/seats/" + uid))
    set_setting(env.conn, "seat_owner", "ada")
    env.conn.execute("UPDATE agent SET seat_user_id = 'ada'")
    env.conn.commit()
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await queue_texts(env, "A-01.1", ["kept one", "kept two"])
        if wrong == "mismatch":  # moved off the owner's seat
            env.conn.execute("UPDATE agent SET seat_user_id = 'bob' WHERE id = 'A-01'")
        else:
            env.conn.execute("UPDATE agent SET seat_user_id = NULL")
            env.conn.execute("UPDATE user SET created_at = 'then' WHERE id = 'ada'")  # Bob is the first user
            commands.remove(env.conn, "demo", "seat_owner", by="po")
        env.conn.commit()
        env.now += 1000
        await merged(lead, 3)
        await env.settle()
        seen["live"] = env.mgr.lead_runs("demo")
        seen["switching"] = dict(env.mgr.switching)
        seen["wanted"] = env.mgr.live[("demo", "A-01.1")].handoff_wanted
        seen["outbox"] = env.mgr.outbox("demo", "A-01.1")
        seen["sent"] = "\n".join(env.sdk.clients[0].prompts[1:])
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["live"] == [("demo", "A-01.1")] and seen["switching"] == {} and seen["wanted"] is False
    assert seen["outbox"] == [] and seen["sent"].index("kept one") < seen["sent"].index("kept two")
    failed = env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff failed'")
    assert len(failed) == 1
    for words in ["Ada Owner", "Bob Other"] if wrong == "mismatch" else ["not accepted yet"]:
        assert words in failed[0]["detail"]


# failure injection: the other transitions of a switch --------------------------------------------------

def inject_seat_login(env, monkeypatch):
    """The shadow start's seat check fails: the start ends in _fail_start (overlap branch), never in _drive."""
    from moshpit.workers.base import AuthStatus
    real = env.mgr.adapter.check

    async def check(seat):
        if env.mgr.switching:
            return AuthStatus(False, detail="token expired")
        return await real(seat)

    monkeypatch.setattr(env.mgr.adapter, "check", check)


def test_a_shadow_start_that_fails_the_seat_login_writes_one_error_and_keeps_no_stale_reason(env, monkeypatch):
    seen = failed_switch(env, monkeypatch, inject_seat_login)
    assert_state_unchanged(seen)
    assert len(seen["errors"]) == 1 and seen["errors"][0]["run_id"] == "A-01.1"
    assert "seat login failed: token expired" in json.loads(seen["errors"][0]["payload"])["message"]
    assert seen["start_error"] == {}  # the reason was taken by the switch
    assert len(seen["audits"]) == 1 and "seat login failed" in seen["audits"][0]["detail"]
    assert env.run("A-01.2")["status"] == "failed"


def inject_queued(env, monkeypatch):
    """The seat is paused while the switch runs: the fresh run is queued and never goes live."""
    monkeypatch.setattr(env.mgr, "seat_paused", lambda key: bool(env.mgr.switching))


def test_a_fresh_run_that_stays_queued_is_dropped_and_the_switch_writes_one_error(env, monkeypatch):
    seen = failed_switch(env, monkeypatch, inject_queued)
    assert_state_unchanged(seen)
    assert seen["queue"] == [] and seen["start_error"] == {}  # the queued entry is taken out again
    assert len(seen["errors"]) == 1 and seen["errors"][0]["run_id"] == "A-01.1"
    assert "did not start" in json.loads(seen["errors"][0]["payload"])["message"]
    assert len(seen["audits"]) == 1


def test_a_run_stopped_during_the_switch_stays_stopped_and_the_switch_writes_one_error(env, monkeypatch):
    crew = Crew(env)
    gate = gate_second_connect(monkeypatch, env)
    seen = {}

    async def go():
        _, task = await open_overlap(env, crew)
        await env.mgr.stop("demo", "A-01.1")
        gate.set()
        await task
        await env.settle()
        await env.until(lambda: env.q("SELECT id FROM audit_event WHERE action = 'lead handoff failed'")
                        and not env.mgr.switching and env.mgr.lead_runs("demo") == [])
        seen["agent"] = env.agent("A-01")
        seen["live"] = env.mgr.lead_runs("demo")
        seen["switching"], seen["start_error"] = dict(env.mgr.switching), dict(env.mgr._start_error)
        seen["errors"] = env.q("SELECT run_id, payload FROM run_event WHERE project_id = 'demo' AND kind = 'error'")
        seen["audits"] = env.q("SELECT object_id FROM audit_event WHERE action = 'lead handoff failed'")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["agent"]["status"] == "stopped" and seen["agent"]["ended_at"]  # the stop is not undone
    assert seen["live"] == [] and seen["switching"] == {} and seen["start_error"] == {}
    assert len(seen["errors"]) == 1 and "stopped during the switch" in json.loads(seen["errors"][0]["payload"])["message"]
    assert len(seen["audits"]) == 1


def test_a_fresh_run_that_crashes_while_the_old_one_is_being_stopped_gets_a_crashed_error(env, monkeypatch):
    """The switch has taken the fresh run as live and is in adapter.stop(old); the fresh run's stream breaks now."""
    crew = Crew(env)
    release = hold_handoff_stop(monkeypatch, env)
    boom = asyncio.Event()
    real_events = env.mgr.adapter.events
    calls: list[int] = []

    async def events(handle):
        calls.append(1)
        it = real_events(handle).__aiter__()
        while True:
            nxt = asyncio.ensure_future(it.__anext__())
            if len(calls) < 2:  # the old lead
                try:
                    yield await nxt
                except StopAsyncIteration:
                    return
                continue
            stop = asyncio.ensure_future(boom.wait())
            done, _ = await asyncio.wait({nxt, stop}, return_when=asyncio.FIRST_COMPLETED)
            if stop in done:
                nxt.cancel()
                raise RuntimeError("stream broke")
            stop.cancel()
            try:
                yield nxt.result()
            except StopAsyncIteration:
                return

    monkeypatch.setattr(env.mgr.adapter, "events", events)
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        t = asyncio.create_task(env.mgr.handoff_now("demo", "A-01.1", lambda: "note"))
        await env.until(lambda: ("demo", "A-01.2") in env.mgr.live and env.mgr.live[("demo", "A-01.1")].successor)
        boom.set()
        await env.until(lambda: ("demo", "A-01.2") not in env.mgr.live)
        release.set()
        await t
        await env.settle()
        seen["errors"] = env.events("A-01.2", "error")
        seen["start_error"] = dict(env.mgr._start_error)
        await env.mgr.stop_all()

    asyncio.run(go())
    assert len(seen["errors"]) == 1 and seen["errors"][0]["kind"] == "crashed"
    assert "stream broke" in seen["errors"][0]["message"]
    assert seen["start_error"] == {}  # nothing is left behind


def test_a_reason_nobody_took_is_dropped_when_the_switch_ends(env, monkeypatch):
    crew = Crew(env)

    async def locked(live):
        env.mgr._start_error[("demo", "A-01.9")] = "left over"

    monkeypatch.setattr(env.mgr, "_switch_locked", locked)
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.mgr._switch(env.mgr.live[("demo", "A-01.1")])
        seen["start_error"], seen["switching"] = dict(env.mgr._start_error), dict(env.mgr.switching)
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["start_error"] == {} and seen["switching"] == {}


def set_agent_sync(env, **fields):
    c = db.connect(env.db_path)
    c.execute(f"UPDATE agent SET {', '.join(f'{k} = ?' for k in fields)} WHERE project_id = 'demo' AND id = 'A-01'",
              tuple(fields.values()))
    c.commit()
    c.close()


@pytest.mark.parametrize("change", [{"status": "paused"}, {"step": "hold"}, {"session_id": "taken-by-someone"},
                                    {"ended_at": "2030-01-01T00:00:00+00:00"}])
def test_a_change_between_the_read_and_the_write_of_the_reset_is_kept(env, monkeypatch, change):
    """The fresh run took the agent row and died; a person changes the row after the reset has read it."""
    def inject(env, monkeypatch):
        inject_after(env, monkeypatch)
        real = env.mgr._agent_fields
        reads: list[int] = []

        def fields(pid, agent_id):
            row = real(pid, agent_id)
            reads.append(1)
            if len(reads) == 2:  # the first read is the one before the switch
                set_agent_sync(env, **change)
            return row

        monkeypatch.setattr(env.mgr, "_agent_fields", fields)

    seen = failed_switch(env, monkeypatch, inject)
    for k, v in change.items():
        assert seen["agent"][k] == v  # the other writer's value is not rolled back
    assert seen["live"] == [("demo", "A-01.1")] and seen["switching"] == {}
    assert len(seen["errors"]) == 1 and len(seen["audits"]) == 1


def test_a_failed_switch_that_flushes_kept_messages_leaves_the_old_session_running(env, monkeypatch):
    """The fresh run took the row and died; the kept messages go out as a turn of the old lead, so the row says
    running (not the idle state from before) and holds the old session."""
    def inject(env, monkeypatch):
        inject_after(env, monkeypatch)
        env.mgr.live[("demo", "A-01.1")].outbox.append({"id": "m1", "text": "kept", "at": db.now()})

    seen = failed_switch(env, monkeypatch, inject)
    assert seen["agent"]["session_id"] == seen["before"]["session_id"] and seen["agent"]["ended_at"] is None
    assert seen["agent"]["status"] in ("running", seen["before"]["status"]) and seen["agent"]["status"] != "failed"
    assert seen["live"] == [("demo", "A-01.1")] and seen["switching"] == {}
    assert len(seen["errors"]) == 1 and len(seen["audits"]) == 1


# scrubbing outside a switch ----------------------------------------------------------------------------

def long_home_reason():
    from pathlib import Path
    home = str(Path.home())
    return home, f"broke at {home}/.claude/projects/demo " + "x" * 400


def test_a_start_that_fails_outside_a_switch_scrubs_and_cuts_the_reason(env, monkeypatch):
    from moshpit.workers.base import AuthStatus
    crew = Crew(env)  # noqa: F841
    home, reason = long_home_reason()

    async def check(seat):
        return AuthStatus(False, detail=reason)

    monkeypatch.setattr(env.mgr.adapter, "check", check)
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.q("SELECT 1 FROM run_event WHERE kind = 'error'"))
        await env.mgr.stop_all()

    asyncio.run(go())
    (err,) = env.q("SELECT payload FROM run_event WHERE kind = 'error'")
    message = json.loads(err["payload"])["message"]
    assert home not in message and "<path>" in message and len(message) <= 300
    step = env.agent("A-05")["step"]
    assert home not in step and "<path>" in step and len(step) <= 300


def test_a_message_that_cannot_be_sent_scrubs_and_cuts_the_reason(env, monkeypatch):
    crew = Crew(env)
    reason = long_path_reason()

    async def send(live, text):
        raise RuntimeError(reason)

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        lv = env.mgr.live[("demo", "A-01.1")]
        await env.until(lambda: not lv.turn_active)
        lv.outbox.append({"id": "m1", "text": "kept", "at": db.now()})
        monkeypatch.setattr(env.mgr, "_send", send)
        await env.mgr._flush_outbox(lv)
        monkeypatch.undo()
        await env.mgr.stop_all()

    asyncio.run(go())
    (err,) = env.q("SELECT payload FROM run_event WHERE kind = 'error'")
    message = json.loads(err["payload"])["message"]
    assert message.startswith("broke at <path>: xx xx") and len(message) == 300


def test_a_run_that_crashes_outside_a_switch_scrubs_and_cuts_the_reason(env, monkeypatch):
    crew = Crew(env)  # noqa: F841
    home, reason = long_home_reason()

    async def start(spec):
        raise RuntimeError(reason)

    monkeypatch.setattr(env.mgr.adapter, "start", start)
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.q("SELECT 1 FROM run_event WHERE kind = 'error'"))
        await env.mgr.stop_all()

    asyncio.run(go())
    (err,) = env.q("SELECT payload FROM run_event WHERE kind = 'error'")
    payload = json.loads(err["payload"])
    assert payload["kind"] == "crashed"
    assert home not in payload["message"] and "<path>" in payload["message"]
    assert len(payload["message"]) <= 300


# the reset never overwrites a row that something else settled during the switch -------------------------

def test_stop_during_switch_when_the_fresh_run_finishes_first(env, monkeypatch):
    crew = Crew(env)
    gate = gate_second_connect(monkeypatch, env)
    real = env.mgr._stop_new_run

    async def stop_new(pid, run_id):
        await real(pid, run_id)
        await env.until(lambda: (pid, run_id) not in env.mgr.live)
        await env.until(lambda: env.run(run_id)["status"] != "running")

    monkeypatch.setattr(env.mgr, "_stop_new_run", stop_new)
    seen = {}

    async def go():
        _, task = await open_overlap(env, crew)
        await env.mgr.stop("demo", "A-01.1")
        gate.set()
        await task
        await env.settle()
        await env.until(lambda: env.run("A-01.1")["status"] != "running")
        seen["agent"] = env.agent("A-01")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["agent"]["status"] == "stopped" and seen["agent"]["ended_at"]


def old_run_ends_then_fresh_run_dies(env, monkeypatch, reason, final):
    """The old lead ends by itself while the fresh run is still connecting; then the fresh run's connect fails."""
    from datetime import UTC, datetime, timedelta
    from tests.fakes import FakeClient
    ticks = iter(range(10**6))  # the clock moves one second at every read, so two reads never agree
    monkeypatch.setattr(db, "now", lambda: (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=next(ticks))).isoformat())
    crew = Crew(env)
    real = FakeClient.connect
    gate = asyncio.Event()

    async def connect(self):
        if len(env.sdk.clients) >= 2 and self is env.sdk.clients[1]:
            await gate.wait()
            raise RuntimeError("connect failed")
        await real(self)

    monkeypatch.setattr(FakeClient, "connect", connect)
    seen = {}

    async def go():
        _, task = await open_overlap(env, crew)
        old = env.mgr.live[("demo", "A-01.1")]
        old.exit_reason = reason
        await env.mgr.adapter.stop(old.run_handle, reason)
        await env.until(lambda: ("demo", "A-01.1") not in env.mgr.live)
        await env.until(lambda: env.run("A-01.1")["status"] != "running")
        seen["mid"] = env.agent("A-01")
        gate.set()
        await task
        await env.settle()
        await env.until(lambda: env.run("A-01.2")["status"] != "running")
        seen["agent"] = env.agent("A-01")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["mid"]["status"] == final and seen["mid"]["ended_at"]  # the old run's end settled the row
    # the switch failed and the old lead is gone too: failed, with the reason, never idle or running
    assert seen["agent"]["status"] == "failed" and seen["agent"]["ended_at"] == seen["mid"]["ended_at"]
    assert "connect failed" in seen["agent"]["step"] and len(seen["agent"]["step"]) <= 300
    assert seen["agent"]["session_id"] == seen["mid"]["session_id"]


def test_the_old_lead_completing_during_the_switch_is_not_undone_when_the_fresh_run_dies(env, monkeypatch):
    old_run_ends_then_fresh_run_dies(env, monkeypatch, "completed", "done")


def test_the_old_lead_crashing_during_the_switch_is_not_undone_when_the_fresh_run_dies(env, monkeypatch):
    old_run_ends_then_fresh_run_dies(env, monkeypatch, "crashed", "failed")


def test_the_reason_in_the_failed_row_of_an_ended_old_lead_has_no_home_path(env, monkeypatch):
    from tests.fakes import FakeClient
    crew = Crew(env)
    real = FakeClient.connect
    gate = asyncio.Event()
    home, reason = long_home_reason()

    async def connect(self):
        if len(env.sdk.clients) >= 2 and self is env.sdk.clients[1]:
            await gate.wait()
            raise RuntimeError(reason)
        await real(self)

    monkeypatch.setattr(FakeClient, "connect", connect)
    seen = {}

    async def go():
        _, task = await open_overlap(env, crew)
        old = env.mgr.live[("demo", "A-01.1")]
        old.exit_reason = "completed"
        await env.mgr.adapter.stop(old.run_handle, "completed")
        await env.until(lambda: ("demo", "A-01.1") not in env.mgr.live)
        gate.set()
        await task
        await env.settle()
        await env.until(lambda: env.run("A-01.2")["status"] != "running")
        seen["agent"] = env.agent("A-01")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["agent"]["status"] == "failed"
    assert home not in seen["agent"]["step"] and "<path>" in seen["agent"]["step"]
    assert len(seen["agent"]["step"]) <= 300


# a failed switch is not retried by itself ------------------------------------------------------------------

def test_a_failed_switch_is_not_retried_by_the_next_checks_and_ticks(env, monkeypatch):
    crew = Crew(env)
    break_second_start(monkeypatch, env)
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        lv = env.mgr.live[("demo", "A-01.1")]
        await env.until(lambda: not lv.turn_active)
        env.now += 1000
        await merged(lead, 3)
        await env.settle()
        seen["clients"] = len(env.sdk.clients)
        seen["audits"] = len(env.q("SELECT 1 FROM audit_event WHERE action = 'lead handoff failed'"))
        for _ in range(3):  # the trigger still holds (3 merges); the loop checks again and again
            env.now += 100
            await lead.check_handoff("demo")
            await lead.tick()
            await env.settle()
        seen["clients_after"] = len(env.sdk.clients)
        seen["audits_after"] = len(env.q("SELECT 1 FROM audit_event WHERE action = 'lead handoff failed'"))
        seen["wanted"], seen["switching"] = lv.handoff_wanted, dict(env.mgr.switching)
        seen["agent"] = env.agent("A-01")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["audits"] == 1 and seen["clients_after"] == seen["clients"] and seen["audits_after"] == 1
    assert seen["wanted"] is False and seen["switching"] == {}
    assert seen["agent"]["status"] != "failed"  # the old lead was never ended


# every old-run state against every way the fresh run can end ------------------------------------------------

OLD_KEY = ("demo", "A-01.1")
OLD_END = {"ended": "completed", "crashed": "crashed"}


async def end_old(env, how):
    """The old lead ends while the switch runs: by itself (completed, crashed) or by a human stop."""
    if how == "stopped":
        await env.mgr.stop("demo", "A-01.1")
    elif how == "silent":  # the stream ends with an end event that carries no reason: exit_reason stays unset
        await env.mgr.adapter.stop(env.mgr.live[OLD_KEY].run_handle, None)
    else:
        old = env.mgr.live[OLD_KEY]
        old.exit_reason = OLD_END[how]
        await env.mgr.adapter.stop(old.run_handle, OLD_END[how])
    await env.until(lambda: OLD_KEY not in env.mgr.live)
    await env.until(lambda: env.run("A-01.1")["status"] != "running")


def inject_fresh(env, monkeypatch, fresh, hook):
    """Make the fresh run end as `fresh` says. `hook` (the old run ends) runs at that point, before the failure."""
    from moshpit import handoff
    from tests.fakes import FakeClient
    real_connect, real_query, handoff_run = FakeClient.connect, FakeClient.query, env.mgr._handoff_run

    async def pre():
        if hook:
            await hook()

    def is_fresh(client):
        return len(env.sdk.clients) >= 2 and client is env.sdk.clients[1]

    if fresh == "note":
        def broken(*a, **kw):
            raise RuntimeError("no note")

        monkeypatch.setattr(handoff, "build_handoff", broken)
    elif fresh == "start":
        async def launch(e):
            await pre()
            raise RuntimeError("start failed")

        monkeypatch.setattr(env.mgr, "_launch", launch)
    elif fresh in ("connect", "takeover_early"):
        async def connect(self):
            if is_fresh(self):
                await pre()
                if fresh == "connect":
                    raise RuntimeError("connect failed")
            await real_connect(self)

        monkeypatch.setattr(FakeClient, "connect", connect)
    elif fresh == "prompt":
        async def query(self, text):
            if is_fresh(self):
                await pre()
                raise RuntimeError("prompt failed")
            await real_query(self, text)

        monkeypatch.setattr(FakeClient, "query", query)

        async def wait_dead(live, overlap=False):  # the fresh run is gone before the switch looks
            new_id = await handoff_run(live, overlap)
            await env.until(lambda: ("demo", new_id) not in env.mgr.live)
            return new_id

        monkeypatch.setattr(env.mgr, "_handoff_run", wait_dead)
    else:  # the fresh run is live when the hook runs: it ends (end_ok, end_crash) or goes on to the takeover
        async def slow(live, overlap=False):
            new_id = await handoff_run(live, overlap)
            await pre()
            nl = env.mgr.live.get(("demo", new_id))
            if nl and fresh != "takeover_late":
                reason = "completed" if fresh == "end_ok" else "crashed"
                nl.exit_reason = nl.exit_reason or reason
                await env.mgr.adapter.stop(nl.run_handle, reason)
                await env.until(lambda: ("demo", new_id) not in env.mgr.live)
            return new_id

        monkeypatch.setattr(env.mgr, "_handoff_run", slow)


def switch_matrix(env, monkeypatch, old, fresh):
    """One lead switch (3 merges) with the old run in state `old` and the fresh run ending as `fresh`."""
    crew = Crew(env)
    seen: dict = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[OLD_KEY].turn_active)
        seen["before"] = env.agent("A-01")

        async def hook():
            await end_old(env, old)
            seen["mid"] = env.agent("A-01")

        inject_fresh(env, monkeypatch, fresh, hook if old != "running" else None)
        env.now += 1000
        seen["rows"] = rows = []
        switch = asyncio.create_task(merged(lead, 3))

        async def watch():  # the row at every moment of the switch, not only at its end
            while not switch.done():
                row = env.agent("A-01")
                rows.append((row["status"], row["ended_at"]))
                await asyncio.sleep(0)

        watcher = asyncio.create_task(watch())
        try:
            await switch
        except Exception as ex:
            seen["raised"] = ex
        await watcher
        await env.settle()
        await asyncio.sleep(0.15)  # a late takeover or a late write would show here
        seen["agent"] = env.agent("A-01")
        seen["live"] = sorted(r for _, r in env.mgr.live)
        seen["switching"], seen["queue"] = dict(env.mgr.switching), list(env.mgr.queue)
        seen["start_error"] = dict(env.mgr._start_error)
        seen["clients"] = len(env.sdk.clients)
        seen["open"] = [i for i, c in enumerate(env.sdk.clients) if c.connected and not c.disconnected]
        seen["errors"] = env.q("SELECT run_id, payload FROM run_event WHERE project_id = 'demo' AND kind = 'error'")
        seen["failed_audits"] = env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff failed'")
        seen["handoff_audits"] = env.q("SELECT 1 FROM audit_event WHERE action = 'lead handoff'")
        seen["old_run"] = env.run("A-01.1")
        seen["fresh_run"] = env.run("A-01.2") if seen["clients"] > 1 else None
        await env.mgr.stop_all()

    asyncio.run(go())
    return seen


def assert_nothing_stuck(seen):
    assert seen["switching"] == {} and seen["queue"] == [] and seen["start_error"] == {}


def check_row(seen, old, fresh):
    a = seen["agent"]
    assert_nothing_stuck(seen)
    if fresh in ("takeover_early", "takeover_late") and old != "stopped":  # the fresh run is live: it takes the row
        assert seen["live"] == ["A-01.2"] and a["status"] in ("running", "waiting") and a["ended_at"] is None
        assert a["session_id"] == seen["fresh_run"]["session_id"]
        assert seen["errors"] == [] and seen["failed_audits"] == [] and len(seen["handoff_audits"]) == 1
        return
    assert len(seen["errors"]) == 1  # one error event for the failed switch
    assert len(seen["failed_audits"]) == 1 and seen["handoff_audits"] == []
    if old == "running":  # the old lead goes on and the row is as it was
        assert seen["live"] == ["A-01.1"] and seen["open"] == [0]
        assert same_row(a, seen["before"])
        assert seen["old_run"]["status"] == "running"
        return
    assert seen["live"] == [] and seen["open"] == []  # nothing keeps working
    assert a["ended_at"] and a["session_id"] == seen["old_run"]["session_id"]  # the old run's own session and end
    assert a["ended_at"] == seen["old_run"]["ended_at"] or old == "stopped"
    if old == "stopped":
        assert a["status"] == "stopped"
    else:  # the old lead ended by itself and the switch failed: failed, never idle or running
        assert a["status"] == "failed" and a["step"] and len(a["step"]) <= 300
        (err,) = seen["errors"]
        assert a["step"] == json.loads(err["payload"])["message"]  # the row says what the error event says


RUNNING = ["note", "start", "connect", "prompt", "end_ok", "end_crash", "takeover_early"]
ENDED = ["start", "connect", "prompt", "end_ok", "end_crash", "takeover_early", "takeover_late"]


@pytest.mark.parametrize("old, fresh", [("running", f) for f in RUNNING]
                         + [(o, f) for o in ("ended", "crashed", "silent", "stopped") for f in ENDED])
def test_switch_state_table(env, monkeypatch, old, fresh):
    seen = switch_matrix(env, monkeypatch, old, fresh)
    check_row(seen, old, fresh)


@pytest.mark.parametrize("old", ["ended", "crashed", "stopped"])
def test_a_row_that_someone_else_took_is_not_overwritten_when_the_switch_fails(env, monkeypatch, old):
    """After the old run ended, a person starts another session for the agent; the failed switch must leave it."""
    crew = Crew(env)
    seen: dict = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[OLD_KEY].turn_active)

        async def hook():
            await end_old(env, old)
            set_agent_sync(env, status="running", step=None, session_id="taken-by-someone", ended_at=None)

        inject_fresh(env, monkeypatch, "connect", hook)
        env.now += 1000
        await merged(lead, 3)
        await env.settle()
        await env.until(lambda: env.run("A-01.2")["status"] != "running")
        seen["agent"] = env.agent("A-01")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["agent"]["session_id"] == "taken-by-someone" and seen["agent"]["status"] == "running"
    assert seen["agent"]["ended_at"] is None


def test_a_switch_that_fails_while_the_old_run_is_still_ending_waits_for_its_end_and_the_row_stays_failed(env, monkeypatch):
    """The old lead completes, but its process is slow to close. The fresh run fails meanwhile. The old run's own end
    must not turn the row back into `done` after the failed switch has said `failed`."""
    from tests.fakes import FakeClient
    crew = Crew(env)
    gate = asyncio.Event()
    real = FakeClient.disconnect
    seen: dict = {}

    async def disconnect(self):
        if self is env.sdk.clients[0]:
            await gate.wait()
        await real(self)

    monkeypatch.setattr(FakeClient, "disconnect", disconnect)

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[OLD_KEY].turn_active)

        async def hook():  # the old run's end is under way, not written: it is still live, its driver still runs
            old = env.mgr.live[OLD_KEY]
            old.exit_reason = "completed"
            seen["stop"] = asyncio.create_task(env.mgr.adapter.stop(old.run_handle, "completed"))
            asyncio.get_running_loop().call_later(0.2, gate.set)

        inject_fresh(env, monkeypatch, "connect", hook)
        env.now += 1000
        await merged(lead, 3)
        await seen["stop"]
        await env.settle()
        await env.until(lambda: env.run("A-01.1")["status"] != "running")
        seen["agent"], seen["old_run"] = env.agent("A-01"), env.run("A-01.1")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["agent"]["status"] == "failed" and seen["agent"]["step"]
    assert seen["agent"]["session_id"] == seen["old_run"]["session_id"] and seen["agent"]["ended_at"]


def test_a_switch_stopped_while_the_fresh_run_is_still_closing_reports_only_when_that_run_has_ended(env, monkeypatch):
    """A human stop reaches the old run while the fresh run is live but slow to close. The switch must wait for the
    fresh run's end before it reports the failure, so the audit never shows a fresh run that still runs."""
    from tests.fakes import FakeClient
    crew = Crew(env)
    gate = asyncio.Event()
    connect_gate = gate_second_connect(monkeypatch, env)
    real = FakeClient.disconnect
    seen: dict = {"at_report": []}

    async def disconnect(self):
        if len(env.sdk.clients) >= 2 and self is env.sdk.clients[1]:
            await gate.wait()
        await real(self)

    monkeypatch.setattr(FakeClient, "disconnect", disconnect)

    async def go():
        _, switch = await open_overlap(env, crew)
        await env.mgr.stop("demo", "A-01.1")  # the fresh run has no process yet: it stops as soon as it is up
        await env.until(lambda: OLD_KEY not in env.mgr.live)
        connect_gate.set()
        asyncio.get_running_loop().call_later(0.2, gate.set)  # its process is slow to close
        while True:  # the first moment the failure is on record: what does the fresh run say?
            if env.q("SELECT 1 FROM audit_event WHERE action = 'lead handoff failed'") and not seen["at_report"]:
                seen["at_report"] = [env.run("A-01.2")["status"]]
            if switch.done():
                break
            await asyncio.sleep(0)
        await switch
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["at_report"] == ["interrupted"]


@pytest.mark.parametrize("fresh", ["end_ok", "end_crash"])
def test_the_end_of_a_fresh_run_never_shows_in_the_row_while_the_old_lead_goes_on(env, monkeypatch, fresh):
    seen = switch_matrix(env, monkeypatch, "running", fresh)
    assert seen["rows"] and all(ended is None and status not in ("done", "failed") for status, ended in seen["rows"])
    assert seen["old_run"]["status"] == "running" and same_row(seen["agent"], seen["before"])


def test_a_stop_and_then_a_crash_of_the_fresh_run_leaves_stopped(env, monkeypatch):
    """The stop comes while the fresh run is still connecting; it then goes live and its first prompt fails."""
    from tests.fakes import FakeClient
    crew = Crew(env)
    gate = gate_second_connect(monkeypatch, env)
    real = FakeClient.query

    async def query(self, text):
        if len(env.sdk.clients) >= 2 and self is env.sdk.clients[1]:
            raise RuntimeError("first prompt failed")
        await real(self, text)

    monkeypatch.setattr(FakeClient, "query", query)
    handoff_run = env.mgr._handoff_run

    async def slow(live, overlap=False):
        new_id = await handoff_run(live, overlap)
        await env.until(lambda: ("demo", new_id) not in env.mgr.live)
        return new_id

    monkeypatch.setattr(env.mgr, "_handoff_run", slow)
    seen = {}

    async def go():
        _, task = await open_overlap(env, crew)
        await env.mgr.stop("demo", "A-01.1")
        await env.until(lambda: OLD_KEY not in env.mgr.live)
        seen["mid"] = env.agent("A-01")
        gate.set()
        await task
        await env.settle()
        await env.until(lambda: env.run("A-01.2")["status"] != "running")
        seen["agent"], seen["live"] = env.agent("A-01"), list(env.mgr.live)
        seen["open"] = [c for c in env.sdk.clients if c.connected and not c.disconnected]
        seen["errors"] = env.q("SELECT 1 FROM run_event WHERE kind = 'error'")
        seen["audits"] = env.q("SELECT 1 FROM audit_event WHERE action = 'lead handoff failed'")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["mid"]["status"] == "stopped"
    assert seen["agent"]["status"] == "stopped" and seen["agent"]["ended_at"] == seen["mid"]["ended_at"]
    assert seen["live"] == [] and seen["open"] == []
    assert len(seen["errors"]) == 1 and len(seen["audits"]) == 1


def test_a_stop_before_the_fresh_run_connects_ends_it_and_it_never_takes_over(env, monkeypatch):
    crew = Crew(env)
    gate = gate_second_connect(monkeypatch, env)
    seen = {}

    async def go():
        _, task = await open_overlap(env, crew)
        await env.mgr.stop("demo", "A-01.1")
        await env.until(lambda: OLD_KEY not in env.mgr.live)  # the stop is written
        seen["rows"] = rows = []

        async def watch():  # the row must say stopped at every moment, not only at the end
            while not task.done():
                rows.append((env.agent("A-01")["status"], env.agent("A-01")["session_id"]))
                await asyncio.sleep(0)

        watcher = asyncio.create_task(watch())
        gate.set()
        await task
        await watcher
        await env.settle()
        await env.until(lambda: env.run("A-01.2")["status"] != "running")
        seen["agent"], seen["live"] = env.agent("A-01"), list(env.mgr.live)
        seen["shadow"] = [lv for lv in env.mgr.live.values() if lv.shadow]
        seen["open"] = [c for c in env.sdk.clients if c.connected and not c.disconnected]
        seen["clients"] = len(env.sdk.clients)
        seen["handoffs"] = env.q("SELECT 1 FROM audit_event WHERE action = 'lead handoff'")
        seen["errors"] = env.q("SELECT payload FROM run_event WHERE kind = 'error'")
        seen["old_run"] = env.run("A-01.1")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["agent"]["status"] == "stopped" and seen["agent"]["ended_at"]
    # the fresh run's end is written before the switch settles the row, so it does not write the row again later
    assert seen["agent"]["ended_at"] == seen["old_run"]["ended_at"]
    assert {s for s, _ in seen["rows"]} <= {"stopped"} and len({sid for _, sid in seen["rows"]}) <= 1
    assert seen["live"] == [] and seen["shadow"] == [] and seen["open"] == []
    assert seen["clients"] == 2 and seen["handoffs"] == []
    (err,) = seen["errors"]
    assert json.loads(err["payload"])["message"] == "stopped during the switch"


def test_a_stop_after_the_fresh_run_connects_and_before_it_takes_over_ends_it(env, monkeypatch):
    crew = Crew(env)
    handoff_run = env.mgr._handoff_run
    seen = {}

    async def slow(live, overlap=False):
        new_id = await handoff_run(live, overlap)  # the fresh run is live and has its prompt
        await env.mgr.stop("demo", "A-01.1")
        await env.until(lambda: not env.mgr.live)
        return new_id

    monkeypatch.setattr(env.mgr, "_handoff_run", slow)

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[OLD_KEY].turn_active)
        env.now += 1000
        await merged(lead, 3)
        await env.settle()
        await env.until(lambda: env.run("A-01.1")["status"] != "running"
                        and env.run("A-01.2")["status"] != "running")
        seen["agent"], seen["live"] = env.agent("A-01"), list(env.mgr.live)
        seen["open"] = [c for c in env.sdk.clients if c.connected and not c.disconnected]
        seen["clients"] = len(env.sdk.clients)
        seen["handoffs"] = env.q("SELECT 1 FROM audit_event WHERE action = 'lead handoff'")
        seen["errors"] = env.q("SELECT payload FROM run_event WHERE kind = 'error'")
        seen["audits"] = env.q("SELECT detail FROM audit_event WHERE action = 'lead handoff failed'")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["agent"]["status"] == "stopped" and seen["agent"]["ended_at"]
    assert seen["live"] == [] and seen["open"] == []
    assert seen["clients"] == 2 and seen["handoffs"] == []
    (err,), (audit,) = seen["errors"], seen["audits"]  # the switch says why it failed, in the event and the audit
    assert json.loads(err["payload"])["message"] == "stopped during the switch"
    assert json.loads(audit["detail"])["error"] == "stopped during the switch"


def test_a_stop_after_the_fresh_run_is_live_and_then_its_stream_raises_stays_interrupted(env, monkeypatch):
    """The stop ends both runs while the switch still waits; the fresh run's stream then raises. A stop is final:
    its run says `interrupted`, no crash is reported and the lead exit hook does not fire."""
    crew = Crew(env)
    handoff_run, real_events = env.mgr._handoff_run, env.mgr.adapter.events
    seen: dict = {"hook": []}

    async def hook(pid, run_id, reason):
        seen["hook"].append((run_id, reason))

    async def slow(live, overlap=False):
        new_id = await handoff_run(live, overlap)  # the fresh run is live and has its prompt
        await env.mgr.stop("demo", "A-01.1")
        await env.until(lambda: not env.mgr.live)
        return new_id

    async def events(handle):
        async for ev in real_events(handle):
            yield ev
        if handle.run_id == "A-01.2":
            raise RuntimeError("stream broke after the stop")

    monkeypatch.setattr(env.mgr, "_handoff_run", slow)
    monkeypatch.setattr(env.mgr.adapter, "events", events)

    async def go():
        env.mgr.lead_exit_hook = hook
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[OLD_KEY].turn_active)
        env.now += 1000
        await merged(lead, 3)
        await env.settle()
        await env.until(lambda: env.run("A-01.2")["status"] != "running")
        await env.settle()  # a hook task made by the run's end would have run by now
        seen["fresh"], seen["agent"] = env.run("A-01.2"), env.agent("A-01")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["fresh"]["status"] == "interrupted" and seen["fresh"]["exit_reason"] == "stopped"
    assert seen["agent"]["status"] == "stopped"
    assert seen["hook"] == []


# a failed switch consumes its trigger ------------------------------------------------------------------------

def die_once_live(env):
    """Every switch: the fresh run goes live, then dies, and the old lead goes on (the abandoned path)."""
    orig = env.mgr.handoff_now

    def chain(real):
        async def both(new_id, error):
            if real:
                await real(new_id, error)
            if new_id:
                await crash_run(env, new_id)
                await env.until(lambda: ("demo", new_id) not in env.mgr.live)
                await env.until(lambda: env.run(new_id)["status"] != "running")
        return both

    async def spy(pid, rid, build, on_switch=None, *a, **kw):
        return await orig(pid, rid, build, chain(on_switch), *a, **kw)

    env.mgr.handoff_now = spy


def consume_case(env, monkeypatch, kind, how="start"):
    """The switch fails for `kind` (`how`: the fresh run does not start, or it goes live and dies). The clock then
    runs far past the back-off over several ticks; only a new trigger event may start the next switch."""
    crew = Crew(env)
    if kind == "context_size":
        env.sdk.contexts = [{"totalTokens": 120_000, "maxTokens": 1_000_000}]
    if how == "start":
        break_second_start(monkeypatch, env)
    else:
        die_once_live(env)
    seen: dict = {}

    def count():
        return len(env.sdk.clients), len(env.q("SELECT 1 FROM audit_event WHERE action = 'lead handoff failed'"))

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        lv = env.mgr.live[OLD_KEY]
        await env.until(lambda: not lv.turn_active)
        await lead.tick()  # takes the baseline
        env.now += 1000
        if kind == "merged_tasks":
            await merged(lead, 3)
        elif kind == "phase_change":
            env.conn.execute("UPDATE project SET current_phase = 'second' WHERE id = 'demo'")
            env.conn.commit()
            await lead.check_handoff("demo")
        else:
            await lead.tick()
        await env.settle()
        seen["first"] = count()
        for _ in range(4):  # the trigger still reads as true; the clock is far past the back-off
            env.now += 700
            await lead.check_handoff("demo")
            await lead.tick()
            await env.settle()
            await asyncio.sleep(0.05)
        seen["after"] = count()
        env.now += 700
        if kind == "merged_tasks":
            await merged(lead, 3)
        elif kind == "phase_change":
            env.conn.execute("UPDATE project SET current_phase = 'third' WHERE id = 'demo'")
            env.conn.commit()
            await lead.check_handoff("demo")
        else:
            env.sdk.contexts[:] = [{"totalTokens": 150_000, "maxTokens": 1_000_000}]
            await env.mgr.send_message("demo", "A-01.1", "more work")
            await env.until(lambda: not lv.turn_active)
            await lead.tick()
        await env.settle()
        await env.until(lambda: len(env.q("SELECT 1 FROM audit_event WHERE action = 'lead handoff failed'")) >= 2)
        seen["new_event"] = count()
        await env.mgr.stop_all()

    asyncio.run(go())
    return seen


@pytest.mark.parametrize("kind", ["merged_tasks", "phase_change", "context_size"])
def test_a_failed_switch_consumes_its_trigger_until_a_new_event(env, monkeypatch, kind):
    seen = consume_case(env, monkeypatch, kind)
    assert seen["first"] == (2, 1)
    assert seen["after"] == seen["first"]  # no new client, no second audit row, however long we wait
    assert seen["new_event"] == (3, 2)  # a new trigger event starts one switch


def test_a_failed_switch_of_an_old_session_does_not_reset_the_merge_count_of_a_newer_session(env, monkeypatch):
    """The old lead ends during its switch. A merge then starts a new session, keyed to the fresh run, which counts
    it. The fresh run fails, and that late failure belongs to the old session: the count of the new one stays."""
    crew = Crew(env)
    seen: dict = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[OLD_KEY].turn_active)

        async def hook():  # the old run is gone; the fresh run, not yet failed, is the only lead
            await end_old(env, "crashed")
            await merged(lead, 2)
            seen["during"] = {k: (v.run_id, v.merged) for k, v in lead._sessions.items()}

        inject_fresh(env, monkeypatch, "connect", hook)
        env.now += 1000
        await merged(lead, 3)  # the old session's third merge: the switch starts, and fails after the hook
        await env.settle()
        seen["after"] = {k: (v.run_id, v.merged) for k, v in lead._sessions.items()}
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["during"] == {"demo": ("A-01.2", 2)}  # a session of its own, for the fresh run
    assert seen["after"] == seen["during"]  # the failed switch of the old session did not touch its count


@pytest.mark.parametrize("kind", ["merged_tasks", "phase_change", "context_size"])
def test_an_abandoned_switch_consumes_its_trigger_until_a_new_event(env, monkeypatch, kind):
    """The fresh run goes live, then dies, and the old lead keeps running: the trigger is used up all the same."""
    seen = consume_case(env, monkeypatch, kind, how="live_then_dies")
    assert seen["first"] == (2, 1)
    assert seen["after"] == seen["first"]  # the back-off is long over: still no new client, no second audit row
    assert seen["new_event"] == (3, 2)  # a new trigger event starts exactly one switch


# a home path reaches the switch error by three routes -----------------------------------------------------

def inject_fresh_error_event_with_home(env, monkeypatch):
    """The fresh run goes live, its first prompt fails inside the adapter, which writes an error event that carries
    a home path. That event is what `_run_error` reads."""
    from tests.fakes import FakeClient
    real = FakeClient.query
    handoff_run = env.mgr._handoff_run
    _, reason = long_home_reason()

    async def slow(live, overlap=False):
        new_id = await handoff_run(live, overlap)
        await env.until(lambda: ("demo", new_id) not in env.mgr.live)
        return new_id

    monkeypatch.setattr(env.mgr, "_handoff_run", slow)

    async def query(self, text):
        if len(env.sdk.clients) >= 2 and self is env.sdk.clients[-1]:
            raise RuntimeError(reason)
        await real(self, text)

    monkeypatch.setattr(FakeClient, "query", query)


def inject_builder_with_home(env, monkeypatch):
    from moshpit import handoff
    _, reason = long_home_reason()

    def broken(*a, **kw):
        raise RuntimeError(reason)

    monkeypatch.setattr(handoff, "build_handoff", broken)


def test_the_reason_a_failed_switch_reports_from_the_fresh_run_error_has_no_home_path(env, monkeypatch):
    seen = failed_switch(env, monkeypatch, inject_fresh_error_event_with_home)
    home, _ = long_home_reason()
    (audit,) = seen["audits"]
    assert home not in audit["detail"] and "<path>" in audit["detail"]


def test_the_reason_a_failed_switch_reports_from_the_note_builder_has_no_home_path_and_is_cut(env, monkeypatch):
    seen = failed_switch(env, monkeypatch, inject_builder_with_home)
    home, _ = long_home_reason()
    (audit,) = seen["audits"]
    assert home not in audit["detail"] and "<path>" in audit["detail"]
    (err,) = seen["errors"]  # the switch wrote this error event itself
    message = json.loads(err["payload"])["message"]
    assert home not in message and "<path>" in message and len(message) <= 300


FRESH_LEAK = ("cannot open /tmp/zz/secret.txt Bearer AbCdEfGhIjKlMnOpQrStUvWxYz0123456789 "
              "sk-ant-FAKEabcdefghijklmnop")
FRESH_SECRETS = ("/tmp/zz", "secret.txt", "AbCdEfGhIjKl", "sk-ant", "FAKEabc")


def test_the_switch_scrubs_a_recorded_error_itself_even_when_the_adapter_event_is_raw(env, monkeypatch):
    """Defence at the consumer: an adapter that wrote its crashed event raw must not reach the audit row (what
    on_switch hears) or the agent row."""
    from moshpit.workers import claude as claude_worker
    monkeypatch.setattr(claude_worker, "short_reason", lambda text: text)
    leaky_switch(env, monkeypatch, events_too=False)


def test_a_fresh_lead_whose_first_prompt_raises_leaks_nothing_through_its_crashed_event_the_audit_or_on_switch(env, monkeypatch):
    leaky_switch(env, monkeypatch, events_too=True)


def leaky_switch(env, monkeypatch, events_too):
    from tests.fakes import FakeClient
    real = FakeClient.query
    handoff_run = env.mgr._handoff_run

    async def slow(live, overlap=False):
        new_id = await handoff_run(live, overlap)
        await env.until(lambda: ("demo", new_id) not in env.mgr.live)
        return new_id

    monkeypatch.setattr(env.mgr, "_handoff_run", slow)

    async def query(self, text):
        if len(env.sdk.clients) >= 2 and self is env.sdk.clients[-1]:
            raise RuntimeError(FRESH_LEAK)
        await real(self, text)

    monkeypatch.setattr(FakeClient, "query", query)
    seen = failed_switch(env, monkeypatch, lambda env, monkeypatch: None)
    assert seen["errors"] and seen["audits"]
    texts = {"audit": [a["detail"] for a in seen["audits"]], "agent": [str(v) for v in seen["agent"].values()]}
    if events_too:
        texts["event"] = [e["payload"] for e in seen["errors"]]
    for name, items in texts.items():
        for text in items:
            for secret in FRESH_SECRETS:
                assert secret not in text, (name, secret, text)
    assert any("RuntimeError" in t for t in texts["audit"])
    if events_too:
        assert any("RuntimeError" in t for t in texts["event"])


# the crash right after the start returns, while the switch still runs -------------------------------------

def test_a_fresh_run_whose_event_stream_breaks_at_once_is_reported_once_by_the_switch(env, monkeypatch):
    def inject(env, monkeypatch):  # the old lead is already streaming: this is the first call, the fresh run's
        async def events(handle):
            raise RuntimeError("stream broke at once")
            yield

        monkeypatch.setattr(env.mgr.adapter, "events", events)

    seen = failed_switch(env, monkeypatch, inject)
    assert_state_unchanged(seen)
    assert len(seen["errors"]) == 1 and len(seen["audits"]) == 1
    (err,) = seen["errors"]
    assert err["run_id"] == "A-01.1" and json.loads(err["payload"])["kind"] == "handoff"  # the switch's, not a crash event
    assert "stream broke at once" in json.loads(err["payload"])["message"]


# messages that cannot be forwarded or resumed ------------------------------------------------------------

def long_path_reason():
    """A home path and, after it, more text than the event keeps."""
    home = long_home_reason()[0]
    return f"broke at {home}/.claude/projects/demo: " + "xx " * 200


def test_a_message_that_cannot_be_forwarded_to_the_fresh_run_scrubs_and_cuts_the_reason(env, monkeypatch):
    crew = Crew(env)  # noqa: F841
    reason = long_path_reason()

    async def send_message(pid, run_id, text, **_):
        raise RuntimeError(reason)

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        lv = env.mgr.live[("demo", "A-01.1")]
        await env.until(lambda: not lv.turn_active)
        lv.outbox.append({"id": "m1", "text": "kept", "at": db.now()})
        monkeypatch.setattr(env.mgr, "send_message", send_message)
        await env.mgr._forward_outbox(lv, "A-01.2")
        monkeypatch.undo()
        await env.mgr.stop_all()

    asyncio.run(go())
    (err,) = env.q("SELECT payload FROM run_event WHERE kind = 'error'")
    message = json.loads(err["payload"])["message"]
    assert message.startswith("broke at <path>: xx xx") and len(message) == 300


def test_a_message_that_cannot_be_sent_at_the_resume_of_a_cut_turn_scrubs_and_cuts_the_reason(env, monkeypatch):
    crew = Crew(env)
    reason = long_path_reason()
    seen = {}

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        flag, nl = await paused_handoff(env, crew, monkeypatch)
        nl.cut = True

        async def send(live, text):
            raise RuntimeError(reason)

        monkeypatch.setattr(env.mgr, "_send", send)
        await resume(env, flag, nl)
        seen["errors"] = env.events("A-01.2", "error")
        await env.mgr.stop_all()

    asyncio.run(go())
    (err,) = seen["errors"]
    assert err["kind"] == "message_send"
    assert err["message"].startswith("broke at <path>: xx xx") and len(err["message"]) == 300


def test_a_message_the_dead_lead_never_saw_counts_as_delivered_by_the_next_one(env, monkeypatch):
    Crew(env)
    seen = {}

    async def go():
        lead = la(env, auto_start=True)
        lead.restart_base_s = 0.0
        env.mgr.lead_exit_hook = lead.on_lead_exit
        await lead.ensure("demo")
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        release = hold_handoff_stop(monkeypatch, env)
        t = asyncio.create_task(env.mgr.handoff_now("demo", "A-01.1", lambda: "note"))
        await env.until(lambda: ("demo", "A-01.2") in env.mgr.live and env.mgr.live[("demo", "A-01.1")].stopping)
        await env.mgr.send_message("demo", "A-01.1", "ORPHAN", "r1")
        await crash_run(env, "A-01.2")
        await env.until(lambda: ("demo", "A-01.2") not in env.mgr.live)
        release.set()
        await t
        await env.until(lambda: ("demo", "A-01.3") in env.mgr.live)
        await env.until(lambda: any(e.get("event") == "chat_delivered" for e in env.events("A-01.3", "system")))
        seen["chat"] = [e["chat"] for e in env.events("A-01.3", "system") if e.get("event") == "chat_delivered"]
        await env.mgr.stop_all()

    asyncio.run(go())
    assert seen["chat"] == [["r1"]]
