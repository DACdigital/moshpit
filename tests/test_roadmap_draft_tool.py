"""The architect's roadmap draft tool: who may call it, what it stores, what the page then serves."""

import asyncio
import json
import threading

import pytest

from moshpit.flow import roadmap_draft as rd
from tests.flow_env import make_api
from tests.test_roadmap_draft_format import BAD, SAMPLE_ROADMAP, good

FILE = ".moshpit/discovery/roadmap-draft.yaml"


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f


def as_role(f, role: str, fn):
    """Run `fn(tools)` once in a scripted turn of `role`; returns (result, error)."""
    out: dict = {}

    async def script(client, text, tools):
        if "done" in out:
            return
        try:
            out["result"] = await fn(tools)
        except Exception as e:
            out["error"] = e
        out["done"] = True

    async def idle(client, text, tools):
        await asyncio.sleep(0)

    f.script.on["analyst"] = f.script.on["architect"] = idle
    f.script.on[role] = script
    f.ok(f.post("/discovery/messages", {"text": "go", "to": role}), 202)
    f.until(lambda: "done" in out, "tool call")
    return out.get("result"), out.get("error")


def stored(f) -> bytes | None:
    p = f.repo / FILE
    return p.read_bytes() if p.exists() else None


def tracked(f) -> bool:
    import subprocess
    return bool(subprocess.run(["git", "ls-files", FILE], cwd=f.repo, capture_output=True, text=True).stdout.strip())


def test_the_architect_writes_a_draft_and_the_page_serves_it(flow):
    f = flow
    result, error = as_role(f, "architect", lambda tools: tools.roadmap_draft_write(SAMPLE_ROADMAP))
    assert error is None and json.loads(result) == {"saved": True, "problems": []}
    view = f.get("/roadmap/view").json()
    assert view["draft_structured"] == rd.validate(SAMPLE_ROADMAP)[0]
    assert [p["id"] for p in view["draft_structured"]["phases"]] == ["P0", "P1", "P2", "P3"]
    assert stored(flow) is not None and tracked(flow)  # committed, like the estimate


def test_the_analyst_cannot_write_the_draft(flow):
    f = flow
    _, error = as_role(f, "analyst", lambda tools: tools.roadmap_draft_write(SAMPLE_ROADMAP))
    assert isinstance(error, PermissionError) and "architect" in str(error)
    assert stored(f) is None and f.get("/roadmap/view").json()["draft_structured"] is None


def test_every_refusal_class_returns_its_problem_and_keeps_the_old_file(flow):
    f = flow
    assert json.loads(as_role(f, "architect", lambda tools: tools.roadmap_draft_write(good()))[0])["saved"] is True
    before = stored(f)

    async def all_bad(tools):
        return {name: json.loads(await tools.roadmap_draft_write(obj)) for name, (obj, _) in BAD.items()}

    results, error = as_role(f, "architect", all_bad)
    assert error is None
    for name, (_, expected) in BAD.items():
        assert results[name]["saved"] is False, name
        assert [(p["path"], p["message"]) for p in results[name]["problems"]] == expected, name
    assert stored(f) == before


def deep(n: int):
    """A list nested n deep, built in a loop (json.loads itself stops far earlier)."""
    out: list = []
    for _ in range(n):
        out = [out]
    return out


ODD_JSON = {
    "a list 20000 deep": {"phases": deep(20_000)},
    "a phase with a list 20000 deep": {"phases": [{"id": "A", "name": "n", "exit_check": deep(20_000)}]},
    "float size": {"phases": [{"id": "A", "name": "n", "exit_check": "c", "items": [{"id": "i", "title": "t", "size": 1.5}]}]},
    "nested lists": {"phases": [[[[["x"]]]]]},
    "deeply nested lists": {"phases": json.loads("[" * 900 + "]" * 900)},
    "10k phases": {"phases": [{"id": "A", "name": "n", "exit_check": "c"}] * 10_000},
    "10k items": {"phases": [{"id": "A", "name": "n", "exit_check": "c",
                              "items": [{"id": "i", "title": "t", "size": "S"}] * 10_000}]},
    "10k after": {"phases": [{"id": "A", "name": "n", "exit_check": "c", "after": ["A"] * 10_000}]},
    "huge strings": {"phases": [{"id": "A" * 5_000_000, "name": "n" * 5_000_000, "exit_check": "c" * 5_000_000,
                                 "goal": "g\n" * 1_000_000}]},
    "huge key": {"phases": [{"id": "A", "name": "n", "exit_check": "c", "k" * 5_000_000: 1}]},
    "a string": "phases",
    "null": None,
    "a number": 7,
    "a list": [1, 2],
    "null phases": {"phases": None},
    "booleans": {"phases": [{"id": True, "name": False, "exit_check": None}]},
}


