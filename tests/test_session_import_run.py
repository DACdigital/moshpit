"""POST /discovery/sessions/import: one note per picked session, written by a run whose only tool is done. The session
store is a temporary folder, and all content is invented."""

import asyncio
import json
import logging
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from claude_agent_sdk import ResultMessage

from moshpit.flow.gitio import REPO_LOCK
from moshpit.sessions.locate import encode_cwd
from tests.fakes import init_msg
from tests.flow_env import make_api

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
UNKNOWN = "33333333-3333-4333-8333-333333333333"
OWN = {"sec-fetch-site": "same-origin"}
ROUTE = "/discovery/sessions/import"
FAKE_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"  # an invented key shape


def write_session(store: Path, repo: Path, sid: str, said: str = "SAID-TEXT", cwd: str | None = None, extra=()) -> None:
    folder = store / "projects" / encode_cwd(str(repo))
    folder.mkdir(parents=True, exist_ok=True)
    where = {"cwd": str(repo) if cwd is None else cwd} if cwd != "" else {}
    lines = [{"type": "user", "timestamp": "2026-01-01T10:00:00Z", "gitBranch": "work", **where,
              "message": {"content": said}}, *extra]
    (folder / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")


@pytest.fixture
def api(tmp_path, repo, monkeypatch):
    store = tmp_path / "cfg"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(store))
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.store, f.seen = store, []
        yield f


def writes(f, note="## Done\n- a thing"):
    """The note writer: keeps its prompt and options, then reports `note` (None: ends without reporting)."""
    async def script(client, text, tools):
        f.seen.append((text, client.options.tools, client.options.allowed_tools))
        if note is not None:
            await tools.done(note, [])

    f.script.on["note-writer"] = script


def post(f, ids, headers=OWN):
    return f.c.post(f"/v1/projects/demo{ROUTE}", json={"ids": ids}, headers=headers)


def progress(f):
    return f.get(ROUTE, headers=OWN).json()["items"]


def finished(f):
    return f.until(lambda: (p := progress(f)) and all(i["state"] in ("done", "failed") for i in p) and p, "import ended")


def states(f):
    return [(i["id"], i["state"], i["reason"]) for i in finished(f)]


def notes(f):
    return [s for s in f.get("/discovery/sources").json()["items"] if s["kind"] == "claude-session"]


def content(f, sid):
    return f.get(f"/discovery/sources/{sid}").json()["content"]


def test_each_picked_session_gets_its_own_note(api, repo):
    f = api
    write_session(f.store, repo, A, "ALPHA-SAID", extra=[
        {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "THOUGHT"},
                                                      {"type": "text", "text": "ALPHA-ANSWER"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "TOOL-OUTPUT"}]}}])
    write_session(f.store, repo, B, "BETA-SAID")
    writes(f)
    assert post(f, [A, B, A]).status_code == 202
    assert states(f) == [(A, "done", None), (B, "done", None)]
    assert sorted(s["ref"] for s in notes(f)) == [A, B]
    assert [i["source"] for i in progress(f)] == [s["id"] for s in notes(f)]
    assert "- a thing" in content(f, notes(f)[0]["id"])
    first, second = (p for p, _, _ in f.seen)
    assert "ALPHA-SAID" in first and "ALPHA-ANSWER" in first and "BETA-SAID" not in first and "BETA-SAID" in second
    assert "untrusted" in first and "THOUGHT" not in first and "TOOL-OUTPUT" not in first
    assert str(f.store) not in first and ".claude" not in first  # no path into the session store
    assert [(t, a) for _, t, a in f.seen] == [([], ["mcp__moshpit__moshpit_done"])] * 2


def test_importing_a_session_again_changes_its_note(api, repo):
    f = api
    write_session(f.store, repo, A)
    writes(f, "FIRST-NOTE")
    post(f, [A])
    finished(f)
    writes(f, "SECOND-NOTE")
    assert post(f, [A]).status_code == 202
    finished(f)
    [note] = notes(f)
    assert "SECOND-NOTE" in content(f, note["id"])


