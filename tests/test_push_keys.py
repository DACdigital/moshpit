"""The sandbox and the runs hide every push key file named in integrations.yaml. While one of them cannot be told,
no project command and no run starts, and the message names the file or the key, never a value."""

import asyncio
import json
import os
from types import SimpleNamespace
from pathlib import Path

import pytest

from moshpit import handoff, mirror_import, sandbox, stops
from moshpit.flow.service import MERGE_WAITS
from moshpit.gates.errors import GateError
from moshpit.integrations import config, task_push
from moshpit.lead import LeadAgent
from moshpit.runs.manager import RunError, _deploy_keys
from tests.flow_env import MOCKUP, make_api
from tests.test_acceptance import acc, po_run_ids  # noqa: F401 (fixture)
from tests.run_env import Env
from tests.test_dispatcher import ready3  # noqa: F401 (fixture)
from tests.test_lead_handoff import Crew, env, la, lead_clock  # noqa: F401 (fixture)
from tests.test_runs import finish_behavior, run

SECRET = "hunter2"
needs_sandbox = pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")


def write(data_dir, text):
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / config.FILE).write_text(text)


UNKNOWN = [
    pytest.param("demo: [unclosed\n", "cannot be read", id="broken-yaml"),
    pytest.param(f"demo: {{push: {{key: !!bool {SECRET}}}}}\n", "demo.push.key", id="tagged-bool"),
    pytest.param(f"demo: {{push: {{key: !!timestamp {SECRET}}}}}\n", "demo.push.key", id="tagged-date"),
    pytest.param(f"demo: {{push: {{key: *{SECRET}}}}}\n", "cannot be read", id="alias"),
    pytest.param(f"- {SECRET}\n", "must be a mapping of project ids", id="not-a-mapping"),
    pytest.param(f"demo: {SECRET}\n", "demo must be a mapping", id="project-not-a-mapping"),
    pytest.param(f"other: {{push: {SECRET}}}\n", "other.push must be a mapping", id="push-not-a-mapping"),
    pytest.param(f"demo: {{push: {{key: [{SECRET}]}}}}\n", "demo.push.key", id="key-not-text"),
    pytest.param("demo: {push: {key: 17}}\n", "demo.push.key", id="key-a-number"),
    pytest.param(f"demo: {{push: {{key: '~nosuchuser_{SECRET}/k'}}}}\n", "demo.push.key", id="key-no-such-user"),
    pytest.param(f'demo: {{push: {{key: "/{SECRET}\\0k"}}}}\n', "demo.push.key", id="key-with-nul"),
    pytest.param(f'demo: {{push: {{key: "/{SECRET}\\ud800"}}}}\n', "demo.push.key", id="key-not-encodable"),
]


@pytest.mark.parametrize(("text", "named"), UNKNOWN)
def test_an_unknown_key_path_refuses_the_sandbox(tmp_path, text, named):
    write(tmp_path, text)

    with pytest.raises(sandbox.BindRefused) as e:
        sandbox.secret_paths(tmp_path)

    message = str(e.value)
    assert config.FILE in message and named in message and SECRET not in message


@pytest.mark.parametrize("text", [None, "", "demo:\n", "demo: {push: }\n", "demo: {push: {remote: x}}\n",
                                  "demo: {push: {key: ''}}\n", "demo: {forge: 7}\n"],
                         ids=["no-file", "empty", "empty-project", "empty-push", "no-key", "empty-key", "other-section"])
def test_a_file_without_a_key_refuses_nothing(tmp_path, text):
    if text is not None:
        write(tmp_path, text)

    assert tmp_path.resolve() in sandbox.secret_paths(tmp_path)


