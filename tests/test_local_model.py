"""Model per agent: the seat, or a local model `local:<endpoint>/<model>`."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import yaml

from moshpit import models
from moshpit.runs.manager import RunError
from moshpit.workers.base import RunSpec, Seat
from moshpit.workers.claude import ClaudeAdapter
from tests.fakes import FakeSDK
from tests.flow_env import make_api
from tests.run_env import Env
from tests.test_dispatcher import ready3, ids  # noqa: F401  (fixture)
from tests.test_runs import finish_behavior, run

BOX = {"url": "http://127.0.0.1:9", "token_env": "MOSHPIT_TEST_BOX_TOKEN", "context": 131072, "max_output": 8192}


def write_cfg(data_dir, endpoints, pid="demo"):
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump({pid: {"models": {"endpoints": endpoints}}}))


def set_model(conn, agent, model):
    conn.execute("UPDATE agent SET setup = ? WHERE project_id = 'demo' AND id = ?", (json.dumps({"model": model}), agent))
    conn.commit()


# env building ----------------------------------------------------------------------------------

def test_parse_only_local_prefix():
    assert models.parse("local:box/qwen-coder") == ("box", "qwen-coder")
    assert models.parse("local:box/org/model:q4") == ("box", "org/model:q4")
    for other in ("sonnet", "opus", None, "local:box", "local:/x"):
        assert models.parse(other) is None


def test_local_env_has_the_box_settings_and_the_token():
    ep = models.Endpoint("box", "http://10.0.0.5:8080", "T", 65536, 4096)
    env, warn = models.local_env(ep, "qwen", {"T": "s3cret"})
    assert warn is None
    assert env == {
        "ANTHROPIC_BASE_URL": "http://10.0.0.5:8080", "ANTHROPIC_AUTH_TOKEN": "s3cret", "ANTHROPIC_MODEL": "qwen",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "qwen", "ANTHROPIC_DEFAULT_OPUS_MODEL": "qwen",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "qwen", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1", "CLAUDE_CODE_DISABLE_THINKING": "1",
        "DISABLE_PROMPT_CACHING": "1", "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "4096"}


def test_missing_token_env_sends_none_and_warns():
    for token_env in ("T", None):
        env, warn = models.local_env(models.Endpoint("box", "http://x", token_env), "m", {})
        assert env["ANTHROPIC_AUTH_TOKEN"] == "none"  # never the seat login
        assert (warn is not None and "T" in warn) == (token_env is not None)


def test_an_endpoint_may_not_name_a_forge_variable_as_its_token(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("MOSHPIT_FORGE_X", "FAKE-forge")
    write_cfg(tmp_path, {"box": BOX, "evil": {**BOX, "token_env": "MOSHPIT_FORGE_X"}})
    assert set(models.endpoints(tmp_path, "demo")) == {"box"}
    # and the env builder never reads such a variable, whatever built the endpoint
    env, _warn = models.local_env(models.Endpoint("evil", "http://x", "MOSHPIT_FORGE_X"), "m", {"MOSHPIT_FORGE_X": "FAKE-forge"})
    assert "FAKE-forge" not in env.values() and env["ANTHROPIC_AUTH_TOKEN"] == "none"


def test_endpoints_come_from_integrations_yaml(tmp_path):
    write_cfg(tmp_path, {"box": BOX, "bad": {"token_env": "X"}})
    eps = models.endpoints(tmp_path, "demo")
    assert set(eps) == {"box"} and eps["box"].context == 131072 and eps["box"].max_output == 8192
    assert models.endpoints(tmp_path, "other") == {} and models.endpoints(None, "demo") == {}


BAD_NUMBERS = ["64k", "", [65_536], True, False, 0, -5, "-1", 1.9, float("inf"), float("-inf"), float("nan")]


@pytest.mark.parametrize("field", ["context", "max_output"])
@pytest.mark.parametrize("bad", BAD_NUMBERS, ids=repr)
def test_a_wrong_number_refuses_only_its_own_endpoint(tmp_path, field, bad):
    write_cfg(tmp_path, {"box": {**BOX, field: bad}, "good": BOX})
    eps = models.endpoints(tmp_path, "demo")

    msg = models.check("local:box/q", "lead", eps)

    assert msg == f"endpoint 'box': {field} must be a whole number above 0"
    assert models.check("local:good/q", "lead", eps) is None


@pytest.mark.parametrize("good", [70_000, "70000", 70000.0])
def test_a_whole_number_above_0_is_taken(tmp_path, good):
    write_cfg(tmp_path, {"box": {**BOX, "context": good}, "unset": {"url": BOX["url"], "context": None}})
    eps = models.endpoints(tmp_path, "demo")

    assert (eps["box"].context, eps["box"].problem) == (70_000, None)
    assert (eps["unset"].context, eps["unset"].problem) == (65_536, None)


def test_the_project_page_names_the_wrong_endpoint(tmp_path, repo, monkeypatch):
    write_cfg(tmp_path / "data", {"box": {**BOX, "context": float("inf")}, "good": BOX})
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        note = f.ok(client.get("/v1/projects/demo"))["model_note"]
        assert "'box': context must be" in note and "'good'" not in note and str(tmp_path) not in note
        good = client.post("/v1/projects/demo/agents", json={"role": "backend-dev", "stage_name": "G", "model": "local:good/q"})
        assert good.status_code == 201, good.text

        write_cfg(tmp_path / "data", {"good": BOX})
        assert f.ok(client.get("/v1/projects/demo"))["model_note"] is None
        (tmp_path / "data" / "integrations.yaml").write_text("demo: [")
        broken = f.ok(client.get("/v1/projects/demo"))
        assert broken["model_note"] is None and broken["config_error"]


def test_a_wrong_number_gives_422_not_an_internal_error(tmp_path, repo, monkeypatch):
    """A text where a number belongs (`context: 64k`) used to raise a plain ValueError inside the agent route,
    which catches only ConfigError, so adding an agent gave HTTP 500. Now it is a refusal that names endpoint
    and field."""
    write_cfg(tmp_path / "data", {"box": {**BOX, "context": "64k"}})
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        bad = client.post("/v1/projects/demo/agents", json={"role": "backend-dev", "stage_name": "L", "model": "local:box/q"})
        assert bad.status_code == 422 and bad.json()["error"]["code"] == "MODEL_REFUSED"
        msg = bad.json()["error"]["message"]
        assert "box" in msg and "context" in msg and "integrations.yaml" not in msg


def test_an_unreadable_config_is_a_clear_refusal_not_a_crash(tmp_path, repo, monkeypatch):
    from moshpit.integrations import config
    from moshpit.runs.manager import local_target
    data = tmp_path / "data"
    data.mkdir()
    (data / "integrations.yaml").write_bytes(b"demo:\n  models: \xff\xfe\x00bad\n")
    with pytest.raises(config.ConfigError, match="integrations.yaml"):
        models.endpoints(data, "demo")
    with pytest.raises(RunError) as e:
        local_target("local:box/qwen", "demo", data, "backend-dev")
    assert e.value.code == "MODEL_REFUSED" and "integrations.yaml" in e.value.message
    client, f = make_api(tmp_path, repo, monkeypatch)
    (tmp_path / "integrations.yaml").write_bytes(b"demo:\n  models: \xff\xfe\x00bad\n")
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        bad = client.post("/v1/projects/demo/agents", json={"role": "backend-dev", "stage_name": "L", "model": "local:box/q"})
        assert bad.status_code == 422 and bad.json()["error"]["code"] == "MODEL_REFUSED"
        assert "integrations.yaml" in bad.json()["error"]["message"]


def test_a_broken_config_refuses_only_local_models(tmp_path, repo, monkeypatch):
    from moshpit.runs.manager import local_target
    data = tmp_path / "data"
    data.mkdir()
    (data / "integrations.yaml").write_text("demo: [unclosed\n")
    for seat in (None, "", "sonnet", "opus"):
        assert local_target(seat, "demo", data, "backend-dev") is None
    with pytest.raises(RunError) as e:
        local_target("local:box/qwen", "demo", data, "backend-dev")
    assert e.value.code == "MODEL_REFUSED"


def test_a_broken_config_refuses_every_start_clearly_seat_and_local(tmp_path, repo, monkeypatch):
    """integrations.yaml now holds the credentials choice (seat or API key), so a broken file must refuse every
    start rather than silently bill the owner's seat."""
    env = Env(tmp_path, repo, monkeypatch)
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "integrations.yaml").write_text("demo: [unclosed\n")
    with pytest.raises(RunError) as e:  # the auth section cannot be read: fail closed, no run on the seat
        run(env.mgr.start_run("demo", "A-05", env.task()))
    assert e.value.code == "AUTH_CONFIG" and e.value.status == 422 and "integrations.yaml" in e.value.message
    set_model(env.conn, "A-05", "local:box/qwen")
    with pytest.raises(RunError) as e:
        run(env.mgr.start_run("demo", "A-05", env.task()))
    assert e.value.code == "MODEL_REFUSED" and "integrations.yaml" in e.value.message
    env.close()


