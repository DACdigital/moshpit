"""No OS user name, personal name or home path reaches a project repo. All names are invented."""

import subprocess

import pytest

from moshpit import db, privacy
from moshpit.flow import po
from moshpit.flow.gitio import commit_paths
from tests.flow_env import make_api

USER = "alex"

# A personal email is rejected whatever the OS user is, so this module fills the once-only record at
# import time — the pollution an earlier test in the process leaves. conftest's per-test clear wipes it,
# so every test starts from an empty record; without that clear the leak test below is red even when it
# runs alone, because this call's record swallows the warning of its own call.
privacy.neutral_actor("alex@example.com")


@pytest.fixture
def me(tmp_path, monkeypatch):
    """The invented OS user "alex" with a home dir and a global git identity of their own."""
    home = tmp_path / "home" / USER
    home.mkdir(parents=True)
    gitcfg = tmp_path / "gitconfig"
    gitcfg.write_text(f"[user]\n\tname = {USER}\n\temail = {USER}@example.com\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitcfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(privacy.getpass, "getuser", lambda: USER)
    return home


@pytest.mark.parametrize("value", [None, "", "  ", "alex", "ALEX", "Alex", "alex@example.com", "Alex Smith", "a b"])
def test_personal_actors_become_po(me, value):
    assert privacy.neutral_actor(value) == "po"


@pytest.mark.parametrize("value", ["po", "team-lead", "qa1"])
def test_neutral_actors_are_kept(me, value):
    assert privacy.neutral_actor(value) == value


def test_warns_once(me, caplog):
    with caplog.at_level("WARNING"):
        privacy.neutral_actor("alex")
        privacy.neutral_actor("alex")
    assert len(caplog.records) == 1 and "alex" not in caplog.text


def test_the_warning_is_not_swallowed_by_an_earlier_test(caplog):
    """The once-only record is module state, so conftest clears it between tests: this test sees the
    warning of its own call, whatever ran before. This module logged the same address itself at import —
    the pollution an earlier test leaves — so without that clear this call warns nothing and the test is
    red even when it runs alone. A personal email is rejected whatever the OS user is, so the pollution
    needs no fixture to make it personal."""
    with caplog.at_level("WARNING"):
        privacy.neutral_actor("alex@example.com")
    assert len(caplog.records) == 1


def test_scrub_paths(me):
    assert privacy.scrub_paths(f"see {me}/docs/a.md and {me}") == "see ~/docs/a.md and ~"
    assert privacy.scrub_paths("/home/alex/x /Users/alex/y") == "~/x ~/y"
    assert privacy.scrub_paths("/home/alexa/x /opt/alex/y") == "/home/alexa/x /opt/alex/y"
    assert privacy.scrub_paths("") == "" and privacy.scrub_paths(None) == ""


def test_commit_never_uses_the_global_git_user(me, tmp_path):
    repo = tmp_path / "bare"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "a.txt").write_text("x\n")
    commit_paths(repo, ["a.txt"], f"note {me}/a.txt")
    log = subprocess.run(["git", "-C", str(repo), "log", "--format=%an %ae %cn %ce %s"], capture_output=True,
                         text=True, check=True).stdout
    assert USER not in log and str(me) not in log and "moshpit" in log


def test_repo_files_and_git_log_carry_no_user_name_or_home_path(me, tmp_path, repo, monkeypatch):
    monkeypatch.setenv("MOSHPIT_ACTOR", USER)  # the old default: the OS user name
    local = me / "notes" / "brief.md"
    local.parent.mkdir()
    local.write_text("a brief\n")
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        assert client.app.state.actor == "po"
        f.ok(f.post("/discovery/sources", {"kind": "link", "ref": str(local), "note": f"from {me}/notes",
                                           "fetch": False}), 201)
        conn = db.connect(client.app.state.db_path)
        try:
            po.add(conn, {"id": "demo", "repo_path": str(repo)}, "Which format?", "CSV", by="human",
                   context=f"the file {me}/notes/brief.md")
            conn.commit()
        finally:
            conn.close()
    seen = []
    for p in repo.rglob("*"):
        if p.is_file() and ".git" not in p.relative_to(repo).parts:
            seen.append(p.read_text(errors="ignore"))
    text = "\n".join(seen)
    assert "added_by: po" in text and "~/notes/brief.md" in text
    log = subprocess.run(["git", "-C", str(repo), "log", "--all", "--format=%an|%ae|%cn|%ce|%s%n%b"],
                         capture_output=True, text=True, check=True).stdout
    # the fixture's own first commits are authored "t"; every moshpit commit is neutral
    for blob in (text, log):
        assert USER not in blob.lower() and str(me) not in blob


