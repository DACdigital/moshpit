import json
import os
import re
import subprocess

import pytest

from moshpit.flow.attach import LINE_CHARS, MAX_PARTS, PART_CHARS, existing_code, inventory, read_state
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
                                "ahead": None, "behind": None, "last_fetch": None, "changed": [], "untracked": [],
                                "github": False}


@pytest.mark.parametrize("url, expected", [
    ("https://github.com/acme/repo.git", True),
    ("git@github.com:acme/repo.git", True),
    ("ssh://git@github.com/acme/repo.git", True),
    ("https://user@github.com/acme/repo.git", True),
    ("https://user:pass@github.com/acme/repo.git", True),
    ("https://acme.github.com/acme/repo.git", True),
    ("https://gitlab.com/acme/repo.git", False),
    ("https://github.com.evil.test/acme/repo.git", False),
    ("/tmp/not-a-remote.git", False),
])
def test_the_state_says_when_the_upstream_is_on_github(tmp_path, url, expected):
    """A GitHub line may be shown only where it is known: the upstream's remote names a GitHub host, or nothing."""
    origin = _repo(tmp_path / "origin", {"a": "1\n"})
    repo = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
    _git(repo, "remote", "set-url", "origin", url)
    assert read_state(repo)["github"] is expected


def test_a_remote_without_a_url_does_not_make_the_state_say_github(tmp_path):
    origin = _repo(tmp_path / "origin", {"a": "1\n"})
    repo = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "--unset", "remote.origin.url"], check=True)
    state = read_state(repo)
    assert (state["upstream"], state["github"]) == ("origin/main", False)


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


def _many_files(repo, count):
    """`count` more files of the last commit, under a folder of long names."""
    blob = _git(repo, "rev-parse", "HEAD:a.py")
    listed = "".join(f"100644 {blob}\td/{'n' * 180}{i:05}\n" for i in range(count))
    subprocess.run(["git", "-C", str(repo), "update-index", "--index-info"], input=listed, text=True, check=True)
    _git(repo, "commit", "-qm", "many")


def _shown_names(said):
    """The file names the text shows, without the lines that say what was left out."""
    return [line for line in _section(said, "Files (lines)").splitlines() if not line.startswith(("... ", "("))]


def _scripts_repo(path, count, files):
    """A repository whose manifests fill a part: `count` scripts of 400 characters, which the text cuts to LINE_CHARS,
    plus `files`."""
    scripts = {f"s{i:04}": "x " * 200 for i in range(count)}
    return _repo(path, {"package.json": json.dumps({"scripts": scripts}), **files})


def test_the_file_names_are_there_even_when_the_manifests_fill_the_part(tmp_path):
    """A repository whose manifests alone are longer than one part: its file names still appear, in their own share of
    the part, the text still says that the front was cut, and the whole text still fits one part."""
    scripts = {"long": "y " * 400, **{f"s{i:04}": "x " * 120 for i in range(300)}}
    repo = _repo(tmp_path / "r", {"package.json": json.dumps({"scripts": scripts}),
                                  "a.py": "def add(a, b):\n    return a + b\n"})
    _many_files(repo, 2000)
    said = existing_code(repo)
    names = _shown_names(said)
    assert "## Files (lines)" in said and "a.py (2)" in said
    assert len(names) > 20  # the share holds many names, not the one that happens to fit
    assert max(map(len, said.splitlines())) <= LINE_CHARS  # the 800-character script is cut, not shown whole
    assert "Only the first part of the inventory is shown" in said  # the scripts were cut, not the names
    assert len(said) <= PART_CHARS


def test_the_file_list_says_plainly_how_many_names_were_left_out(tmp_path):
    repo = _repo(tmp_path / "r", {"a.py": "1\n"})
    _many_files(repo, 2000)
    said = existing_code(repo)
    names = _shown_names(said)
    left_out = re.search(r"\.\.\. (\d+) of (\d+) file names not listed", said)
    assert left_out, f"the text says how many names were left out: {said[-200:]}"
    assert (int(left_out.group(2)), int(left_out.group(1))) == (2001, 2001 - len(names)) and len(names) < 2001
    assert len(said) <= PART_CHARS
    assert said.startswith("Commit ")  # however long the file list, the front is still there


