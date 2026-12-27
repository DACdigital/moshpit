import json
import os
import subprocess

import pytest

from moshpit.flow.attach import MAX_PARTS, PART_CHARS, inventory, read_state
from moshpit.gates.errors import GateError

# FAKE values: the inventory must never repeat one
FAKE = "FAKE-value-that-must-not-show"


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def _write(repo, files):
    for name, text in files.items():
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text if isinstance(text, bytes) else text.encode())


def _repo(path, files, message="first commit"):
    path.mkdir(exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _write(path, files)
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", message)
    return path


def _all(repo):
    return "\n".join(inventory(repo))


def _section(text, title):
    return text.split(f"## {title}\n", 1)[1].split("\n## ", 1)[0]


def test_state_of_a_clean_repo_with_no_upstream(tmp_path):
    repo = _repo(tmp_path / "r", {"a.py": "x = 1\n"})
    assert read_state(repo) == {"branch": "main", "commit": _git(repo, "rev-parse", "HEAD"), "upstream": None,
                                "ahead": None, "behind": None, "last_fetch": None, "changed": [], "untracked": []}


def test_state_counts_commits_against_the_upstream_and_dates_the_last_fetch(tmp_path):
    origin = _repo(tmp_path / "origin", {"a": "1\n"})
    repo = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
    _write(origin, {"a": "2\n"})
    _git(origin, "commit", "-qam", "second")
    before = read_state(repo)
    assert (before["upstream"], before["ahead"], before["behind"]) == ("origin/main", 0, 0)  # nothing was fetched
    _git(repo, "fetch", "-q")
    os.utime(repo / ".git" / "FETCH_HEAD", (0, 86_400))
    _write(repo, {"b": "local\n"})
    _git(repo, "add", "b")
    _git(repo, "commit", "-qm", "mine")
    after = read_state(repo)
    assert (after["ahead"], after["behind"], after["last_fetch"]) == (1, 1, "1970-01-02T00:00:00+00:00")


def test_state_names_changed_and_untracked_files_and_leaves_the_index_alone(tmp_path):
    repo = _repo(tmp_path / "r", {"kept": "1\n", "edited": "1\n", "gone": "1\n", "same": "1\n"})
    _write(repo, {"edited": "2\n", "new/one": "x\n", "odd\nname": "x\n", "staged": "x\n"})
    _git(repo, "add", "staged")
    (repo / "gone").unlink()
    os.utime(repo / "same", (0, 0))  # a plain `git status` would rewrite the index for this
    index = (repo / ".git" / "index").read_bytes()
    state = read_state(repo)
    assert state["changed"] == ["edited", "gone", "staged"]
    assert state["untracked"] == ["new/", "odd\\nname"]
    assert (repo / ".git" / "index").read_bytes() == index


def test_state_of_a_detached_head_has_no_branch(tmp_path):
    repo = _repo(tmp_path / "r", {"a": "1\n"})
    _git(repo, "checkout", "-q", "--detach")
    assert read_state(repo)["branch"] is None


@pytest.mark.parametrize("make", ["plain folder", "subfolder", "no commit", "linked git dir"])
def test_only_the_top_of_a_repository_with_a_commit_is_read(tmp_path, make):
    repo = _repo(tmp_path / "r", {"sub/a": "1\n"})
    if make == "plain folder":
        target = tmp_path / "plain"
        target.mkdir()
    elif make == "subfolder":
        target = repo / "sub"
    elif make == "no commit":
        target = tmp_path / "empty"
        target.mkdir()
        _git(target, "init", "-q")
    else:
        target = tmp_path / "linked"
        target.mkdir()
        (target / ".git").symlink_to(repo / ".git")
    for call in (read_state, inventory):
        with pytest.raises(GateError) as e:
            call(target)
        assert e.value.code == "NOT_READABLE_REPO"


def test_inventory_lists_the_committed_files_with_line_counts(tmp_path):
    (tmp_path / "outside").write_text(f"{FAKE}\n")
    repo = _repo(tmp_path / "r", {"src/app.py": "a\nb\nc\n", "logo.bin": b"\0\1\2", "odd\n## Commits": "x\n"})
    (repo / "way-out").symlink_to(tmp_path / "outside")
    _git(repo, "add", "way-out")
    _git(repo, "commit", "-qm", "link")
    _write(repo, {"untracked.py": "x\n", "src/app.py": "a\n"})
    text = _all(repo)
    files = _section(text, "Files (lines)").splitlines()
    assert "src/app.py (3)" in files  # the committed file, not the edited one
    assert "logo.bin (binary)" in files and "way-out (link, not read)" in files
    assert "odd\\n## Commits (1)" in files and text.count("\n## Commits") == 1
    assert "untracked.py" not in text and FAKE not in text
    assert _git(repo, "rev-parse", "HEAD") in inventory(repo)[0]


def test_inventory_reads_manifests_and_ci_steps(tmp_path):
    repo = _repo(tmp_path / "r", {
        "package.json": json.dumps({"scripts": {"test": "vitest run", "up": f"TOKEN={FAKE} ./up"},
                                    "dependencies": {"react": "^18.0.0"}}),
        "svc/pyproject.toml": '[project]\nname = "svc"\ndependencies = ["fastapi>=0.1"]\n[project.scripts]\ns = "a:b"\n',
        "broken/package.json": "{",
        "deep/package.json": "[" * 100_000,
        "odd/package.json": '{"scripts": [1], "dependencies": "x"}',
        "Makefile": "all:\n",
        ".github/workflows/ci.yml": "jobs:\n  unit:\n    env:\n      CI_DB_URL: " + FAKE + "\n    steps:\n"
                                    "      - uses: actions/checkout@v4\n      - uses: a/pinned@" + "1" * 40 + "\n"
                                    "      - run: |\n          # a comment\n          uv sync\n"
                                    f"          PASSWORD={FAKE} make test\n",
        ".gitlab-ci.yml": "build:\n  variables:\n    GL_NAME: " + FAKE + "\n  script:\n    - cargo build\n",
        ".github/workflows/bad.yml": "a: [",
    })
    text = _all(repo)
    manifests, ci = _section(text, "Manifests"), _section(text, "CI")
    for line in ("script test: vitest run", "dependency react ^18.0.0", "dependency fastapi>=0.1", "script s: a:b",
                 "Makefile", "broken/package.json: cannot be parsed", "deep/package.json: cannot be parsed"):
        assert line in manifests, line
    for line in ("job unit", "uses actions/checkout@v4", "uv sync", "job build", "cargo build",
                 ".github/workflows/bad.yml: cannot be parsed"):
        assert line in ci, line
    assert "uses a/pinned\n" in ci and "a comment" not in ci
    names = _section(text, "Environment variable names")
    assert "CI_DB_URL" in names and "GL_NAME" in names
    assert FAKE not in text


def test_inventory_gives_names_of_environment_variables_and_never_opens_env_files(tmp_path):
    repo = _repo(tmp_path / "r", {
        "app.py": f'import os\nos.environ.get("PY_GET", "{FAKE}")\nos.environ["PY_ITEM"]\nos.getenv("PY_GETENV")\n',
        "web.ts": "process.env.NODE_NAME; import.meta.env.VITE_NAME\n",
        "d.yml": "x: ${{ secrets.CI_SECRET }}\n",
        ".env": f"os.getenv('FROM_DOTENV') {FAKE}\n",
        "conf/prod.env": "process.env.FROM_ENV_FILE\n",
        ".env.example/package.json": json.dumps({"scripts": {"x": FAKE}}),
    })
    names = _section(_all(repo), "Environment variable names")
    for name in ("PY_GET (app.py)", "PY_ITEM", "PY_GETENV", "NODE_NAME (web.ts)", "VITE_NAME", "CI_SECRET"):
        assert name in names, name
    assert "FROM_" not in names and FAKE not in _all(repo)


def test_inventory_lists_commit_subjects_and_instruction_files_but_not_their_text(tmp_path):
    repo = _repo(tmp_path / "r", {"CLAUDE.md": FAKE, "sub/AGENTS.md": FAKE, ".claude/skills/x/SKILL.md": FAKE,
                                  ".cursorrules": FAKE, ".github/copilot-instructions.md": FAKE, "README.md": "r\n"},
                 message=f"Add the thing, password={FAKE}")
    text = _all(repo)
    assert "Add the thing" in _section(text, "Commits") and FAKE not in text
    assert _section(text, "Instruction files").split() == [
        ".claude/skills/x/SKILL.md", ".cursorrules", ".github/copilot-instructions.md", "CLAUDE.md", "sub/AGENTS.md"]


def test_inventory_comes_in_parts_and_says_what_it_left_out(tmp_path):
    repo = _repo(tmp_path / "r", {"a": "1\n"})
    blob = _git(repo, "rev-parse", "HEAD:a")
    listed = "".join(f"100644 {blob}\td/{'n' * 180}{i:05}\n" for i in range(2000))
    subprocess.run(["git", "-C", str(repo), "update-index", "--index-info"], input=listed, text=True, check=True)
    _git(repo, "commit", "-qm", "many")
    parts = inventory(repo)
    assert len(parts) == MAX_PARTS and all(len(p) <= PART_CHARS for p in parts)
    shown = sum(p.count("n" * 180) for p in parts)
    assert 0 < shown < 2000
    assert parts[-1].splitlines()[-1] == f"... {2000 - shown} more lines not listed"  # `a` sorts before the folder


def test_inventory_does_not_parse_links_or_huge_files_and_cuts_long_lines(tmp_path):
    (tmp_path / "outside.json").write_text(json.dumps({"scripts": {"x": "OUTSIDE"}}))
    repo = _repo(tmp_path / "r", {
        "big/package.json": json.dumps({"scripts": {"x": "BIG", "pad": "p " * 120_000}}),
        "long/package.json": json.dumps({"scripts": {"x": "w " * 1000}})})
    (repo / "package.json").symlink_to(tmp_path / "outside.json")
    _git(repo, "add", "package.json")
    _git(repo, "commit", "-qm", "link")
    manifests = _section(_all(repo), "Manifests")
    assert "OUTSIDE" not in manifests and "BIG" not in manifests
    assert "big/package.json: too large, not read" in manifests
    assert max(map(len, manifests.splitlines())) == 300


def test_reading_starts_no_program_of_the_repository_and_ignores_its_output_settings(tmp_path):
    repo = _repo(tmp_path / "r", {"a.py": 'os.getenv("SEEN_NAME")\n'})
    marker = tmp_path / "ran"
    program = tmp_path / "program.sh"
    program.write_text(f"#!/bin/sh\ntouch {marker}\n")
    program.chmod(0o755)
    for key, value in (("core.fsmonitor", str(program)), ("diff.external", str(program)), ("grep.column", "true"),
                       ("grep.lineNumber", "true"), ("color.ui", "always")):
        _git(repo, "config", key, value)
    _write(repo, {"a.py": 'os.getenv("SEEN_NAME")\n# edited\n'})
    assert read_state(repo)["changed"] == ["a.py"]
    text = _all(repo)
    assert "SEEN_NAME (a.py)" in text and "a.py (1)" in text and "\x1b" not in text
    assert not marker.exists()


def test_a_git_command_that_fails_is_an_error_and_not_an_empty_answer(tmp_path):
    repo = _repo(tmp_path / "r", {"a": "1\n"})
    _git(repo, "config", "grep.threads", "nonsense")  # git grep stops on it
    with pytest.raises(GateError) as e:
        inventory(repo)
    assert (e.value.code, e.value.message) == ("GIT_FAILED", "git grep failed")
    (repo / ".git" / "index").write_bytes(b"not an index")
    with pytest.raises(GateError) as e:
        read_state(repo)
    assert (e.value.code, e.value.message) == ("GIT_FAILED", "git status failed")


@pytest.mark.parametrize("name", [os.fsdecode(b"caf\xe9"), "a\u2028", "b\u0085c"])
def test_state_reads_a_branch_and_an_upstream_with_an_odd_name(tmp_path, name):
    repo = _repo(tmp_path / "r", {"a": "1\n"})
    shown = name.encode("unicode_escape").decode() if name.isprintable() is False else name
    _git(repo, "checkout", "-q", "-b", name)
    state = read_state(repo)
    assert (state["branch"], state["upstream"]) == (shown, None)
    _git(repo, "checkout", "-q", "-b", "mine", "--track", name)
    assert read_state(repo)["upstream"] == shown


@pytest.mark.parametrize("tag", ["main", "origin/main"])
def test_a_tag_with_the_name_of_a_branch_does_not_change_the_names(tmp_path, tag):
    origin = _repo(tmp_path / "origin", {"a": "1\n"})
    repo = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
    _git(repo, "tag", tag)
    state = read_state(repo)
    assert (state["branch"], state["upstream"]) == ("main", "origin/main")
