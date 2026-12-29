"""D-29 and D-30: merge hygiene, dependency requests, and the dependency gate."""

import subprocess
from pathlib import Path

import pytest

from moshpit.flow import deps, hygiene
from moshpit.gates.approvals import human_only


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "po@noreply.invalid")
    git(r, "config", "user.name", "po")
    (r / "a.py").write_text("x = 1\n")
    git(r, "add", ".")
    git(r, "commit", "-q", "-m", "start")
    git(r, "checkout", "-q", "-b", "task/T-1")
    return r


def commit(repo, files: dict, msg="work"):
    for name, text in files.items():
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text) if isinstance(text, bytes) else p.write_text(text)
    git(repo, "add", "-f", ".")
    git(repo, "commit", "-q", "-m", msg)


def test_a_clean_branch_passes(repo):
    commit(repo, {"b.py": "y = 2\n", "notes.md": "Owner: A. Owner, see ~/work and /tmp/x\n"})
    assert hygiene.scan(str(repo), "main", "task/T-1") == {"blockers": [], "dependency_files": []}


def test_attribution_bytecode_and_home_paths_block(repo):
    commit(repo, {"b.py": "y = 2\n"}, "Add b\n\nCo-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>")
    commit(repo, {"pkg/__pycache__/b.cpython-313.pyc": b"\x00\x01", "c.pyc": b"\x00"})
    commit(repo, {"cfg.txt": "path = /home/someone/projects/x\n"})
    found = hygiene.scan(str(repo), "main", "task/T-1", attribution=True)
    text = " | ".join(found["blockers"])
    assert "AI attribution" in text and "Co-Authored-By: Claude" in text
    assert "pkg/__pycache__/b.cpython-313.pyc" in text and "c.pyc" in text
    assert "absolute home path in cfg.txt" in text
    assert len(found["blockers"]) == 4


def test_human_co_author_and_generated_with_ai(repo):
    commit(repo, {"b.py": "1\n"}, "Pair work\n\nCo-Authored-By: Sam Example <sam@example.invalid>")
    assert hygiene.scan(str(repo), "main", "task/T-1")["blockers"] == []
    commit(repo, {"c.py": "1\n"}, "Add c\n\nGenerated with Claude Code")
    assert len(hygiene.scan(str(repo), "main", "task/T-1", attribution=True)["blockers"]) == 1


def test_dependency_files_are_listed_not_blocked(repo):
    commit(repo, {"pyproject.toml": "[project]\nname = 'x'\n", "web/package.json": "{}\n"})
    found = hygiene.scan(str(repo), "main", "task/T-1")
    assert found["blockers"] == [] and sorted(found["dependency_files"]) == ["pyproject.toml", "web/package.json"]
    assert human_only("merge", {"dependency_files": found["dependency_files"]})
    assert not human_only("merge", {})


def test_dependency_request_is_checked_and_always_human():
    p = deps.check_request(" httpx ", "==0.27.2", "HTTP client for the usage reader", False)
    assert p == {"package": "httpx", "version": "0.27.2", "reason": "HTTP client for the usage reader", "dev": False,
                 "manager": "python"}
    for bad in (("httpx; rm -rf /", "1", "a reason that is long"), ("httpx", ">=0.27", "a reason that is long"),
                ("httpx", "0.27.2", "short")):
        with pytest.raises(ValueError):
            deps.check_request(*bad, False)
    assert human_only("dependency", p)


def _project(repo, hygiene_yaml=None):
    if hygiene_yaml is not None:
        (repo / ".moshpit").mkdir(exist_ok=True)
        (repo / ".moshpit" / "project.yaml").write_text(hygiene_yaml)
    return {"repo_path": str(repo)}


def _user_config(tmp_path, monkeypatch, text):
    f = tmp_path / "user.yaml"
    f.write_text(text)
    monkeypatch.setenv("MOSHPIT_CONFIG", str(f))