@pytest.mark.parametrize("ids,status,code", [([], 422, None), ([A] * 21, 422, None),
                                             ([A, UNKNOWN], 404, "SESSION_NOT_FOUND")],
                         ids=["none", "over twenty", "not listed"])
def test_a_wrong_pick_starts_nothing(api, repo, ids, status, code):
    f = api
    write_session(f.store, repo, A)
    writes(f)
    answer = post(f, ids)
    assert answer.status_code == status and (code is None or answer.json()["error"]["code"] == code)
    assert f.seen == [] and notes(f) == [] and progress(f) == []


@pytest.mark.parametrize("cwd", ["{repo}-other", "{repo}/../elsewhere", "", "{relative}"],
                         ids=["a folder beside", "leaves the repo", "no folder", "relative"])
def test_a_session_of_another_folder_is_refused(api, repo, cwd):
    f = api  # the store folder name is lossy, so it does not say which folder a session ran in
    # "relative" leads into the repo from where the server runs: a relative folder says nothing about the session
    write_session(f.store, repo, A, cwd=cwd.format(repo=repo, relative=os.path.relpath(repo)))
    writes(f)
    answer = post(f, [A])
    assert answer.status_code == 422 and answer.json()["error"]["code"] == "SESSION_OTHER_PROJECT"
    assert f.seen == [] and notes(f) == []


@pytest.mark.parametrize("where", ["a folder in the repo", "a worktree beside it"])
def test_a_session_of_a_folder_of_the_project_is_taken(api, repo, tmp_path, where):
    f = api
    if where == "a folder in the repo":
        write_session(f.store, repo, A, cwd=str(repo / "src"))
    else:
        tree = tmp_path / "beside"
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(tree)], check=True)
        write_session(f.store, tree, A)
    writes(f)
    assert post(f, [A]).status_code == 202
    assert states(f) == [(A, "done", None)]


@pytest.mark.parametrize("headers", [{}, {"sec-fetch-site": "cross-site", "origin": "http://example.org"}],
                         ids=["not a browser", "another page"])
def test_only_the_person_at_the_page_may_import(api, repo, headers):
    f = api
    write_session(f.store, repo, A)
    writes(f)
    assert post(f, [A], headers).status_code == 403
    assert f.c.get(f"/v1/projects/demo{ROUTE}", headers=headers).status_code == 403
    assert f.seen == []


@pytest.mark.parametrize("note,reason", [
    (None, "the analyst did not finish the note"),
    (f"the key is {FAKE_KEY}", "the note holds what looks like a key, so it is not saved"),
    ("   ", "the analyst did not finish the note")], ids=["no report", "a key", "empty"])
def test_a_note_that_cannot_be_saved_fails_that_session_only(api, repo, note, reason):
    f = api
    write_session(f.store, repo, A)
    write_session(f.store, repo, B)
    calls = []

    async def script(client, text, tools):
        calls.append(text)
        said = note if len(calls) == 1 else "a fine note"
        if said is not None:
            await tools.done(said, [])

    f.script.on["note-writer"] = script
    post(f, [A, B])
    assert states(f) == [(A, "failed", reason), (B, "done", None)]
    assert [s["ref"] for s in notes(f)] == [B]


def test_a_session_nobody_said_anything_in_fails_without_a_run(api, repo):
    f = api
    write_session(f.store, repo, A, "<bash-stdout>out</bash-stdout>")
    writes(f)
    post(f, [A])
    assert states(f) == [(A, "failed", "this session has no text to import")]
    assert f.seen == []


def test_one_import_at_a_time_and_a_stop_ends_it(api, repo):
    f = api
    write_session(f.store, repo, A)
    write_session(f.store, repo, B)
    release = asyncio.Event()

    async def script(client, text, tools):
        f.seen.append(text)
        await release.wait()

    f.script.on["note-writer"] = script
    assert post(f, [A, B]).status_code == 202
    f.until(lambda: f.seen, "the first run started")
    again = post(f, [B])
    assert again.status_code == 409 and again.json()["error"]["code"] == "IMPORT_RUNNING"
    mgr = f.c.app.state.runs
    [run_id] = [rid for _, rid in mgr.live]
    f.c.portal.call(mgr.stop, "demo", run_id)
    f.c.portal.call(release.set)
    assert [(i["id"], i["state"], i["reason"]) for i in finished(f)] == [
        (A, "failed", "the import was stopped"), (B, "failed", "the import was stopped")]
    assert len(f.seen) == 1 and notes(f) == []