def test_a_short_file_list_does_not_cost_the_front_a_share_it_does_not_need(tmp_path):
    """A repository whose file list is two names: the whole inventory fits one part, so no manifest line is dropped to
    reserve a share the names do not need."""
    repo = _scripts_repo(tmp_path / "r", 80, {"a.py": "def add(a, b):\n    return a + b\n"})

    said = existing_code(repo)

    assert len(said) <= PART_CHARS
    assert "script s0079:" in said  # the last of the 80 scripts is there, not cut off by a reserved share
    assert "a.py (2)" in said
    assert "Only the first part of the inventory is shown" not in said and "not listed" not in said


def test_a_long_file_name_reserves_only_the_length_the_text_keeps(tmp_path):
    """File names longer than LINE_CHARS are cut in the text, so they reserve only the cut. Here 20 names of about 510
    characters, package.json, and a front of 68 scripts: the inventory fits one part with the cut names, and the uncut
    length must not drop the front."""
    repo = _scripts_repo(tmp_path / "r", 68, {f"{'d' * 250}/{'e' * 250}/f{i}.py": "x\n" for i in range(20)})

    said = existing_code(repo)
    names = _shown_names(said)

    assert len(said) <= PART_CHARS
    assert "script s0067:" in said  # the whole front is there
    assert len(names) == 21  # the 20 long names and package.json, none left out
    assert all(len(line) <= LINE_CHARS for line in names)
    assert "Only the first part of the inventory is shown" not in said and "not listed" not in said


def test_a_small_repository_lists_every_name_and_says_nothing_about_what_is_missing(tmp_path):
    repo = _repo(tmp_path / "r", {"README.md": "# r\n", "todo.py": "def add(a, b):\n    return a + b\n"})
    said = existing_code(repo)
    assert said.endswith("README.md (1)\ntodo.py (2)")
    assert "not listed" not in said and "Only the first part" not in said


def test_an_orphan_branch_with_files_says_one_plain_line(tmp_path):
    """An orphan branch holds files but has no commit to list: Discovery is told so in one plain line, with no path
    and no git output, instead of starting in silence."""
    repo = _repo(tmp_path / "r", {"todo.py": "def add(a, b):\n    return a + b\n"})
    _git(repo, "checkout", "-q", "--orphan", "other")

    said = existing_code(repo)

    assert said == "The existing code could not be listed."


def test_a_repository_whose_git_call_fails_says_one_plain_line(tmp_path):
    """`git grep` stops on a bad setting: the repository has files but cannot be listed, and the line says so without
    any git output."""
    repo = _repo(tmp_path / "r", {"a.py": "x = 1\n"})
    _git(repo, "config", "grep.threads", "nonsense")

    said = existing_code(repo)

    assert said == "The existing code could not be listed."


def test_an_unreadable_repository_with_no_files_says_nothing(tmp_path):
    """A fresh repository holds only its `.git`: there is no code to say anything of, and no files to point at."""
    empty = tmp_path / "empty"
    empty.mkdir()
    _git(empty, "init", "-q")

    assert existing_code(empty) is None


def test_a_folder_that_is_not_a_repository_says_nothing_even_with_files(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "todo.py").write_text("x\n")

    assert existing_code(plain) is None


@pytest.mark.parametrize("papers", [{"README.md": "# r\n"}, {".gitignore": "x\n"}, {".moshpit/state.json": "{}\n"}])
def test_a_fresh_repository_with_only_papers_says_nothing(tmp_path, papers):
    """A fresh repository whose uncommitted files are all papers holds no code, readable or not: silence, not the
    line."""
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    _git(fresh, "init", "-q")
    _write(fresh, papers)  # never committed and never added

    assert existing_code(fresh) is None


def test_an_orphan_branch_with_only_papers_says_nothing(tmp_path):
    """An orphan branch whose working tree holds only papers has no code to say anything of: silence, not the
    line."""
    repo = _repo(tmp_path / "r", {"README.md": "# r\n"})
    _git(repo, "checkout", "-q", "--orphan", "other")

    assert existing_code(repo) is None


def test_a_worktree_of_only_papers_says_nothing(tmp_path):
    """A worktree's `.git` is a file, not a folder, and git's own files are not working-tree files: a worktree whose
    files are all papers has no code to say anything of."""
    repo = _repo(tmp_path / "r", {"README.md": "# r\n"})
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "--detach", str(wt))

    assert existing_code(wt) is None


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