def test_odd_json_gives_problems_and_never_raises(flow):
    f = flow
    assert json.loads(as_role(f, "architect", lambda tools: tools.roadmap_draft_write(good()))[0])["saved"] is True
    before = stored(f)

    async def all_odd(tools):
        out = {name: json.loads(await tools.roadmap_draft_write(obj)) for name, obj in ODD_JSON.items()}
        out["missing"] = json.loads(await tools.roadmap_draft_write(None))
        return out

    results, error = as_role(f, "architect", all_odd)
    assert error is None
    for name, r in results.items():
        assert r["saved"] is False and r["problems"] and len(r["problems"]) <= 51, name
    assert stored(f) == before


def test_the_caps_are_checked_before_the_draft_is_walked(flow):
    # 10,000 phases are refused by the count alone: one problem, not 10,000 item checks.
    result, _ = as_role(flow, "architect", lambda tools: tools.roadmap_draft_write(ODD_JSON["10k phases"]))
    assert [(p["path"], p["message"]) for p in json.loads(result)["problems"]] == [("phases", "needs 1 to 8 phases")]


def test_the_stored_text_has_paths_scrubbed(flow, monkeypatch):
    f = flow
    home = "/home/scrub-test-user"  # the scrub reads HOME at call time: set it, do not depend on the machine
    monkeypatch.setenv("HOME", home)
    draft = good()
    draft["phases"][0]["exit_check"] = f"Works in {home}/secret/place"
    result, _ = as_role(f, "architect", lambda tools: tools.roadmap_draft_write(draft))
    assert json.loads(result)["saved"] is True
    assert home not in (stored(f) or b"").decode() and home not in json.dumps(f.get("/roadmap/view").json())


def test_the_structured_draft_is_not_needed_to_mark_the_document_ready(flow):
    # Decision: discovery_ready asks for the required sections only. The scripted architect marks ready without one.
    from tests.flow_env import ARCH, ESTIMATE

    async def ready(tools):
        for k, v in ARCH.items():
            await tools.architecture_update(k, v, True)
        await tools.estimate_write(ESTIMATE)
        return await tools.discovery_ready("done without a structured draft")

    result, error = as_role(flow, "architect", ready)
    assert error is None and result.startswith("ok.") and stored(flow) is None


def test_two_writers_never_leave_a_torn_file_and_the_last_complete_write_wins(tmp_path):
    project = {"id": "p", "repo_path": str(tmp_path)}
    drafts = [{"phases": [{"id": f"W{w}", "name": f"writer {w}", "exit_check": "c" * 250}]} for w in range(6)]
    bad_reads: list = []
    stop = threading.Event()

    def writer(d):
        for _ in range(25):
            assert rd.write(project, d) == []

    def reader():
        while not stop.is_set():
            p = tmp_path / FILE
            if p.exists():
                got = rd.read(project)
                if got is None or got["phases"][0]["id"] not in {f"W{w}" for w in range(6)}:
                    bad_reads.append(got)

    r = threading.Thread(target=reader)
    ws = [threading.Thread(target=writer, args=(d,)) for d in drafts]
    r.start()
    [w.start() for w in ws]
    [w.join() for w in ws]
    stop.set()
    r.join()
    assert bad_reads == []
    assert rd.read(project) in [rd.validate(d)[0] for d in drafts]