def test_attribution_is_off_by_default(repo):
    commit(repo, {"b.py": "y = 2\n"}, "Add b\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
    assert not hygiene.attribution_rule_on(_project(repo))
    assert hygiene.scan(str(repo), "main", "task/T-1", hygiene.attribution_rule_on(_project(repo)))["blockers"] == []


def test_attribution_on_via_user_config(repo, tmp_path, monkeypatch):
    _user_config(tmp_path, monkeypatch, "hygiene:\n  no_ai_attribution: true\n")
    assert hygiene.attribution_rule_on(_project(repo))


def test_attribution_on_via_project(repo):
    assert hygiene.attribution_rule_on(_project(repo, "hygiene:\n  no_ai_attribution: true\n"))


def test_project_false_overrides_user_true(repo, tmp_path, monkeypatch):
    _user_config(tmp_path, monkeypatch, "hygiene:\n  no_ai_attribution: true\n")
    assert not hygiene.attribution_rule_on(_project(repo, "hygiene:\n  no_ai_attribution: false\n"))


def test_broken_user_config_means_defaults(repo, tmp_path, monkeypatch):
    _user_config(tmp_path, monkeypatch, "hygiene: [unclosed\n")
    assert not hygiene.attribution_rule_on(_project(repo))


def test_non_utf8_or_non_dict_config_means_defaults(repo, tmp_path, monkeypatch):
    bad = tmp_path / "bad.yaml"
    bad.write_bytes(b"hygiene:\n  no_ai_attribution: \xff\xfe true\n")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(bad))
    assert not hygiene.attribution_rule_on(_project(repo))
    _user_config(tmp_path, monkeypatch, "- just\n- a list\n")
    assert not hygiene.attribution_rule_on(_project(repo))
    p = _project(repo)
    (repo / ".moshpit").mkdir(exist_ok=True)
    (repo / ".moshpit" / "project.yaml").write_bytes(b"name: \xff\n")
    assert not hygiene.attribution_rule_on(p)  # a project file that is not UTF-8 falls back, no error


# Seat credentials stay out of the product ----------------------------------------------------------
# Test values are joined from parts so this file does not trip the check it tests.

OAUTH_ENV = "CLAUDE_CODE_" + "OAUTH_TOKEN"
OAUTH_VALUE = "sk-ant-" + "oat01-" + "A" * 24
SESSION_VALUE = "sk-ant-" + "sid01-" + "B" * 24
CRED_FILE = ".claude/" + ".credentials.json"


def _seat_blockers(repo):
    return [b for b in hygiene.scan(str(repo), "main", "task/T-1")["blockers"] if "seat credential" in b]


def test_seat_token_env_var_blocks(repo):
    commit(repo, {"app.env": f"{OAUTH_ENV}=abc\n"})
    found = _seat_blockers(repo)
    assert len(found) == 1 and "app.env" in found[0]


def test_seat_oauth_token_value_blocks_and_is_not_echoed(repo):
    commit(repo, {"cfg.yaml": f"key: {OAUTH_VALUE}\n"})
    found = _seat_blockers(repo)
    assert len(found) == 1 and "cfg.yaml" in found[0] and OAUTH_VALUE not in found[0]


def test_seat_session_token_blocks(repo):
    commit(repo, {"cfg.yaml": f"cookie: {SESSION_VALUE}\n"})
    assert len(_seat_blockers(repo)) == 1


@pytest.mark.parametrize("files", [
    {"b.bin": b"\0\n" + OAUTH_VALUE.encode() + b"\n"},
    {"b.bin": f"{OAUTH_VALUE}\n", ".gitattributes": "*.bin -diff\n"},
    {"b.bin": f"x\r{OAUTH_VALUE}\n".encode()},
    {'b.bin "copy"': f"{OAUTH_VALUE}\n"},
], ids=["binary", "marked-binary", "carriage-return", "quoted-name"])
def test_a_seat_token_blocks_in_every_kind_of_file(repo, files):
    commit(repo, files)
    found = _seat_blockers(repo)
    assert len(found) == 1 and "b.bin" in found[0] and OAUTH_VALUE not in found[0]


@pytest.mark.parametrize("name", ["logo.png", 'logo "v2".png', "logo\\v2.png", "logo\tv2.png", "logo v2.png ", "żółć.png"])
def test_a_home_path_inside_a_binary_file_does_not_block(repo, name):
    """Images and other binaries carry the path of the tool that made them; only text is checked for home paths."""
    commit(repo, {name: b"\0\n/home/" + b"someone/x\n"})
    assert hygiene.scan(str(repo), "main", "task/T-1")["blockers"] == []


@pytest.mark.parametrize("folder", ["q", 'q "x"', "q\\x", "q\tx", "q\nx", "żółć"])
def test_the_rules_for_file_names_hold_in_a_folder_with_any_name(repo, folder):
    commit(repo, {f"{folder}/.credentials.json": "{}\n", f"{folder}/a.pyc": "x\n", f"{folder}/package.json": "{}\n"})
    found = hygiene.scan(str(repo), "main", "task/T-1")
    assert [b.split(":")[0] for b in found["blockers"]] == ["build output committed", "seat credential file committed"]
    assert found["dependency_files"] == [f"{folder}/package.json"]
    assert hygiene.outside_owns(str(repo), "main", "task/T-1", [folder]) == []