def test_scrub_needs_a_path_start(me):
    assert privacy.scrub_paths("/mnt/home/alex/x") == "/mnt/home/alex/x"
    assert privacy.scrub_paths("/srv/home/alex") == "/srv/home/alex"
    assert privacy.scrub_paths(f"/mnt{me}/x") == f"/mnt{me}/x"
    assert privacy.scrub_paths(f'open "{me}/a" (/home/alex/b) p=/home/alex:/x') == 'open "~/a" (~/b) p=~:/x'
    assert privacy.scrub_paths("file:///home/alex/a.md") == "file://~/a.md"


def test_yaml_with_the_home_dir_as_a_value_never_reads_back_as_null(me):
    import yaml
    doc = {"owns": [str(me), f"{me}/a"], "title": str(me), "n": 3}
    back = yaml.safe_load(yaml.safe_dump(privacy.scrub_data(doc), sort_keys=False))
    assert back == {"owns": ["~", "~/a"], "title": "~", "n": 3}


def test_roadmap_and_estimate_files_keep_a_home_value_as_a_string(me, tmp_path, repo, monkeypatch):
    import yaml
    from moshpit.flow import discovery
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        conn = db.connect(client.app.state.db_path)
        try:
            p = {"id": "demo", "repo_path": str(repo)}
            est = {"epics": [{"id": "E1", "title": str(me), "tasks": []}]}
            monkeypatch.setattr(discovery, "normalize_estimate", lambda raw: raw)
            monkeypatch.setattr(discovery, "estimate_view", lambda c, pr: {})
            monkeypatch.setattr(discovery, "set_state", lambda *a, **k: None)
            monkeypatch.setattr(discovery, "publish", lambda *a, **k: None)
            try:
                discovery.write_estimate(conn, client.app.state.bus, p, est, actor_type="agent", actor_id="x")
            except Exception:
                pass  # only the file write matters here
        finally:
            conn.close()
    path = discovery.estimate_path(repo)
    assert yaml.safe_load(path.read_text())["epics"][0]["title"] == "~"


def test_a_local_ref_is_expanded_again_for_the_fetcher(me, tmp_path, repo, monkeypatch):
    from moshpit.flow import sources
    local = me / "brief.md"
    local.write_text("a brief\n")
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.ok(f.post("/discovery/sources", {"kind": "link", "ref": str(local), "fetch": False}), 201)
        flow = client.app.state.flow
        items = sources.pending(repo)
        assert items[0]["ref"] == "~/brief.md"  # stored scrubbed
        assert str(local) in flow.fetch_prompt({"name": "Demo", "repo_path": str(repo)}, items)
        assert str(local) in sources.prompt_block(repo)
    assert privacy.expand_home("https://x.org/a") == "https://x.org/a"