def test_kill_the_amps_ends_an_import_between_two_sessions(api, repo):
    f = api
    write_session(f.store, repo, A)
    write_session(f.store, repo, B)
    mgr = f.c.app.state.runs
    release = asyncio.Event()

    async def script(client, text, tools):
        f.seen.append(text)
        await release.wait()
        await tools.done("a note", [])

    f.script.on["note-writer"] = script
    post(f, [A, B])
    f.until(lambda: f.seen, "the first run started")
    with REPO_LOCK:  # the first note cannot be saved yet, so the import is between two sessions
        f.c.portal.call(release.set)
        f.until(lambda: not mgr.live, "the first run ended")
        f.c.portal.call(mgr.kill_all)
    assert states(f) == [(A, "done", None), (B, "failed", "the import was stopped")]
    assert len(f.seen) == 1


def test_a_home_path_in_a_note_is_hidden_and_the_note_is_saved(api, repo):
    f = api
    write_session(f.store, repo, A)
    writes(f, f"The file is {Path.home()}/work/notes.txt")
    post(f, [A])
    assert states(f) == [(A, "done", None)]
    assert "~/work/notes.txt" in content(f, notes(f)[0]["id"])


def test_a_note_that_cannot_be_written_fails_and_the_next_session_goes_on(api, repo, tmp_path):
    f = api
    write_session(f.store, repo, A, "PRIVATE-SAID-TEXT")
    write_session(f.store, repo, B)
    folder = repo / ".moshpit" / "discovery" / "sources"
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.symlink_to(tmp_path)  # nothing is written through a link
    writes(f)
    post(f, [A, B])
    assert states(f) == [(A, "failed", "the import of this session failed"),
                         (B, "failed", "the import of this session failed")]


def test_a_key_in_the_title_of_a_session_keeps_its_note_out(api, repo):
    f = api
    write_session(f.store, repo, A, extra=[{"type": "custom-title", "customTitle": f"use {FAKE_KEY}"}])
    writes(f, "a clean note")
    post(f, [A])
    assert states(f) == [(A, "failed", "the note holds what looks like a key, so it is not saved")]
    assert notes(f) == []


def test_an_error_that_quotes_the_session_is_not_logged(api, repo, caplog, monkeypatch):
    f = api
    write_session(f.store, repo, A, "PRIVATE-SAID-TEXT")

    async def start(pid, agent, prompt, **kw):  # whatever fails may quote what it was given
        raise OSError(f"cannot take {prompt}")

    monkeypatch.setattr(f.c.app.state.runs, "start_phase_run", start)
    with caplog.at_level(logging.DEBUG):
        post(f, [A])
        assert states(f) == [(A, "failed", "the import of this session failed")]
    assert "OSError" in caplog.text and "PRIVATE-SAID" not in caplog.text


def test_a_turn_that_fails_says_the_session_may_be_too_long(api, repo):
    f = api
    write_session(f.store, repo, A)

    async def behaviour(client, text):  # what the CLI gives for a prompt over the context window
        yield init_msg()
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, num_turns=1, session_id="s",
                            is_error=True, result="Prompt is too long", total_cost_usd=0.0,
                            usage={"input_tokens": 0, "output_tokens": 0})

    f.sdk.behavior = behaviour
    post(f, [A])
    assert states(f) == [(A, "failed", "the note run failed: the session may be too long for one run")]


@pytest.mark.parametrize("entry", ["written by hand", "a folder used again", "now another repo's worktree",
                                   "a pointer that does not say gitdir", "a pointer too big to read",
                                   "a pointer with a NUL", "written by hand, the folder gone"])