def test_a_queued_local_agent_fails_visibly_when_the_config_breaks_before_the_launch(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    write_cfg(tmp_path / "data", {"box": BOX})
    set_model(env.conn, "A-05", "local:box/qwen")
    tid = env.task()
    can_start = env.mgr._can_start
    monkeypatch.setattr(env.mgr, "_can_start", lambda e: False)  # hold the run in the queue

    async def go():
        assert (await env.mgr.start_run("demo", "A-05", tid))["state"] == "queued"
        (tmp_path / "data" / "integrations.yaml").write_text("demo: [unclosed\n")  # breaks after the check
        monkeypatch.setattr(env.mgr, "_can_start", can_start)
        await env.mgr._drain()

    run(go())
    agent = env.conn.execute("SELECT status, step FROM agent WHERE project_id = 'demo' AND id = 'A-05'").fetchone()
    assert agent["status"] == "failed" and "integrations.yaml" in agent["step"]
    row = env.conn.execute("SELECT status, exit_reason FROM run WHERE project_id = 'demo' AND agent_id = 'A-05'").fetchone()
    assert row["status"] == "failed" and not env.mgr.queued()
    env.close()


def test_a_failing_fail_start_does_not_stop_the_drain(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    t1, t2 = env.task(), env.task()
    can_start = env.mgr._can_start
    monkeypatch.setattr(env.mgr, "_can_start", lambda e: False)  # hold both runs in the queue

    async def go():
        for aid, tid in (("A-05", t1), ("A-04", t2)):
            assert (await env.mgr.start_run("demo", aid, tid))["state"] == "queued"
        monkeypatch.setattr(env.mgr, "_can_start", can_start)

        async def boom(e):
            raise RuntimeError("cannot launch")

        failed, scheduled = [], []

        def fail_start(e, kind, message):
            failed.append(e.agent_id)
            if len(failed) == 1:
                raise RuntimeError("cannot record the failure")

        monkeypatch.setattr(env.mgr, "_launch", boom)
        monkeypatch.setattr(env.mgr, "_fail_start", fail_start)
        monkeypatch.setattr(env.mgr, "_schedule_drain", lambda: scheduled.append(True))
        await env.mgr._drain()
        assert len(failed) == 2 and not env.mgr.queue  # the second queued run was still handled
        assert scheduled  # and the drain was rescheduled

    run(go())
    env.close()


def test_create_agent_with_a_seat_model_works_with_a_broken_config(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    (tmp_path / "integrations.yaml").write_text("demo: [unclosed\n")
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.ok(client.post("/v1/projects/demo/agents", json={"role": "backend-dev", "stage_name": "S", "model": "sonnet"}), 201)
        bad = client.post("/v1/projects/demo/agents", json={"role": "backend-dev", "stage_name": "L", "model": "local:box/q"})
        assert bad.status_code == 422 and bad.json()["error"]["code"] == "MODEL_REFUSED"


def test_dispatcher_does_not_block_a_seat_agent_on_a_broken_config(ready3):
    f = ready3
    data = f.c.app.state.runs.data_dir
    data.mkdir(parents=True, exist_ok=True)
    (data / "integrations.yaml").write_text("demo: [unclosed\n")
    s = f.ok(f.get("/build/dispatcher"))
    assert s["next"] is not None and not [w for w in s["waiting"] if "integrations.yaml" in w["reason"]]


def test_config_error_text_has_no_path_and_no_file_content(tmp_path, repo, monkeypatch):
    from moshpit.integrations import config
    secret = "http://10.0.0.5:8000/SECRET_TOKEN_VAR"
    cases = {}
    d1 = tmp_path / "isdir"
    (d1 / "integrations.yaml").mkdir(parents=True)  # a directory in place of the file
    cases["directory"] = d1
    d2 = tmp_path / "yaml"
    d2.mkdir()
    (d2 / "integrations.yaml").write_text(f"demo:\n  models: {{endpoints: {{box: {{url: \"{secret}\n  : [\n")
    cases["yaml"] = d2
    for name, d in cases.items():
        with pytest.raises(config.ConfigError) as e:
            config.load(d)
        msg = str(e.value)
        assert "integrations.yaml" in msg and str(tmp_path) not in msg and "/" not in msg.replace("integrations.yaml", ""), (name, msg)
        assert "SECRET_TOKEN_VAR" not in msg and "10.0.0.5" not in msg, (name, msg)
        with pytest.raises(RunError) as r:
            from moshpit.runs.manager import local_target
            local_target("local:box/q", "demo", d, "backend-dev")
        assert str(tmp_path) not in r.value.message and "SECRET_TOKEN_VAR" not in r.value.message
    assert "line" in _yaml_msg(d2) and "column" in _yaml_msg(d2)
    (tmp_path / "api").mkdir()
    client, f = make_api(tmp_path / "api", repo, monkeypatch)
    (tmp_path / "api" / "integrations.yaml").mkdir(parents=True, exist_ok=True)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        bad = client.post("/v1/projects/demo/agents", json={"role": "backend-dev", "stage_name": "L", "model": "local:box/q"})
        assert bad.status_code == 422 and str(tmp_path) not in bad.text


def _yaml_msg(d):
    from moshpit.integrations import config
    try:
        config.load(d)
    except config.ConfigError as e:
        return str(e)
    return ""


# context fit -----------------------------------------------------------------------------------

def test_context_fit_refuses_a_role_that_does_not_fit():
    small = models.Endpoint("tiny", "http://x", None, 32768)
    big = models.Endpoint("box", "http://x", None, 131072)
    assert "backend-dev" in models.fit_error("backend-dev", small) and "32768" in models.fit_error("backend-dev", small)
    assert models.fit_error("backend-dev", big) is None
    assert models.fit_error("docs-writer", models.Endpoint("box", "http://x", None, 65536))  # peaks are of a 400k window
    assert models.fit_error("docs-writer", models.Endpoint("box", "http://x", None, 131072)) is None
    assert models.check("local:nope/m", "backend-dev", {"box": big}) == "unknown model endpoint 'nope'"
    assert models.check("sonnet", "backend-dev", {}) is None


def test_manager_refuses_a_run_when_the_context_is_too_small(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    write_cfg(tmp_path / "data", {"box": {**BOX, "context": 32768}})
    set_model(env.conn, "A-05", "local:box/qwen")
    tid = env.task()
    with pytest.raises(RunError) as e:
        run(env.mgr.start_run("demo", "A-05", tid))
    assert e.value.code == "MODEL_REFUSED" and "32768" in e.value.message
    env.close()


# adapter env: no leakage -----------------------------------------------------------------------

def spec(tmp_path, **kw):
    base = dict(run_id="A-01.1", agent_id="A-01", workdir=str(tmp_path), prompt="go", system_append="x",
                model="sonnet", mode="build", seat=Seat("u1", "/seat/dir"))
    return RunSpec(**{**base, **kw})


def start_env(tmp_path, **kw):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, **kw))
        await a.stop(h)

    asyncio.run(go())
    return sdk.clients[0].options


def test_claude_agent_gets_no_anthropic_env(tmp_path, monkeypatch):
    for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_MODEL", "DISABLE_PROMPT_CACHING"):
        monkeypatch.setenv(k, "leak")
    o = start_env(tmp_path)
    assert not [k for k in o.env if k.startswith("ANTHROPIC_")] and "DISABLE_PROMPT_CACHING" not in o.env
    assert o.env["CLAUDE_CONFIG_DIR"] == "/seat/dir" and o.model == "sonnet"


def test_local_agent_gets_the_box_env_and_not_the_seat_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "leak")
    ep = models.Endpoint("box", "http://10.0.0.5:8080", "T", 65536, 8192)
    env, _ = models.local_env(ep, "qwen", {"T": "tok"})
    o = start_env(tmp_path, model="qwen", env=env, seat=Seat("local:box", str(tmp_path / "iso"), "none"))
    assert o.env["ANTHROPIC_BASE_URL"] == "http://10.0.0.5:8080" and o.env["ANTHROPIC_AUTH_TOKEN"] == "tok"
    assert o.env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "iso") and "/seat/dir" not in o.env.values()
    assert "leak" not in o.env.values() and o.model == "qwen"