def test_find_answer_matches_a_question_with_a_home_path(me, tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        conn = db.connect(client.app.state.db_path)
        try:
            q = f"Is {me}/data the source?"
            po.add(conn, {"id": "demo", "repo_path": str(repo)}, q, "Yes", by="human")
            conn.commit()
        finally:
            conn.close()
    assert po.find_answer(repo, q)["answer"] == "Yes"


@pytest.mark.parametrize("name,email,keep", [
    ("demo-po", "demo-po@noreply.invalid", True),
    ("bot", "bot@localhost", True),
    ("bot", "bot@users.noreply.example.org", False),
    ("bot", "1234+alex@users.noreply.github.com", False),
    ("bot", "bot@example.com", False),
    ("demo-po", "", False),
    ("Alex Smith", "x@noreply.invalid", False),
])
def test_local_identity_is_kept_only_when_neutral(me, name, email, keep):
    assert (privacy.git_identity_args(name, email) == []) is keep


def test_git_env_drops_identity_variables():
    env = privacy.git_env({"PATH": "/usr/bin", "GIT_AUTHOR_NAME": "Alex Smith", "GIT_AUTHOR_EMAIL": "alex@example.com",
                           "GIT_COMMITTER_NAME": "Alex Smith", "GIT_COMMITTER_EMAIL": "alex@example.com",
                           "EMAIL": "alex@example.com", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.email",
                           "GIT_CONFIG_VALUE_0": "alex@example.com", "GIT_CONFIG_PARAMETERS": "'user.name'='Alex Smith'"})
    assert env == {"PATH": "/usr/bin", "GIT_NO_REPLACE_OBJECTS": "1",
                   "GIT_LITERAL_PATHSPECS": "1", "GIT_NO_LAZY_FETCH": "1",
                   "GIT_ALLOW_PROTOCOL": "", "MOSHPIT_OFF": "false", "MOSHPIT_DIRTY": "dirty",
                   "GIT_CONFIG_GLOBAL": "/dev/null", **privacy.NO_LFS_DOWNLOAD,
                   "GIT_SSH_COMMAND": "/bin/false"}  # no identity; replace objects off; paths literal; no network


def test_identity_env_in_moshpit_process_does_not_reach_commits(me, tmp_path, monkeypatch):
    from moshpit.flow import gitio
    repo = tmp_path / "envrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(k, "Alex Smith")
    for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "alex@example.com")
    (repo / "a.txt").write_text("x")
    assert gitio.commit_paths(repo, ["a.txt"], "add a")
    log = subprocess.run(["git", "-C", str(repo), "log", "--format=%an %ae %cn %ce"], capture_output=True, text=True,
                         env=privacy.git_env()).stdout
    assert "Alex" not in log and "alex@example.com" not in log


def _personal_env(monkeypatch):
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(k, "Alex Smith")
    for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "alex@example.com")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.email")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "alex@example.com")


def _log(repo):
    return subprocess.run(["git", "-C", str(repo), "log", "--all", "--format=%an %ae %cn %ce"], capture_output=True,
                          text=True, env=privacy.git_env()).stdout


def test_git_init_and_gates_commit_ignore_identity_env(me, tmp_path, monkeypatch):
    from moshpit import template
    from moshpit.gates import autonomy
    _personal_env(monkeypatch)
    repo = tmp_path / "initrepo"
    template.git_init(repo, "demo")
    (repo / ".moshpit").mkdir()
    (repo / ".moshpit" / "gates.yaml").write_text("autonomy: manual\n")
    assert autonomy._commit_gates_file(repo, "main", "autonomous")
    log = _log(repo)
    assert log.strip() and "Alex" not in log and "alex@example.com" not in log