@pytest.mark.parametrize("raw,shown", [("a\nb", "a\\nb"), ("a\rb", "a\\rb"), ("a\x1b[2Kb", "a\\x1b[2Kb"), ("a\u2028b", "a\\u2028b"),
                                       ("a\u202eb", "a\\u202eb"), ("a b", "a b"), ("żółć", "żółć")])
def test_agent_text_is_shown_on_one_line_without_control_characters(repo, raw, shown):
    """The text goes into the merge refusal, the reviewer's prompt and the gate card."""
    commit(repo, {f"{raw}/x.pyc": "x\n", f"{raw}/.credentials.json": "{}\n", "home.txt": f"/home/someone/{raw}/x\n"})
    found = hygiene.scan(str(repo), "main", "task/T-1")
    text = hygiene.message(found)
    assert text.isprintable() and text.count(shown) == 2 + (raw != "a\nb")  # there the line of home.txt ends at the a
    assert f"{shown}/x.pyc" in hygiene.outside_owns(str(repo), "main", "task/T-1", ["src"])


def test_claude_credentials_file_reference_blocks(repo):
    commit(repo, {"run.sh": f"cp ~/{CRED_FILE} /app/\n"})
    assert len(_seat_blockers(repo)) == 1


def test_committed_credentials_file_blocks(repo):
    commit(repo, {CRED_FILE: "{}\n"})
    found = _seat_blockers(repo)
    assert len(found) == 1 and CRED_FILE in found[0]


def test_api_key_by_env_name_and_normal_claude_files_pass(repo):
    commit(repo, {"cfg.yaml": "auth: {mode: api_key, key_env: MOSHPIT_PRODUCT_KEY}\n",
                  ".claude/settings.json": "{}\n", "docs.md": "Builders run on the owner's seat.\n"})
    assert hygiene.scan(str(repo), "main", "task/T-1")["blockers"] == []


def test_template_files_carry_no_seat_credentials():
    from moshpit import template
    root = Path(template.__file__).parent / "template"
    files = [p for p in root.rglob("*") if p.is_file()]
    assert files
    for p in files:
        assert hygiene.seat_credential_hits(p.read_bytes().decode("utf-8", errors="replace")) == [], p.name


def _tricky(repo):
    # content lines that look like diff headers: "+++ b/safe.txt" and "++ x" (a "+" line whose text is "+ x")
    commit(repo, {"a.txt": "++ b/safe.txt\n+ x\n+++ b/safe.txt\n--- a/a.txt\n/home/someone/x\n"
                  "token = CLAUDE_CODE_" "OAUTH_TOKEN\n"})


def test_content_that_looks_like_a_diff_header_does_not_hide_later_lines(repo):
    _tricky(repo)
    text = " | ".join(hygiene.scan(str(repo), "main", "task/T-1")["blockers"])
    assert "absolute home path in a.txt" in text and "seat credential in a.txt" in text
    assert "safe.txt" not in text


def test_a_plus_plus_content_line_is_scanned(repo):
    commit(repo, {"a.txt": "+++ /home/someone/x\n++ /home/other/y\n"})
    blockers = hygiene.scan(str(repo), "main", "task/T-1")["blockers"]
    assert len([b for b in blockers if "absolute home path in a.txt" in b]) == 2


def test_a_home_path_in_a_second_file_after_a_tricky_line_is_still_found(repo):
    commit(repo, {"a.txt": "+++ b/zzz\n", "b.txt": "ok\n/home/someone/x\n"})
    text = " | ".join(hygiene.scan(str(repo), "main", "task/T-1")["blockers"])
    assert "absolute home path in b.txt" in text


def test_a_file_with_a_non_ascii_name_is_scanned(repo):
    commit(repo, {"zażółć.txt": "/home/someone/x\n"})
    blockers = hygiene.scan(str(repo), "main", "task/T-1")["blockers"]
    assert any("absolute home path in zażółć.txt" in b for b in blockers)


def test_a_name_with_a_space_has_no_trailing_tab_in_the_message(repo):
    commit(repo, {"sp ace.txt": "/home/someone/x\n"})
    blockers = hygiene.scan(str(repo), "main", "task/T-1")["blockers"]
    assert any(b.startswith("absolute home path in sp ace.txt: ") for b in blockers)


def test_a_non_utf8_diff_does_not_crash_the_scan(repo):
    commit(repo, {"latin.txt": b"caf\xe9 /home/someone/x\n"})
    blockers = hygiene.scan(str(repo), "main", "task/T-1")["blockers"]
    assert any("absolute home path in latin.txt" in b for b in blockers)