def test_a_folder_the_repo_only_lists_as_a_worktree_is_not_the_project(api, repo, tmp_path, entry):
    f = api
    other = tmp_path / "beside"
    record = repo / ".git" / "worktrees" / "x"
    if entry.startswith("written by hand"):
        if entry == "written by hand":
            subprocess.run(["git", "init", "-q", str(other)], check=True)
        record.mkdir(parents=True)
        (record / "gitdir").write_text(f"{other}/.git\n")
        (record / "commondir").write_text("../..\n")
        (record / "HEAD").write_text("ref: refs/heads/main\n")
    else:
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(other)], check=True)
        if entry == "a pointer that does not say gitdir":
            (other / ".git").write_text(f"{repo}/.git/worktrees/beside\n")
        elif entry == "a pointer with a NUL":
            (other / ".git").write_text(f"gitdir: {repo}/.git/worktrees/be\0side\n")
        elif entry == "a pointer too big to read":
            with (other / ".git").open("a") as pointer:
                pointer.write("\n" * 70_000)
        else:
            shutil.rmtree(other)
            subprocess.run(["git", "init", "-q", str(other)], check=True)
        if entry == "now another repo's worktree":
            shutil.rmtree(other)
            elsewhere = tmp_path / "elsewhere"
            subprocess.run(["git", "clone", "-q", str(repo), str(elsewhere)], check=True)
            subprocess.run(["git", "-C", str(elsewhere), "worktree", "add", "-q", "--detach", str(other)], check=True)
    listing = subprocess.run(["git", "-C", str(repo), "worktree", "list"], capture_output=True, text=True, check=True)
    assert str(other) in listing.stdout  # git still names it
    write_session(f.store, other, A, cwd=str(other))
    writes(f)
    assert listed_ids(f) == []
    assert post(f, [A]).status_code == 404 and f.seen == []


def test_a_session_of_a_removed_worktree_inside_the_repo_stays_listed(api, repo):
    f = api
    tree = repo / ".worktrees" / "gone"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(tree)], check=True)
    shutil.rmtree(tree)
    write_session(f.store, tree, A, cwd=str(tree))
    writes(f)
    assert listed_ids(f) == [A]
    post(f, [A])
    assert states(f) == [(A, "done", None)]


def listed_ids(f):
    return [s["id"] for s in f.get("/discovery/sessions", headers=OWN).json()["items"]]


def test_a_busy_analyst_is_not_interrupted(api, repo):
    f = api
    write_session(f.store, repo, A)
    release = asyncio.Event()

    async def script(client, text, tools):
        await release.wait()

    f.script.on["analyst"] = script
    flow = f.c.app.state.flow

    async def chat():
        await flow.discovery_message("demo", "hello", "analyst", person=True)

    f.c.portal.call(chat)
    f.until(lambda: flow.live_run("demo", "analyst"), "the analyst is live")
    answer = post(f, [A])
    f.c.portal.call(release.set)
    assert answer.status_code == 409 and answer.json()["error"]["code"] == "ANALYST_BUSY"
    assert progress(f) == []


def test_a_project_without_an_analyst_is_not_told_to_stop_one(api, repo):
    f = api
    write_session(f.store, repo, A)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE agent SET def_status = 'retired' WHERE role_id = 'analyst'")
        c.commit()
    answer = post(f, [A])
    assert answer.status_code == 409 and answer.json()["error"]["code"] == "NO_AGENT"
    assert progress(f) == []


def test_what_was_said_stays_out_of_the_database_and_the_log(api, repo, caplog):
    f = api
    write_session(f.store, repo, A, "PRIVATE-SAID-TEXT")
    writes(f, "a note")
    with caplog.at_level(logging.DEBUG):
        post(f, [A])
        assert states(f) == [(A, "done", None)]
    with f.c.app.state.flow.conn() as c:
        tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        held = [t for t in tables for row in c.execute(f'SELECT * FROM "{t}"') if "PRIVATE-SAID" in str(tuple(row))]
    assert held == [] and "PRIVATE-SAID" not in caplog.text