def test_merge_check_ignores_identity_env(me, tmp_path, monkeypatch):
    from moshpit import template
    from moshpit import gitsafe
    from moshpit.flow import checks
    repo = tmp_path / "mrepo"
    template.git_init(repo, "demo")
    wts = tmp_path / "wts"
    wts.mkdir()
    wt = wts / "T-1"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "task/T-1", str(wt)], check=True,
                   env=privacy.git_env())
    (wt / "f.txt").write_text("x")
    subprocess.run(["git", "-C", str(wt), "add", "f.txt"], check=True, env=privacy.git_env())
    subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-qm", "f"],
                   check=True, env=privacy.git_env())
    _personal_env(monkeypatch)
    seen = {}
    real_run = subprocess.run

    def spy(cmd, *a, **kw):
        if isinstance(cmd, list) and "merge" in cmd:
            seen["env"] = kw.get("env")
        return real_run(cmd, *a, **kw)
    monkeypatch.setattr(gitsafe.subprocess, "run", spy)
    out = checks.merged_with_main({"repo_path": str(repo), "main_branch": "main"},
                                  {"id": "T-1", "branch": "task/T-1", "worktree_path": str(wt)}, test=None)
    assert out["ok"], out
    env = seen["env"]
    assert env is not None and not any(k.startswith(("GIT_AUTHOR", "GIT_COMMITTER")) for k in env)
    assert "GIT_CONFIG_PARAMETERS" not in env
    assert not [v for k, v in env.items() if k.startswith("GIT_CONFIG_KEY_") and v.startswith("user.")]
    lfs = {k: v for k, v in privacy.NO_LFS_DOWNLOAD.items() if k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
    assert lfs and all(env[k] == v for k, v in lfs.items())  # moshpit's own entries are in force


def test_exception_name_table():
    import builtins
    # every built-in exception class is recognised: by its suffix, or by the explicit table
    for name in dir(builtins):
        cls = getattr(builtins, name)
        if isinstance(cls, type) and issubclass(cls, BaseException):
            assert privacy._exception_name(name), name
            assert privacy._exception_name("pkg." + name), name
            if not name.endswith(privacy._NAME_SUFFIX):
                assert privacy.BUILTIN_EXCEPTIONS[name] is cls
    for name, cls in privacy.BUILTIN_EXCEPTIONS.items():
        assert getattr(builtins, name) is cls
    # a name that is not an exception is refused, whatever it is in builtins
    for name in ("exec", "open", "__import__", "eval", "compile", "print", "len", "int", "object", "type",
                 "__builtins__", "Unknown", "", "x" * 41):
        assert not privacy._exception_name(name), name


ESCAPES = ["\\n", "\\t", "\\x0a", "\\303\\266", "%20", "%3D"]
TOKENS = ["ghp_", "glpat-", "gldt-", "glrt-", "xoxb-", "xapp-", "sk-"]  # FAKE, joined with a rest below


@pytest.mark.parametrize("start", TOKENS)
def test_a_token_right_after_an_escape_is_hidden(start):
    """The text of an error is often the repr of something: a line break in it is a backslash and an n."""
    token = start + "a1" * 10
    assert {e: privacy.safe_text(f"x{e}{token} y") for e in ESCAPES} == {e: f"x{e}<secret> y" for e in ESCAPES}


@pytest.mark.parametrize("start", ["AKIA", "AIza", "sk_live_"])
def test_the_keys_only_a_project_file_holds_are_hidden_after_an_escape_too(start):
    key = start + {"AKIA": "A1" * 8, "AIza": "a-" * 15}.get(start, "a1" * 10)
    assert key not in privacy.safe_text(f"x\\n{key} y", secrets=True)


def test_words_that_end_like_the_start_of_a_key_stay():
    text = "task-force-of-nine disk-usage-report risk-assessment sk-learn"
    assert privacy.safe_text(text) == text


@pytest.mark.parametrize("text, shown", [
    ("Set `NODE_ENV=production`, then `DRY_RUN=1`.", "Set `NODE_ENV=<secret>`, then `DRY_RUN=<secret>`."),
    ("(`UPTIME_KUMA_IS_CONTAINER=1`): **`RELEASE_BASE_BRANCH=master`**",
     "(`UPTIME_KUMA_IS_CONTAINER=<secret>`): **`RELEASE_BASE_BRANCH=<secret>`**"),
    ("`DRY_RUN=`, which reads `RELEASE_VERSION`", "`DRY_RUN=`, which reads `RELEASE_VERSION`"),
    ("`NODE_ENV=` exposes port `3001`", "`NODE_ENV=` exposes port `3001`"),
    ("`NODE_ENV=production node server.js`", "`NODE_ENV=<secret> node server.js`"),
], ids=["a value", "marks around the span", "no value before a comma", "no value before a space", "a command"])
def test_an_env_name_in_a_code_span_keeps_the_text_after_the_span(text, shown):
    assert privacy.safe_text(text, secrets=True) == shown
    assert privacy.hide_secrets(text) == shown


@pytest.mark.parametrize("text, shown", [
    ("DB_SEED=ab`cd ok", "DB_SEED=<secret> ok"),
    ("`DB_SEED=ab`cd ok", "`DB_SEED=<secret> ok"),
    ("`DB_SEED=`cd9` ok", "`DB_SEED=<secret> ok"),
    ('`DB_SEED="ab` cd" ok', "`DB_SEED=<secret> ok"),
    ("`DB_SEED='ab` cd' ok", "`DB_SEED=<secret> ok"),
    ("`DB_SEED=ab\\` cd", "`DB_SEED=<secret> cd"),
    ("``DB_SEED=` cd9` ok", "``DB_SEED=<secret> ok"),
    ("DB_SEED=`ab cd` ok", "DB_SEED=<secret> ok"),
    ("DB_SEED=ab`, ok", "DB_SEED=<secret> ok"),
], ids=["a backtick inside, no span", "a backtick inside, in a span", "a backtick-quoted value in a span",
        "a double quote in a span", "a single quote in a span", "a backslash in a span", "a double backtick span",
        "a backtick-quoted value", "a backtick at the end, no span"])
def test_an_env_value_that_only_looks_like_the_end_of_a_code_span_stays_hidden(text, shown):
    assert privacy.safe_text(text, secrets=True) == shown