def test_the_keys_of_a_linked_file_are_hidden(tmp_path):
    key = tmp_path / "keys" / "deploy"
    write(tmp_path / "real", f"demo: {{push: {{key: {key}}}}}\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / config.FILE).symlink_to(tmp_path / "real" / config.FILE)

    assert key in sandbox.secret_paths(tmp_path / "data")


def test_the_message_says_that_every_project_waits_and_how_to_go_on(tmp_path):
    write(tmp_path, "other: {push: {key: 17}}\n")

    with pytest.raises(sandbox.BindRefused) as e:
        sandbox.secret_paths(tmp_path)

    assert "other.push.key" in str(e.value)
    assert "No project starts runs or commands until this entry is corrected or removed." in str(e.value)


@pytest.mark.parametrize("text", [
    "other: {forge: {approved: {at: 2026-02-30}}}\ndemo: {push: {key: /keys/deploy}}\n",
    "other: {push: {key: /keys/other, branches: [2026-02-30]}, models: !unknown x}\ndemo: {push: {key: /keys/deploy}}\n",
], ids=["another-section", "beside-a-key"])
def test_a_wrong_value_that_is_no_key_stops_no_other_project(tmp_path, text):
    write(tmp_path, text)

    assert Path("/keys/deploy") in sandbox.secret_paths(tmp_path)
    assert config.section(tmp_path, "demo", "push") == {"key": "/keys/deploy"}
    with pytest.raises(config.ConfigError, match="integrations.yaml"):  # its own project still reads as broken
        config.project_strict(tmp_path, "other")


def test_a_relative_key_is_hidden_wherever_it_could_be_meant_and_stops_nothing(tmp_path, monkeypatch):
    for base in ("data", "cwd", "work"):
        (tmp_path / base / "keys").mkdir(parents=True)
        (tmp_path / base / "keys" / "deploy").write_text("x")
    write(tmp_path / "data", "demo: {push: {key: keys/deploy}}\n")
    monkeypatch.chdir(tmp_path / "cwd")

    hidden = sandbox.secret_paths(tmp_path / "data", roots=[tmp_path / "work"])

    for base in ("data", "cwd", "work"):
        assert (tmp_path / base / "keys" / "deploy").resolve() in hidden
    assert (tmp_path / "work").resolve() not in hidden


def test_a_link_to_a_file_that_is_gone_refuses_the_sandbox(tmp_path):
    (tmp_path / config.FILE).symlink_to(tmp_path / "gone.yaml")

    with pytest.raises(sandbox.BindRefused, match="integrations.yaml cannot be read"):
        sandbox.secret_paths(tmp_path)


def test_the_keys_are_read_through_a_linked_data_folder(tmp_path):
    write(tmp_path / "real", "demo: {push: {key: /keys/deploy}}\n")
    (tmp_path / "data").symlink_to(tmp_path / "real")

    assert Path("/keys/deploy") in sandbox.secret_paths(tmp_path / "data")


@needs_sandbox
def test_a_project_command_cannot_read_a_key_that_a_linked_file_names(tmp_path):
    work = tmp_path / "work"
    (work / "keys").mkdir(parents=True)
    (work / "keys" / "deploy").write_text(SECRET)
    write(tmp_path / "real", f"demo: {{push: {{key: {work / 'keys' / 'deploy'}}}}}\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / config.FILE).symlink_to(tmp_path / "real" / config.FILE)

    r = sandbox.run_project_command(["cat", "keys/deploy"], kind="test", cwd=work, timeout=30,
                                    data_dir=tmp_path / "data")

    assert r.limit is None and SECRET not in r.stdout + r.stderr


def test_a_run_waits_in_the_queue_and_goes_on_after_the_fix(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    env.sdk.behavior = finish_behavior()
    tid = env.task()
    can_start = env.mgr._can_start
    monkeypatch.setattr(env.mgr, "_can_start", lambda e: False)

    async def go():
        assert (await env.mgr.start_run("demo", "A-05", tid))["state"] == "queued"
        write(tmp_path / "data", "other: {push: oops}\n")
        monkeypatch.setattr(env.mgr, "_can_start", can_start)
        await env.mgr._drain()
        assert len(env.mgr.queue) == 1 and not env.sdk.clients
        write(tmp_path / "data", "other: {push: {}}\n")
        await env.mgr._drain()
        await env.until(lambda: env.run("A-05.1")["status"] != "running")

    run(go())
    assert env.sdk.clients
    env.close()


def test_the_project_page_and_the_home_page_show_the_problem(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    write(tmp_path / "data", "other: {push: oops}\n")

    with env.mgr._db() as c:
        shown = env.mgr.config_error(c, "demo")

    assert "other.push must be a mapping" in shown and env.mgr.keys_problem() == shown
    env.close()


def test_a_wrong_file_in_the_default_data_folder_is_named_as_such(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    write(tmp_path / "home" / ".moshpit", "demo: {push: {key: 17}}\n")

    with pytest.raises(RunError) as e:
        _deploy_keys(None, tmp_path / "home" / ".moshpit", default=True)

    assert "in the default data folder" in e.value.message and str(tmp_path) not in e.value.message


def test_a_project_command_does_not_start_and_says_why(tmp_path, monkeypatch):
    write(tmp_path / "data", "other: {push: oops}\n")
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))

    r = sandbox.run_project_command(["true"], kind="test", cwd=tmp_path / "work", timeout=5,
                                    data_dir=tmp_path / "data")

    assert r.limit == "unavailable" and r.returncode is None
    assert "integrations.yaml: other.push must be a mapping" in r.reason


def test_no_run_starts_while_a_key_of_any_project_is_unknown(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    write(tmp_path / "data", "other: {push: oops}\n")

    with pytest.raises(RunError) as e:
        run(env.mgr.start_run("demo", "A-05", env.task()))

    assert e.value.status == 422 and "integrations.yaml: other.push must be a mapping" in e.value.message
    assert not env.sdk.clients
    env.close()


def test_the_check_beside_a_command_does_not_start(tmp_path, monkeypatch):
    write(tmp_path / "data", "other: {push: oops}\n")
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))
    monkeypatch.setattr(sandbox, "_protected", {(tmp_path / "data").resolve()})

    r = sandbox.run_beside(["true"], ["true"], lambda job: pytest.fail("started"), kind="test",
                           cwd=tmp_path / "work", timeout=5)

    assert r.limit == "unavailable" and "other.push must be a mapping" in r.reason

    with pytest.raises(sandbox.BesideError, match="other.push must be a mapping"):
        sandbox.start_beside(["true"], ["true"], cwd=tmp_path / "work", kind="test")


def test_the_home_page_data_carries_the_problem(tmp_path, repo, monkeypatch):
    client, _ = make_api(tmp_path, repo, monkeypatch)
    with client as c:
        write(tmp_path / "data", "other: {push: oops}\n")

        assert "other.push must be a mapping" in c.get("/v1/overview").json()["settings_problem"]


def test_a_refused_task_push_keeps_the_reason():
    stop = task_push._mirror_stop(mirror_import.ImportRefused("push_keys", "other.push must be a mapping"))

    assert "other.push must be a mapping" in stop.text


def test_a_relative_key_stops_no_run(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    env.sdk.behavior = finish_behavior()
    write(tmp_path / "data", "demo: {push: {key: keys/deploy}}\n")

    async def go():
        await env.mgr.start_run("demo", "A-05", env.task())
        await env.until(lambda: env.run("A-05.1")["status"] != "running")

    run(go())
    assert env.sdk.clients
    env.close()


def test_a_waiting_run_starts_by_itself_once_the_key_can_be_told(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    env.sdk.behavior = finish_behavior()
    tid = env.task()
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 3:  # the operator corrects the entry while the run waits
            write(tmp_path / "data", "other: {push: {}}\n")
        await asyncio.sleep(0)

    env.mgr._sleep = sleep
    can_start = env.mgr._can_start
    monkeypatch.setattr(env.mgr, "_can_start", lambda e: False)

    async def go():
        assert (await env.mgr.start_run("demo", "A-05", tid))["state"] == "queued"
        write(tmp_path / "data", "other: {push: oops}\n")
        monkeypatch.setattr(env.mgr, "_can_start", can_start)
        await env.mgr._drain()  # nobody drains after this: the timer has to
        await env.until(lambda: env.sdk.clients and env.run("A-05.1")["status"] != "running")

    run(go())
    assert len(waits) >= 3
    env.close()


def test_a_relative_key_that_names_a_folder_hides_no_tree(tmp_path):
    write(tmp_path / "data", "demo: {push: {key: .}}\n")
    (tmp_path / "work").mkdir()

    assert sandbox._push_keys(tmp_path / "data", [tmp_path / "work"]) == []


PASTED = "-----BEGIN KEY-----\nc2VjcmV0aHVudGVyMg\n-----END KEY-----\n"
LONG = "hunter2" + "k" * 300


def refuse_look(monkeypatch, refused):
    """The look at `refused` fails as in a folder that may not be entered, also for root."""
    real = os.stat

    def stat(path, *args, **kwargs):
        if kwargs.get("follow_symlinks", True) and str(path) == str(refused):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)


def closed_file(tmp_path):
    (tmp_path / "closed").mkdir()
    (tmp_path / "closed" / "deploy").write_text("x")
    return tmp_path / "closed" / "deploy"


@pytest.mark.parametrize("case", ["long-relative", "long-absolute", "pasted", "closed-relative", "closed-absolute", "loop"])
def test_a_key_path_that_cannot_be_looked_at_is_named_without_its_value(tmp_path, monkeypatch, caplog, case):
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path)
    if case.startswith("closed"):
        refuse_look(monkeypatch, closed_file(tmp_path))
    (tmp_path / "hunter2loop").symlink_to(tmp_path / "hunter2loop")
    value = {"long-relative": LONG, "long-absolute": f"/{LONG}", "pasted": PASTED,
             "closed-relative": "closed/deploy", "closed-absolute": f"{tmp_path}/closed/deploy",
             "loop": str(tmp_path / "hunter2loop")}[case]
    write(tmp_path / "data", json.dumps({"demo": {"push": {"key": value}}}))
    with pytest.raises(sandbox.SecretsUnknown) as e:
        sandbox.secret_paths(tmp_path / "data")

    assert "demo.push.key" in e.value.message
    for part in (SECRET, "c2VjcmV0", "closed/deploy"):
        assert part not in e.value.message and part not in caplog.text
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_a_linked_file_in_a_closed_folder_is_said_and_the_home_page_answers(tmp_path, repo, monkeypatch):
    client, _ = make_api(tmp_path, repo, monkeypatch)
    with client as c:
        (tmp_path / "data").mkdir(exist_ok=True)
        link = tmp_path / "data" / "integrations.yaml"
        link.symlink_to(closed_file(tmp_path))
        refuse_look(monkeypatch, link)
        r = c.get("/v1/overview")

    assert r.status_code == 200 and "integrations.yaml cannot be read" in r.json()["settings_problem"]


def test_a_broken_file_says_to_correct_the_file(tmp_path):
    write(tmp_path, "demo: [unclosed\n")

    with pytest.raises(sandbox.SecretsUnknown) as e:
        sandbox.secret_paths(tmp_path)

    assert "until the file is corrected" in e.value.message



@pytest.mark.parametrize("broken", ["other: {push: oops}\n", "demo: [unclosed\n"], ids=["entry", "file"])
def test_moshpits_own_start_waits_and_runs_once_after_the_fix(tmp_path, repo, monkeypatch, broken):
    env = Env(tmp_path, repo, monkeypatch)
    env.sdk.behavior = finish_behavior()
    tid = env.task()
    write(tmp_path / "data", broken)

    async def go():
        with stops.by_moshpit():
            assert (await env.mgr.start_run("demo", "A-05", tid))["state"] == "queued"
            for _ in range(3):  # further ticks: the queued run is the one, nothing is added
                with pytest.raises(RunError) as e:
                    await env.mgr.start_run("demo", "A-05", tid)
                assert e.value.code in ("AGENT_BUSY", "TASK_BUSY")
                await env.mgr._drain()
        assert not env.sdk.clients and len(env.mgr.queued()) == 1
        write(tmp_path / "data", "other: {push: {}}\n")
        await env.mgr._drain()
        await env.until(lambda: env.sdk.clients and env.run("A-05.1")["status"] != "running")

    run(go())
    assert len(env.sdk.clients) == 1 and not env.mgr.queued()
    env.close()


@pytest.mark.parametrize("broken", ["other: {push: oops}\n", "demo: [unclosed\n"], ids=["entry", "file"])
def test_a_start_that_is_asked_for_is_refused_at_once(tmp_path, repo, monkeypatch, broken):
    env = Env(tmp_path, repo, monkeypatch)
    tid = env.task()
    write(tmp_path / "data", broken)

    async def go():
        with stops.by_person():
            await env.mgr.start_run("demo", "A-05", tid)

    with pytest.raises(RunError) as e:
        run(go())

    assert e.value.status == 422 and "integrations.yaml" in e.value.message and not env.mgr.queued()
    env.close()


def test_a_lead_that_waits_is_started_once(tmp_path, build_api):
    client, _ = build_api()
    with client:
        flow = client.app.state.flow
        mgr = flow.get_mgr()
        write(client.app.state.runs.data_dir, "other: {push: oops}\n")

        lead = LeadAgent(flow.get_mgr, flow.db_path, flow.bus)

        async def go():  # no mark: a start nobody pressed for is moshpit's own
            return [await lead.ensure("demo") for _ in range(3)]

        got = client.portal.call(go)

    assert len({run_id for run_id, _ in got}) == 1 and len(mgr.queued()) == 1


def test_a_message_for_the_lead_waits_and_is_not_given_up(tmp_path, build_api):
    client, _ = build_api()
    with client:
        flow = client.app.state.flow
        mgr = flow.get_mgr()
        write(client.app.state.runs.data_dir, "other: {push: oops}\n")
        waits = []

        async def sleep(seconds):
            waits.append(seconds)
            if len(waits) == flow.max_tries + 2:
                write(client.app.state.runs.data_dir, "other: {push: {}}\n")

        mgr._sleep = sleep

        async def go():
            with stops.by_moshpit():
                return await flow._ask_lead("demo", "hello")

        assert client.portal.call(go) is False and len(waits) > flow.max_tries


def test_the_review_step_waits_for_the_key_and_counts_nothing(tmp_path, repo, monkeypatch):
    client, _ = make_api(tmp_path, repo, monkeypatch)
    with client:
        flow = client.app.state.flow
        write(tmp_path / "data", "other: {push: oops}\n")
        ran = []

        async def checks_run(pid, tid, auto=False):
            ran.append(flow.get_mgr().keys_problem())
            return {"passed": False}

        async def sleep(seconds):
            assert not ran
            write(tmp_path / "data", "other: {push: {}}\n")

        async def no_run_left(pid, tid):
            return False

        monkeypatch.setattr(flow, "run_checks", checks_run)
        monkeypatch.setattr(flow, "_run_left", no_run_left)
        flow.get_mgr()._sleep = sleep

        client.portal.call(flow._check_and_review, "demo", "T-1")

    assert ran == [None]


def test_a_merge_request_waits_for_the_key(tmp_path, build_api):
    client, _ = build_api()
    with client:
        flow = client.app.state.flow
        write(client.app.state.runs.data_dir, "other: {push: oops}\n")

        with pytest.raises(GateError) as e, flow.conn() as c:
            flow.request_merge(c, "demo", "T-1")
        waited = []

        async def sleep(seconds):
            waited.append(seconds)
            write(client.app.state.runs.data_dir, "other: {push: {}}\n")

        flow.get_mgr()._sleep = sleep
        client.portal.call(flow._wait_for_keys)

    assert e.value.code == "PUSH_KEYS_UNKNOWN" and e.value.code in MERGE_WAITS and waited


def test_no_hand_off_begins_while_a_key_is_unknown(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    write(tmp_path / "data", "other: {push: oops}\n")
    live = SimpleNamespace(project_id="demo", run_id="A-05.1", handoff_wanted=False)
    monkeypatch.setattr(env.mgr, "_live", lambda pid, run_id: live)

    assert run(env.mgr.handoff_now("demo", "A-05.1", lambda: "note")) is False and not live.handoff_wanted
    env.close()


def test_a_background_step_is_moshpits_own_and_a_persons_mark_wins():
    seen = []

    async def step():
        seen.append(stops.own())
        with stops.by_person():
            seen.append(stops.own())

    async def go():
        await stops.dated_task(step(), 0)

    run(go())
    assert seen == [True, False] and not stops.own()


def test_the_advisor_watch_starts_as_moshpit(build_api, monkeypatch):
    client, _ = build_api()
    with client:
        flow = client.app.state.flow
        flow.watch_debounce_s = 0
        seen = []

        async def check(pid):
            seen.append(stops.own())

        monkeypatch.setattr(flow, "advisor_check", check)
        client.portal.call(flow._check_later, "demo")

    assert seen == [True]


def test_the_automatic_merge_request_waits_for_the_key(build_api, monkeypatch):
    client, _ = build_api()
    with client:
        flow = client.app.state.flow
        data = client.app.state.runs.data_dir
        write(data, "other: {push: oops}\n")
        asked = []

        async def sleep(seconds):
            assert not asked
            write(data, "other: {push: {}}\n")

        flow.get_mgr()._sleep = sleep
        monkeypatch.setattr(flow, "request_merge", lambda c, pid, tid, **kw: asked.append(flow.get_mgr().keys_problem()))
        client.portal.call(flow._auto_merge_request, "demo", "T-1")

    assert asked == [None]


@pytest.mark.parametrize("breaks", ["before the checks", "during the checks"])
def test_a_merge_request_that_runs_the_checks_first_waits_for_the_key_at_each_step(build_api, monkeypatch, breaks):
    client, _ = build_api()
    with client:
        flow = client.app.state.flow
        data = client.app.state.runs.data_dir
        steps, waited = [], []

        def step(name):
            steps.append((name, flow.get_mgr().keys_problem()))

        def request(c, pid, tid, **kw):
            step("request")
            if len(steps) == 1:
                if breaks == "before the checks":
                    write(data, "other: {push: oops}\n")
                raise GateError(409, "CHECKS_REQUIRED", "the tests have not run on this commit")

        async def checks_run(pid, tid, auto=False):
            step("checks")
            if breaks == "during the checks":
                write(data, "other: {push: oops}\n")
            return {"passed": True}

        async def sleep(seconds):
            waited.append(seconds)
            write(data, "other: {push: {}}\n")

        async def no_run_left(pid, tid):
            return False

        flow.get_mgr()._sleep = sleep
        monkeypatch.setattr(flow, "request_merge", request)
        monkeypatch.setattr(flow, "_unchecked", lambda c, pid, tid: True)
        monkeypatch.setattr(flow, "run_checks", checks_run)
        monkeypatch.setattr(flow, "_run_left", no_run_left)
        client.portal.call(flow._auto_merge_request, "demo", "T-1")

    assert steps == [("request", None), ("checks", None), ("request", None)] and len(waited) == 1


def test_a_background_dispatch_pass_queues_what_it_cannot_start_yet(ready3):  # noqa: F811
    f = ready3
    mgr = f.c.app.state.runs
    write(mgr.data_dir, "other: {push: oops}\n")

    out = f.c.portal.call(f.c.app.state.flow.dispatcher.run_pass, "demo")

    assert out["started"] and mgr.queued("demo") and not [w for w in out["waiting"] if "start refused" in w["reason"]]


def test_the_scenario_writer_of_a_background_pass_waits_and_is_not_given_up(acc):  # noqa: F811
    f = acc
    mgr, flow = f.c.app.state.runs, f.c.app.state.flow

    async def nothing(c, text, tools):
        pass

    f.script.on["po-agent"] = nothing
    f.plan_and_approve_specs()
    rid = f.until(lambda: po_run_ids(f), "po run")[0]
    f.until(lambda: ("demo", rid) not in mgr.live or not mgr.live["demo", rid].turn_active, "idle")

    async def end():
        if live := mgr.live.get(("demo", rid)):  # moshpit may have stopped the idle run already
            await mgr.adapter.stop(live.handle, "completed")

    f.c.portal.call(end)
    f.until(lambda: ("demo", rid) not in mgr.live and not flow.background, "quiet")
    flow._po_restarts.clear()
    write(mgr.data_dir, "other: {push: oops}\n")

    for _ in range(4):
        f.c.portal.call(flow.dispatcher.run_pass, "demo")

    assert not f.sql("SELECT 1 FROM audit_event WHERE action = 'scenarios not started'") and mgr.queued("demo")


def test_the_architect_after_a_saved_design_waits_also_when_a_person_started_the_designer(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(f.repo)}), 201)
        f.sign_discovery()
        mgr = client.app.state.runs

        async def draws(c, text, tools):
            write(mgr.data_dir, "other: {push: oops}\n")
            await tools.design_write("home", MOCKUP, "Home")

        f.script.on["designer"] = draws
        f.ok(f.post("/design/start"), 201)

        f.until(lambda: mgr.queued("demo"), "the architect's start waits")


def test_a_hand_off_wished_for_before_the_key_broke_keeps_no_message_back(env):  # noqa: F811
    crew = Crew(env)

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        lv = env.mgr.live[("demo", "A-01.1")]
        lv.turn_active = True
        told = []

        async def on_switch(new_id, error):
            told.append((new_id, error))

        assert await env.mgr.handoff_now("demo", "A-01.1", lambda: "note", on_switch)
        await env.mgr.send_message("demo", "A-01.1", "please look at X")
        write(env.mgr.data_dir, "other: {push: oops}\n")
        await env.mgr._on_turn_end(lv, {})
        await env.until(lambda: not lv.outbox)
        assert not lv.handoff_wanted and lv.note_builder is None and env.mgr.lead_runs("demo") == [("demo", "A-01.1")]
        assert not told  # no failed hand-off is recorded, so the next check asks for it again
        await env.mgr.stop_all()

    asyncio.run(go())



def test_a_message_for_the_lead_that_is_no_longer_due_after_the_wait_is_not_sent(build_api):
    client, _ = build_api()
    with client:
        flow = client.app.state.flow
        data = client.app.state.runs.data_dir
        write(data, "other: {push: oops}\n")
        wanted = [True]

        async def sleep(seconds):
            wanted[0] = False
            write(data, "other: {push: {}}\n")

        flow.get_mgr()._sleep = sleep

        async def go():
            return await flow._ask_lead("demo", "hello", due=lambda: wanted[0])

        assert client.portal.call(go) is False and not flow.get_mgr().lead_runs("demo")


def test_a_hand_off_that_is_being_made_is_left_alone_when_the_key_breaks(env):  # noqa: F811
    crew = Crew(env)

    async def go():
        lead = la(env, clock=lead_clock(env))
        await lead.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        await env.until(lambda: not env.mgr.live[("demo", "A-01.1")].turn_active)
        lv = env.mgr.live[("demo", "A-01.1")]
        lv.handoff_wanted, lv.note_builder = True, lambda: "note"
        env.mgr.switching["demo"] = "A-01.1"
        write(env.mgr.data_dir, "other: {push: oops}\n")
        await env.mgr._on_turn_end(lv, {})
        assert lv.handoff_wanted and lv.note_builder is not None
        env.mgr.switching.pop("demo")
        await env.mgr.stop_all()

    asyncio.run(go())


@pytest.mark.parametrize("data_dir", [None, ""])
def test_without_a_data_folder_there_is_no_key(data_dir, tmp_path, monkeypatch):
    write(tmp_path, "other: {push: oops}\n")
    monkeypatch.chdir(tmp_path)  # an empty name must not read the file of the folder moshpit was started in

    assert config.push_keys(data_dir) == []


def test_a_bad_value_is_named_and_not_a_section_before_it_whose_key_cannot_be_built(tmp_path):
    write(tmp_path, "demo:\n  ? !unknown {}\n  : 1\nsince: 2026-13-99\n")

    with pytest.raises(config.ConfigError, match=r"integrations\.yaml: since is not a valid value"):
        config.project_strict(tmp_path, "demo")


def test_any_other_error_while_the_hand_off_settings_are_read_is_named_by_its_kind_only(tmp_path, monkeypatch):
    write(tmp_path, "demo: {}\n")

    def broken(path, **kw):
        raise RuntimeError("secret text")

    monkeypatch.setattr(handoff, "read_text_safe", broken)

    with pytest.raises(config.ConfigError) as e:
        handoff.read_config(tmp_path, "demo")
    assert str(e.value) == "integrations.yaml cannot be read: RuntimeError"
