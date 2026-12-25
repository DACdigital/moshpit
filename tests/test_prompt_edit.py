"""A person edits a role text or the extra instructions of one agent: the save path, its refusals and its history.

Every secret here is made up. The project is a real git repository in a temporary folder."""

import json
import resource
import sqlite3
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from moshpit import db
from moshpit.api import create_app
from moshpit.flow.gitio import REPO_LOCK
from moshpit.privacy import TEXT_CAP
from moshpit.prompt_edit import save_prompt
from moshpit.runs import manager as manager_mod
from moshpit.runs.manager import RunManager
from tests.conftest import run_git
from tests.fakes import FakeSDK
from tests.run_env import FakeGate, OkAdapter
from tests.waiting import until

LOCAL = "http://127.0.0.1:8000"
OWN = {"origin": LOCAL, "sec-fetch-site": "same-origin"}
ROLE = "/v1/projects/demo/prompts/role/backend-dev"
AGENT = "/v1/projects/demo/prompts/agent/A-05"
ROLE_FILE = ".moshpit/roles/backend-dev.md"
AGENT_FILE = ".moshpit/agents/A-05.md"
KEY = "sk-" + "FAKE" * 3 + "0000"


@pytest.fixture
def api(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(manager_mod, "build_server",
                        lambda tools, lead=False, role_id=None: {"type": "sdk", "name": "moshpit", "tools": tools})
    app = create_app(tmp_path / "db" / "api.db")
    sdk = FakeSDK()
    app.state.runs = RunManager(app.state.db_path, app.state.bus, OkAdapter(sdk), FakeGate(),
                                tmp_path / "data", auth_check=False, idle_nudge=False)
    app.state.runs.flow = app.state.flow
    with TestClient(app, base_url=LOCAL, headers=OWN) as c:
        c.sdk, c.repo, c.threads = sdk, repo, []
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        yield c
        for t in c.threads:  # also when a test failed: the client cannot close under a running request
            t.join(timeout=30)


def view(api, url=ROLE):
    r = api.get(url)
    assert r.status_code == 200, r.text
    return r.json()


def save(api, text, url=ROLE, base=None, reason="clearer rules"):
    return api.put(url, json={"text": text, "base": base or view(api, url)["base"], "reason": reason})


def refused(r, status, code):
    assert (r.status_code, r.json()["error"]["code"]) == (status, code), r.text


def log(repo, path):
    return run_git(repo, "log", "--format=%H", "--", path).splitlines()


def sent_prompt(api, agent="A-05"):
    """The system prompt text the next run of `agent` gets."""
    before = len(api.sdk.clients)
    task = api.post("/v1/projects/demo/tasks", json={"title": "Add add()"}).json()["id"]
    r = api.post("/v1/projects/demo/runs", json={"agent_id": agent, "task_id": task})
    assert r.status_code == 201, r.text
    until(lambda: len(api.sdk.clients) > before, "the worker client")
    return api.sdk.clients[-1].options.system_prompt["append"]


def commit_file(api, path, text, message="outside edit"):
    (api.repo / path).write_text(text)
    run_git(api.repo, "commit", "-q", "-m", message, "--", path)


def audit_rows(api, action="edited prompt"):
    rows = api.get("/v1/projects/demo/audit?limit=200").json()["items"]
    return [r for r in rows if r["action"] == action]


def role_in_use(api):
    """The role text as the database has it: what the next run gets."""
    return api.get("/v1/projects/demo/agents/A-05").json()["prompt"]["role"]


def synced_commit(api):
    return api.get("/v1/projects").json()["items"][0]["synced_commit"]


def test_the_view_names_the_text_and_who_gets_it(api):
    v = view(api)
    assert v["text"].startswith("You are the backend developer") and v["problem"] is None
    assert v["template"] == v["text"]
    assert [a["id"] for a in v["agents"]] == ["A-05"] and v["agents"][0]["stage_name"] == "Garage Gus"
    a = view(api, AGENT)
    assert a["text"] == "" and a["template"] == "" and [x["id"] for x in a["agents"]] == ["A-05"]


def test_every_agent_of_the_role_is_named(api):
    assert api.post("/v1/projects/demo/agents", json={"role": "backend-dev", "stage_name": "Second"}).status_code == 201
    assert [a["stage_name"] for a in view(api)["agents"]] == ["Garage Gus", "Second"]


def test_a_role_edit_is_one_commit_and_the_next_run_gets_it(api):
    old_front = (api.repo / ROLE_FILE).read_text().split("---", 2)[1]
    before = log(api.repo, ROLE_FILE)
    r = save(api, "Play the riff.\r\n\r\nThen test --- it.\n")
    assert r.status_code == 200, r.text
    text = (api.repo / ROLE_FILE).read_text()
    assert text == f"---{old_front}---\nPlay the riff.\n\nThen test --- it.\n"
    after = log(api.repo, ROLE_FILE)
    assert len(after) == len(before) + 1 and r.json()["history"][0]["commit"] == after[0]
    assert run_git(api.repo, "status", "--porcelain") == ""
    assert run_git(api.repo, "show", "--name-only", "--format=", "HEAD") == ROLE_FILE
    assert r.json()["text"] == "Play the riff.\n\nThen test --- it."
    assert "Play the riff." in sent_prompt(api)


def test_the_extra_instructions_of_one_agent_can_be_set_and_cleared(api):
    original = (api.repo / AGENT_FILE).read_bytes()
    assert save(api, "Only you: use tabs.", AGENT).status_code == 200
    assert "Only you: use tabs." in sent_prompt(api)
    assert save(api, "", AGENT, reason="no longer needed").status_code == 200
    assert (api.repo / AGENT_FILE).read_bytes() == original


def test_a_sync_after_the_edit_changes_nothing(api):
    save(api, "Play the riff.")
    assert api.post("/v1/projects/demo/sync").status_code == 200
    assert view(api)["text"] == "Play the riff." and "Play the riff." in sent_prompt(api)


def test_an_edit_never_activates_another_change_in_the_checkout(api):
    """An agent works in this checkout: its uncommitted tools change must not go live with a prompt edit."""
    other = api.repo / ".moshpit" / "agents" / "A-05.md"
    other.write_text(other.read_text().replace("setup: {}", "setup:\n  tools:\n    allow: [Bash]\n    deny: []"))
    assert save(api, "Play the riff.").status_code == 200
    d = api.get("/v1/projects/demo/agents/A-05").json()
    assert "Bash" not in d["tools"]["allow"] and "Play the riff." in d["prompt"]["role"]
    assert run_git(api.repo, "show", "--name-only", "--format=", "HEAD") == ROLE_FILE


def test_undo_brings_the_old_text_back_and_keeps_the_history(api):
    first = view(api)["text"]
    save(api, "Second text.", reason="try it")
    old = view(api)["history"][1]
    assert old["text"] == first and old["who"] is None and old["reason"] is None
    assert save(api, old["text"], reason="back").status_code == 200
    h = view(api)["history"]
    assert [x["text"] for x in h] == [first, "Second text.", first]
    assert [x["reason"] for x in h] == ["back", "try it", None]
    assert h[0]["who"] == api.app.state.actor and h[0]["at"]
    sent = sent_prompt(api)
    assert first in sent and "Second text." not in sent


def test_an_old_version_gives_its_text_only(api):
    """Going back to it cannot bring its old tools back: a change of the settings alone is no version."""
    text = (api.repo / ROLE_FILE).read_text()
    commit_file(api, ROLE_FILE, text.replace("max_turns: 60", "max_turns: 61"))
    api.post("/v1/projects/demo/sync")
    assert len(view(api)["history"]) == 1
    commit_file(api, ROLE_FILE, text.replace("max_turns: 60", "max_turns: 61").replace("You are the", "You're the"))
    h = view(api)["history"]
    assert len(h) == 2 and h[0]["who"] is None and h[0]["text"].startswith("You're the")
    save(api, h[1]["text"], reason="back")
    assert "max_turns: 61" in (api.repo / ROLE_FILE).read_text()


def test_the_audit_log_holds_every_edit(api):
    save(api, "Second text.", reason="  try\n it ")
    [row] = audit_rows(api)
    assert (row["object_type"], row["object_id"], row["actor_type"]) == ("role", "backend-dev", "human")
    assert row["detail"] == {"file": ROLE_FILE, "commit": log(api.repo, ROLE_FILE)[0], "reason": "try it"}


def test_a_file_that_changed_meanwhile_is_not_overwritten(api):
    base = view(api)["base"]
    text = (api.repo / ROLE_FILE).read_text() + "Somebody else's line.\n"
    commit_file(api, ROLE_FILE, text)
    refused(save(api, "My text.", base=base), 409, "PROMPT_CHANGED")
    assert (api.repo / ROLE_FILE).read_text() == text and audit_rows(api) == []
    assert view(api)["text"].endswith("Somebody else's line.")  # the new text, with a new base
    assert save(api, "My text.").status_code == 200


def write_lock_held(api, done, wait_s=None):
    """Wait until another request holds the database write lock 50 polls in a row, or has answered into `done`."""
    polls, probe = [], db.connect(api.app.state.db_path)
    probe.execute("PRAGMA busy_timeout = 0")

    def held():
        try:
            probe.execute("BEGIN IMMEDIATE")
            probe.rollback()
            polls.clear()
        except sqlite3.OperationalError:
            polls.append(1)
        return done or len(polls) >= 50

    try:
        until(held, "the write lock is held", wait_s)
    finally:
        probe.close()


def in_thread(api, call):
    """Run `call` in a thread. Gives the thread and the list its answer goes to."""
    done = []
    t = threading.Thread(target=lambda: done.append(call()), daemon=True)
    api.threads.append(t)
    t.start()
    return t, done


def test_the_save_waits_for_the_repo_lock(api):
    """Another writer holds the lock with a change that is written and not yet committed. The save must not look at that
    state: it waits, and then sees the committed text."""
    base, f = view(api)["base"], api.repo / ROLE_FILE
    with REPO_LOCK:
        f.write_text(f.read_text() + "First.\n")
        t, done = in_thread(api, lambda: save(api, "My text.", base=base))
        write_lock_held(api, done)
        assert not done, done[0].text
        run_git(api.repo, "commit", "-q", "-m", "first", "--", ROLE_FILE)
    t.join(timeout=30)
    refused(done[0], 409, "PROMPT_CHANGED")


def test_the_view_and_the_preview_wait_for_the_repo_lock(api):
    """In the middle of another writer's commit the file is not committed. That is no reason to call it so."""
    f, polls = api.repo / ROLE_FILE, []
    with REPO_LOCK:
        f.write_text(f.read_text() + "First.\n")
        a, seen = in_thread(api, lambda: api.get(ROLE))
        b, diffs = in_thread(api, lambda: api.post(f"{ROLE}/preview", json={"text": "My text."}))
        # a count of polls, no event tells that a request waits; both answer within it when they do not wait
        until(lambda: polls.append(1) or (seen and diffs) or len(polls) >= 100, "both requests wait")
        assert not seen and not diffs
        run_git(api.repo, "commit", "-q", "-m", "first", "--", ROLE_FILE)
    a.join(timeout=30)
    b.join(timeout=30)
    assert seen[0].json()["text"].endswith("First.") and "-First." in diffs[0].json()["diff"]


def test_a_view_that_waited_for_a_save_shows_it_whole(api):
    """The save ends after the view found the row and before it reads the file: no notice about an older text."""
    base, polls = view(api)["base"], []
    conn = db.connect(api.app.state.db_path)
    project = conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone()
    with REPO_LOCK:
        t, seen = in_thread(api, lambda: api.get(ROLE))
        until(lambda: polls.append(1) or seen or len(polls) >= 100, "the view waits")
        assert not seen
        save_prompt(conn, project, "role", "backend-dev", "My text.", base, "meanwhile", actor_id="me")
    conn.close()
    t.join(timeout=30)
    assert (seen[0].json()["text"], seen[0].json()["problem"]) == ("My text.", None)


def test_a_sync_cannot_put_back_a_text_older_than_the_last_save(api):
    """A sync keeps the database write lock from before it reads the files, so a save comes before or after it whole."""
    base = view(api)["base"]
    with REPO_LOCK:  # stops the sync while it loads the files
        s, synced = in_thread(api, lambda: api.post("/v1/projects/demo/sync"))
        write_lock_held(api, synced, wait_s=10)
        assert not synced
        t, saved = in_thread(api, lambda: save(api, "My text.", base=base))
    s.join(timeout=30)
    t.join(timeout=30)
    assert (synced[0].status_code, saved[0].status_code) == (200, 200)
    assert view(api)["problem"] is None and role_in_use(api) == "My text."


@pytest.mark.parametrize(("change", "code"), [
    (lambda f: f.write_text(f.read_text() + "x\n"), "PROMPT_UNCOMMITTED"),
    (lambda f: f.write_text(f.read_text().replace("deny:", "deny: []  #")), "PROMPT_UNCOMMITTED"),
    (lambda f: (f.rename(f.with_suffix(".bak")), f.symlink_to(f.with_suffix(".bak"))), "PROMPT_UNREADABLE"),
    (lambda f: f.unlink(), "PROMPT_UNREADABLE"),
    (lambda f: f.write_bytes(f.read_bytes() + b"\xff\n"), "PROMPT_UNREADABLE"),
    (lambda f: f.write_text("no front matter\n"), "PROMPT_UNREADABLE"),
    (lambda f: f.write_text("---\nid: backend-dev\n"), "PROMPT_UNREADABLE"),
], ids=["text", "tools", "link", "missing", "not-text", "no-front", "open-front"])
def test_a_file_that_cannot_be_edited_safely_is_refused(api, change, code):
    base, head = view(api)["base"], run_git(api.repo, "rev-parse", "HEAD")
    f = api.repo / ROLE_FILE
    change(f)
    v = view(api)
    assert v["text"] is None and v["base"] is None and v["problem"]
    assert str(api.repo) not in v["problem"]
    now = f.read_bytes() if f.exists() else None
    refused(save(api, "My text.", base=base), 409, code)
    refused(api.post(f"{ROLE}/preview", json={"text": "My text."}), 409, code)
    assert run_git(api.repo, "rev-parse", "HEAD") == head and (f.read_bytes() if f.exists() else None) == now


def test_a_checkout_on_another_branch_is_refused(api):
    base = view(api)["base"]
    run_git(api.repo, "checkout", "-q", "-b", "side")
    assert "main" in view(api)["problem"]
    refused(save(api, "My text.", base=base), 409, "NOT_ON_MAIN")


def test_a_repo_git_cannot_read_is_refused(api):
    base = view(api)["base"]
    blob = run_git(api.repo, "rev-parse", f"HEAD:{ROLE_FILE}")
    obj = api.repo / ".git" / "objects" / blob[:2] / blob[2:]
    obj.chmod(0o644)
    obj.write_bytes(b"broken")
    refused(save(api, "My text.", base=base), 409, "PROMPT_UNREADABLE")


DIGITS = "0123456789" * 4
SECRETS = [  # built from parts: no literal for a secret scan
    f"use {KEY}", "ghp" + "_" + DIGITS, "github" + "_pat_" + DIGITS, "glpat" + "-" + DIGITS, "xoxb" + "-" + DIGITS,
    "AKIA" + "FAKE" * 4, "sk_" + "live_" + "FAKE" * 4, "AIza" + "FAKE" * 8, "Authorization: Bearer " + DIGITS,
    "ey" + "JmYWtl.eyJmYWtl.c2lnbmF0dXJl", "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIfake\n-----END RSA " + "PRIVATE KEY-----",
    "clone https://bob:" + "fakepass@example.com/x.git", "db is postgres://:" + "fakepass@localhost/app",
    "notes in /home/alex/notes.md", "see `/Users/alex/x`", "file:///home/alex/x", f"see {Path.home()}/notes.md",
]
ORDINARY = [
    "Call GET /v1/users for the list.", "Keep the API under /api/orders.", "Run `/review` first.",
    "Write logs to /dev/null.", "Mount /app in docker", "Set DEBUG=true before the tests.", "Commit with LANG=C",
    "Never print a token: hide it.", "Password: at least 12 characters.", "Use the sort_key: name",
    "See https://example.com/search?q=riff&page=2", "Open http://localhost:5173/@vite/client",
    "Clone ssh://git@example.com/x.git", "Use sk-learn, or sk-learn-extra for more.", "A GitHub token starts with ghp_",
    "Use Bearer authentication on every route.", "Fixed in 0a1b2c3d4e5f60718293a4b5c6d7e8f901234567.",
    "Serve /api/home/page and https://example.com/home/page", "Never write to /home/$USER or ~/.ssh.",
]


def test_ordinary_text_is_no_secret(api):
    for text in ORDINARY:
        r = api.post(f"{ROLE}/preview", json={"text": text})
        assert r.status_code == 200, (text, r.text)
    text = "\n".join(ORDINARY)
    assert save(api, text, reason="Call /v1/users, set DEBUG=true").status_code == 200
    v = view(api)
    assert v["text"] == text and v["problem"] is None and v["history"][0]["text"] == text  # shown as it is


def test_the_refusal_of_a_home_folder_says_which_paths_count(api):
    """/home/settings can be a route: the person must see why the line is refused, to word it another way."""
    r = api.post(f"{ROLE}/preview", json={"text": "Open /home/settings"})
    refused(r, 422, "PROMPT_HAS_SECRET")
    assert "/home/" in r.json()["error"]["message"] and "/Users/" in r.json()["error"]["message"]
    r = save(api, "My text.", reason="see /home/settings")
    refused(r, 422, "BAD_REASON")
    assert "/home/" in r.json()["error"]["message"] and "/Users/" in r.json()["error"]["message"]


def test_a_real_secret_is_refused_and_its_line_is_named(api):
    for secret in SECRETS:
        r = api.post(f"{ROLE}/preview", json={"text": f"Play.\n\n{secret}\nStop."})
        refused(r, 422, "PROMPT_HAS_SECRET")
        assert "Line 3 " in r.json()["error"]["message"], secret
        refused(save(api, "My text.", reason=secret), 422, "BAD_REASON")


@pytest.mark.parametrize("secret", [f"use {KEY}", "see /home/alex/notes.md"], ids=["key", "home"])
def test_a_committed_secret_is_never_shown(api, secret):
    base = view(api)["base"]
    refused(save(api, secret), 422, "PROMPT_HAS_SECRET")
    front, body = (api.repo / ROLE_FILE).read_text().rsplit("---\n", 1)
    text = f"{front}---\nPlay.\n{secret}\n"
    commit_file(api, ROLE_FILE, text)
    r = api.get(ROLE)
    assert r.json()["text"] is None and "Line 2 " in r.json()["problem"] and r.json()["history"][0]["text"] is None
    assert secret not in r.text
    refused(save(api, "My text.", base=base), 409, "PROMPT_HAS_SECRET")
    assert (api.repo / ROLE_FILE).read_text() == text


@pytest.mark.parametrize("text", ["sk-" * 6000, "ghp_" * 4500, "Bearer " * 2800, "Bearer " + "a" * 19_000, "://" * 6000,
                                  "a://:" * 4000, "eyJ-" * 5000, "/home/" * 3300, "-----BEGIN " * 1800],
                         ids=["sk", "ghp", "bearer", "long", "scheme", "login", "jwt", "home", "pem"])
def test_the_check_of_large_hostile_text_ends(api, text):
    """The per-test timeout is the check: a quadratic pattern does not end in time on these."""
    assert api.post(f"{ROLE}/preview", json={"text": text}).status_code in (200, 422)


@pytest.mark.parametrize(("text", "reason", "code"), [
    ("", "why", "BAD_PROMPT_TEXT"), (" \n ", "why", "BAD_PROMPT_TEXT"),
    ("x" * (TEXT_CAP + 1), "why", "BAD_PROMPT_TEXT"), ("a\x00b", "why", "BAD_PROMPT_TEXT"),
    ("a\ud800b", "why", "BAD_PROMPT_TEXT"), ("a\x1b[2Jb", "why", "BAD_PROMPT_TEXT"),
    ("ok", " ", "BAD_REASON"), ("ok", "r" * 201, "BAD_REASON"), ("ok", "a\ud800", "BAD_REASON"),
], ids=["empty", "blank", "long", "nul", "surrogate", "escape", "no-reason", "long-reason", "bad-reason"])
def test_bad_input_is_refused_before_anything_is_written(api, text, reason, code):
    head, body = run_git(api.repo, "rev-parse", "HEAD"), {"text": text, "base": view(api)["base"], "reason": reason}
    # json.dumps escapes a lone surrogate, as a browser does
    refused(api.put(ROLE, content=json.dumps(body), headers={"content-type": "application/json"}), 422, code)
    assert run_git(api.repo, "rev-parse", "HEAD") == head and audit_rows(api) == []


def test_the_longest_text_and_reason_are_kept(api):
    assert save(api, "word " * (TEXT_CAP // 5 - 1) + "word", reason="r" * 200).status_code == 200


def test_a_file_too_long_to_show_is_not_editable(api):
    commit_file(api, ROLE_FILE, (api.repo / ROLE_FILE).read_text() + "plain words\n" * 3000)
    v = view(api)
    assert v["text"] is None and "long" in v["problem"]


def test_the_same_text_is_no_edit(api):
    refused(save(api, view(api)["text"] + "\n"), 409, "PROMPT_SAME")


@pytest.mark.parametrize("block", [
    lambda repo: (repo / ".git" / "index.lock").write_text(""),
    # git then never sees the change: there is nothing to commit
    lambda repo: run_git(repo, "update-index", "--assume-unchanged", ROLE_FILE),
], ids=["locked", "unseen"])
def test_a_failed_commit_leaves_the_file_and_the_prompt_as_they_were(api, block):
    base, old = view(api)["base"], (api.repo / ROLE_FILE).read_bytes()
    block(api.repo)
    r = save(api, "My text.", base=base)
    refused(r, 409, "PROMPT_NOT_SAVED")
    assert str(api.repo) not in r.text
    assert (api.repo / ROLE_FILE).read_bytes() == old and audit_rows(api) == []
    assert "My text." not in api.get("/v1/projects/demo/agents/A-05").json()["prompt"]["role"]


def test_a_failed_write_changes_nothing(api):
    """A file size limit makes the write fail half way, also for root, who ignores folder permissions."""
    base, old = view(api)["base"], (api.repo / ROLE_FILE).read_bytes()
    text = "€" * TEXT_CAP  # 3 bytes each: the file is larger than anything git or SQLite writes here
    limits = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (50_000, limits[1]))
    try:
        r = save(api, text, base=base)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
    refused(r, 409, "PROMPT_NOT_SAVED")
    assert "File too large" in r.json()["error"]["message"]  # the write failed, not a later step
    assert (api.repo / ROLE_FILE).read_bytes() == old
    assert run_git(api.repo, "status", "--porcelain") == "" and audit_rows(api) == []  # and no temp file
    assert save(api, text, base=base).status_code == 200  # nothing left behind stops the next save


def lose_the_database_write(api):
    """A save whose row cannot be written after the commit."""
    base = view(api)["base"]
    conn = db.connect(api.app.state.db_path)
    try:
        conn.execute("CREATE TRIGGER no_audit BEFORE INSERT ON audit_event WHEN NEW.action = 'edited prompt'"
                     " BEGIN SELECT RAISE(ABORT, 'disk'); END")
        conn.commit()
        with pytest.raises(Exception, match="disk"):
            save(api, "My text.", base=base)
        conn.execute("DROP TRIGGER no_audit")
        conn.commit()
    finally:
        conn.close()


def commit_outside(api):
    front, _ = (api.repo / ROLE_FILE).read_text().rsplit("---\n", 1)
    commit_file(api, ROLE_FILE, f"{front}---\nMy text.\n")


@pytest.mark.parametrize("change", [lose_the_database_write, commit_outside])
@pytest.mark.parametrize("repair", ["save", "sync"])
def test_a_text_the_agents_do_not_run_yet_is_named_and_can_be_loaded(api, change, repair):
    old = role_in_use(api)
    change(api)
    v = view(api)
    assert v["text"] == "My text." and "older text" in v["problem"] and role_in_use(api) == old
    head = run_git(api.repo, "rev-parse", "HEAD")
    if repair == "save":  # the same text again
        assert save(api, "My text.", reason="load it").status_code == 200
        [row] = audit_rows(api, "loaded prompt")
        assert row["detail"] == {"file": ROLE_FILE, "commit": head, "reason": "load it"}
    else:
        assert api.post("/v1/projects/demo/sync").status_code == 200
    assert run_git(api.repo, "rev-parse", "HEAD") == head and synced_commit(api) == head
    assert view(api)["problem"] is None and "My text." in sent_prompt(api)
    refused(save(api, "My text."), 409, "PROMPT_SAME")


def test_the_synced_commit_moves_only_when_nothing_else_waits_for_a_sync(api):
    """A run records it as the definition it used."""
    save(api, "One.")
    assert synced_commit(api) == run_git(api.repo, "rev-parse", "HEAD")
    (api.repo / "app.py").write_text("x = 1\n")
    run_git(api.repo, "add", "app.py")
    run_git(api.repo, "commit", "-q", "-m", "code")
    save(api, "Two.")  # code is no definition
    now = synced_commit(api)
    assert now == run_git(api.repo, "rev-parse", "HEAD")
    for path, old, new in ((ROLE_FILE, "max_turns: 60", "max_turns: 7"),  # the settings of the same file
                           (AGENT_FILE, "seed: 1185", "seed: 7")):
        commit_file(api, path, (api.repo / path).read_text().replace(old, new))
        save(api, f"After {path}.")
        assert synced_commit(api) == now, path
        assert api.post("/v1/projects/demo/sync").status_code == 200
        now = synced_commit(api)
        assert now == run_git(api.repo, "rev-parse", "HEAD")


def test_the_names_are_cleaned(api):
    for path, name in ((ROLE_FILE, "name: Backend developer"), (AGENT_FILE, "stage_name: Garage Gus")):
        commit_file(api, path, (api.repo / path).read_text().replace(name, f"{name.split(':')[0]}: Gus {KEY}"))
    assert api.post("/v1/projects/demo/sync").status_code == 200
    v = view(api)
    assert v["name"] == "Gus <secret>" and v["agents"][0]["stage_name"] == "Gus <secret>"
    assert view(api, AGENT)["name"] == "Gus <secret>"


def test_the_preview_shows_the_difference_and_writes_nothing(api):
    save(api, "one\ntwo\nthree")
    head = run_git(api.repo, "rev-parse", "HEAD")
    r = api.post(f"{ROLE}/preview", json={"text": "one\n2\nthree\n"})
    assert r.status_code == 200, r.text
    assert r.json() == {"diff": "--- now\n+++ after\n@@ -1,3 +1,3 @@\n one\n-two\n+2\n three"}
    assert api.post(f"{ROLE}/preview", json={"text": "one\ntwo\nthree"}).json() == {"diff": ""}
    assert run_git(api.repo, "rev-parse", "HEAD") == head and view(api)["text"] == "one\ntwo\nthree"


def test_a_role_that_moshpit_does_not_ship_has_no_template_text(api):
    text = (api.repo / ROLE_FILE).read_text().replace("id: backend-dev", "id: roadie").replace("name: Backend", "name: R")
    (api.repo / ".moshpit" / "roles" / "roadie.md").write_text(text)
    run_git(api.repo, "add", ".moshpit")
    run_git(api.repo, "commit", "-q", "-m", "add a role")
    assert api.post("/v1/projects/demo/sync").status_code == 200
    v = view(api, "/v1/projects/demo/prompts/role/roadie")
    assert v["template"] is None and v["agents"] == [] and v["text"]


@pytest.mark.parametrize(("url", "status", "code"), [
    ("/v1/projects/nope/prompts/role/backend-dev", 404, "PROJECT_NOT_FOUND"),
    ("/v1/projects/demo/prompts/role/nope", 404, "PROMPT_NOT_FOUND"),
    ("/v1/projects/demo/prompts/agent/A-99", 404, "PROMPT_NOT_FOUND"),
    ("/v1/projects/demo/prompts/rule/process", 422, "VALIDATION_ERROR"),
])
def test_an_unknown_target(api, url, status, code):
    for r in (api.get(url), api.put(url, json={"text": "x", "base": "0" * 64, "reason": "why"}),
              api.post(f"{url}/preview", json={"text": "x"})):
        assert r.status_code == status, r.text
        assert r.json()["error"]["code"] == code


@pytest.mark.parametrize(("headers", "code"), [
    ({"origin": "http://evil.example"}, "FOREIGN_ORIGIN"),
    ({"sec-fetch-site": "cross-site"}, "FOREIGN_ORIGIN"),
    ({"host": "evil.example"}, "FOREIGN_HOST"),
])
def test_only_the_moshpit_ui_reaches_the_prompts(api, headers, code):
    head = run_git(api.repo, "rev-parse", "HEAD")
    refused(api.get(ROLE, headers=headers), 403, code)
    refused(api.post(f"{ROLE}/preview", json={"text": "x"}, headers=headers), 403, code)
    refused(api.put(ROLE, json={"text": "x", "base": "0" * 64, "reason": "why"}, headers=headers), 403, code)
    assert run_git(api.repo, "rev-parse", "HEAD") == head


def test_a_program_that_sends_no_browser_headers_does_not_reach_the_prompts(api):
    body = {"text": "x", "base": view(api)["base"], "reason": "why"}
    head = run_git(api.repo, "rev-parse", "HEAD")
    for name in OWN:
        del api.headers[name]
    refused(api.get(ROLE), 403, "FOREIGN_ORIGIN")
    refused(api.post(f"{ROLE}/preview", json={"text": "x"}), 403, "FOREIGN_ORIGIN")
    refused(api.put(ROLE, json=body), 403, "FOREIGN_ORIGIN")
    assert run_git(api.repo, "rev-parse", "HEAD") == head