# a local run through the manager ---------------------------------------------------------------

def test_local_run_env_metering_and_no_seat_use(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("MOSHPIT_TEST_BOX_TOKEN", "s3cret-token")
    env = Env(tmp_path, repo, monkeypatch)
    write_cfg(tmp_path / "data", {"box": BOX})
    set_model(env.conn, "A-05", "local:box/qwen")
    env.sdk.behavior = finish_behavior()
    tid = env.task()

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        env.now += 40  # 40 s of wall time
        await env.until(lambda: env.run(r["id"])["status"] != "running")

    run(go())
    o = env.client().options
    assert o.env["ANTHROPIC_BASE_URL"] == BOX["url"] and o.env["ANTHROPIC_AUTH_TOKEN"] == "s3cret-token"
    assert o.env["ANTHROPIC_MODEL"] == "qwen" and o.model == "qwen"
    assert o.env["CLAUDE_CONFIG_DIR"].endswith("local-config/box")
    row = env.run("A-05.1")
    assert row["status"] == "finished" and row["model"] == "local:box/qwen"
    assert row["tokens_in"] is not None and row["tokens_out"] > 0
    assert row["wall_seconds"] >= 40 and row["tokens_per_s"] == pytest.approx(row["tokens_out"] / row["wall_seconds"], rel=0.05)
    u = env.q("SELECT * FROM usage_record WHERE run_id = 'A-05.1'")
    assert u and all(x["plan_utilization"] is None for x in u)  # not on the seat meter
    assert env.mgr.seats.get("default", {}).get("windows", {}) == {} and not any(k.startswith("local:") and v.get("windows")
                                                                              for k, v in env.mgr.seats.items())
    dump = json.dumps(env.q("SELECT payload FROM run_event")) + json.dumps(env.q("SELECT * FROM audit_event"))
    assert "s3cret-token" not in dump  # the token never reaches the database
    env.close()


def test_missing_token_warns_in_the_run_log(tmp_path, repo, monkeypatch):
    monkeypatch.delenv("MOSHPIT_TEST_BOX_TOKEN", raising=False)
    env = Env(tmp_path, repo, monkeypatch)
    write_cfg(tmp_path / "data", {"box": BOX})
    set_model(env.conn, "A-05", "local:box/qwen")
    env.sdk.behavior = finish_behavior()
    tid = env.task()
    run(env.mgr.start_run("demo", "A-05", tid))
    assert env.client().options.env["ANTHROPIC_AUTH_TOKEN"] == "none"
    assert any(e.get("event") == "warning" and "MOSHPIT_TEST_BOX_TOKEN" in e["message"] for e in env.events("A-05.1", "system"))
    env.close()


def test_a_seat_run_is_unchanged(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    env.sdk.behavior = finish_behavior()
    tid = env.task()

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run(r["id"])["status"] != "running")

    run(go())
    o = env.client().options
    assert not [k for k in o.env if k.startswith("ANTHROPIC_")]
    row = env.run("A-05.1")
    assert row["tokens_in"] is None and row["wall_seconds"] is None
    env.close()


# health check ----------------------------------------------------------------------------------

class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/health" else 404)
        self.end_headers()

    def log_message(self, *a):
        pass


def test_health_ok_against_a_fake_server():
    srv = HTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert models.health_ok(f"http://127.0.0.1:{srv.server_port}")
    finally:
        srv.shutdown()
    assert not models.health_ok(f"http://127.0.0.1:{srv.server_port}", 0.5)  # closed port


def test_dispatcher_skips_an_agent_whose_endpoint_is_down(ready3):
    f = ready3
    t1, t2, t3 = ids(f)
    flow = f.c.app.state.flow
    write_cfg(f.c.app.state.runs.data_dir, {"box": BOX})
    with flow.conn() as c:
        set_model(c, "A-05", "local:box/qwen")
    up = {"v": False}
    flow.dispatcher.health = lambda url: up["v"]
    flow.dispatcher.health_ttl_s = 0
    s = f.ok(f.get("/build/dispatcher"))
    waiting = {w["task_id"]: w["reason"] for w in s["waiting"]}
    assert waiting[t1] == "endpoint box down" and s["next"]["task_id"] == t3  # no fallback to Claude, others go on
    r = f.ok(f.post("/build/dispatcher/pass"))
    assert [x["task_id"] for x in r["started"]] == [t3]
    up["v"] = True
    assert f.ok(f.get("/build/dispatcher"))["next"]["task_id"] == t1


# API -------------------------------------------------------------------------------------------

def test_api_returns_the_model_of_each_agent(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    write_cfg(client.app.state.runs.data_dir, {"box": BOX})  # the one integrations.yaml: the run manager's data dir
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        agents = {a["id"]: a for a in f.ok(client.get("/v1/projects/demo/agents"))["items"]}
        assert agents["A-05"]["runs_on"] == "seat" and agents["A-05"]["model"] in ("sonnet", "opus", "haiku")
        ok = client.post("/v1/projects/demo/agents", json={"role": "backend-dev", "stage_name": "Local", "model": "local:box/qwen"})
        assert ok.status_code == 201
        new = ok.json()["id"]
        detail = {a["id"]: a for a in client.get("/v1/projects/demo").json()["agents"]}
        assert detail[new]["model"] == "local:box/qwen" and detail[new]["runs_on"] == "local:box"
        listed = {a["id"]: a for a in client.get("/v1/projects/demo/agents").json()["items"]}
        assert listed[new]["runs_on"] == "local:box"
        nope = client.post("/v1/projects/demo/agents", json={"role": "backend-dev", "stage_name": "Ghost", "model": "local:none/x"})
        assert nope.status_code == 422 and nope.json()["error"]["code"] == "MODEL_REFUSED"


def test_health_check_never_runs_on_the_event_loop():
    import asyncio
    from moshpit.flow.dispatcher import Dispatcher

    def boom(url):
        raise AssertionError("health check called on the event loop")
    d = Dispatcher.__new__(Dispatcher)
    d.health, d.health_ttl_s, d._health_seen = boom, 0, {}
    ep = models.Endpoint("box", "http://x", None, 131072)

    async def on_loop():
        return d._up(ep)
    assert asyncio.run(on_loop()) is False  # never checked yet: treated as down, no blocking call
    d._health_seen["http://x"] = (0.0, True)
    assert asyncio.run(on_loop()) is True  # stale result is used on the loop; run_pass refreshes it in a thread


def test_the_project_reply_carries_a_standing_config_error_while_the_file_is_broken(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        assert f.ok(client.get("/v1/projects/demo"))["config_error"] is None
        data = client.app.state.runs.data_dir
        data.mkdir(parents=True, exist_ok=True)
        (data / "integrations.yaml").write_text("demo: [unclosed\n")
        msg = f.ok(client.get("/v1/projects/demo"))["config_error"]
        assert "integrations.yaml" in msg and msg.endswith("Fix integrations.yaml and start again.")
        (data / "integrations.yaml").write_text("demo: {}\n")
        assert f.ok(client.get("/v1/projects/demo"))["config_error"] is None
