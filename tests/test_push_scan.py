"""The credential scan of the commits a task push would send. Real git: a scratch repo whose commits are put in a real
mirror. Every credential here is FAKE and built from parts."""

import subprocess
from pathlib import Path

import pytest

from moshpit import gitsafe, mirror, privacy, push_scan
from tests.conftest import run_git

FAKE_TOKEN = "sk-ant-" + "oat01-" + "FAKE"
TOKEN = "seat token value"
CRED_FILE = ".credentials" + ".json"
SEAT_NAMES = {"variable": "CLAUDE_CODE_" + "OAUTH_TOKEN", "file": "see ~/.claude/" + CRED_FILE}  # names, not values


class Repo:
    """A scratch repo on `task`, one commit after `main`, and the mirror its commits are scanned in."""

    def __init__(self, tmp_path: Path) -> None:
        data = tmp_path / "data"
        data.mkdir(mode=0o700)
        self.mirror = mirror.create(data, "toy", "main", repo_path=None)
        self.dir = tmp_path / "work"
        self.dir.mkdir()
        self.git("init", "-q", "-b", "main")
        self.main = self.commit({"old.txt": "one\n"})
        self.git("checkout", "-q", "-b", "task")
        self.first = self.commit({"a.txt": "clean\n"})

    def git(self, *args: str) -> str:
        return run_git(self.dir, *args)

    def write(self, files: dict[str, str | bytes | None]) -> None:
        for name, content in files.items():
            p = self.dir / name
            p.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                p.unlink()
            else:
                p.write_bytes(content.encode() if isinstance(content, str) else content)
        self.git("add", "-A")

    def commit(self, files: dict[str, str | bytes | None], message: str = "work") -> str:
        self.write(files)
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def raw_commit(self, headers: bytes, message: bytes) -> str:
        """A commit object written byte by byte on top of the task branch."""
        tree = self.git("rev-parse", "HEAD^{tree}")
        body = f"tree {tree}\nparent {self.first}\nauthor t <t@t> 1 +0000\ncommitter t <t@t> 1 +0000\n".encode()
        r = subprocess.run(["git", "-C", str(self.dir), "hash-object", "-t", "commit", "-w", "--literally", "--stdin"],
                           input=body + headers + b"\n" + message, capture_output=True, check=True)
        sha = r.stdout.decode().strip()
        self.git("reset", "-q", "--soft", sha)
        return sha

    def scan(self, **kw: int) -> push_scan.Hit | None:
        head = self.git("rev-parse", "HEAD")
        main = self.git("rev-parse", "main")
        subprocess.run(["git", "-C", str(self.mirror), "-c", "protocol.file.allow=always", "fetch", "-q", "--no-tags",
                        str(self.dir), f"+{head}:refs/heads/task/a", f"{main}:refs/heads/main"], check=True,
                       capture_output=True)
        return push_scan.find_credential(self.mirror, main, head, **kw)


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def test_clean_commits_have_no_hit(repo):
    repo.commit({"b.txt": "more\n"})
    assert repo.scan() is None


def test_a_branch_with_nothing_new_has_no_hit(repo):
    repo.git("checkout", "-q", "main")
    assert repo.scan() is None


@pytest.mark.parametrize("text", [FAKE_TOKEN, "sk-ant-" + "sid01-" + "FAKE"], ids=["oauth", "session"])
def test_each_seat_token_in_an_added_line_is_found_and_not_echoed(repo, text):
    sha = repo.commit({"b.txt": f"x = '{text}'\n"})
    assert repo.scan() == (TOKEN, sha)


# Every key is FAKE and joined here, so this file has none. (kind, prefix, the shortest rest that is a key)
KEYS = {
    "private key": ("private key", "-----BEGIN ", "PRIVATE KEY-----"),
    "private key rsa": ("private key", "-----BEGIN RSA ", "PRIVATE KEY-----"),
    "private key openssh": ("private key", "-----BEGIN OPENSSH ", "PRIVATE KEY-----"),
    "private key pgp": ("private key", "-----BEGIN PGP ", "PRIVATE KEY BLOCK-----"),
    **{f"github {p}": ("GitHub token", p, "a1" * 15) for p in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_")},
    **{f"gitlab {p}": ("GitLab token", p, "a-" * 10) for p in ("glpat-", "gldt-", "glrt-")},
    **{f"slack {p}": ("Slack token", p, "12345-" * 5) for p in ("xoxb-", "xapp-")},
    "aws": ("AWS access key", "AKIA", "A1" * 8),
    "aws session": ("AWS access key", "ASIA", "A1" * 8),
    "google": ("Google API key", "AIza", "a-" * 15),
    "stripe": ("Stripe live key", "sk_live_", "a1" * 10),
    "stripe restricted": ("Stripe live key", "rk_live_", "a1" * 10),
    "api": ("API key (sk-)", "sk-", "a1" * 10),
    "api project": ("API key (sk-)", "sk-" + "proj-x-", "a_" * 10),
}


@pytest.mark.parametrize("kind,prefix,rest", KEYS.values(), ids=KEYS)
def test_each_key_shape_is_found_from_its_shortest_length_on(repo, kind, prefix, rest):
    clean = f"x = '{prefix}'\ny = '{prefix}{rest[:-1]}'\nz = r'{prefix}[A-Za-z0-9]{{36}}'\n"
    repo.commit({"b.txt": clean})
    assert repo.scan() is None
    sha = repo.commit({"b.txt": f"{clean}k = '{prefix}{rest}'\n"})
    repo.commit({"b.txt": clean})
    assert repo.scan() == (kind, sha)


# What stands right before a key in a JSON or env string, a URL, or a file name git prints with escapes.
ESCAPES = ["\\n", "\\r", "\\t", "\\0", "\\x0a", "\\u000a", "\\303\\266", "%20", "%3D", "%0a"]


@pytest.mark.parametrize("kind,prefix,rest", KEYS.values(), ids=KEYS)
def test_a_key_right_after_an_escape_is_found(kind, prefix, rest):
    assert {e: push_scan._hits(f'"a": "x{e}{prefix}{rest}"') for e in ESCAPES} == dict.fromkeys(ESCAPES, [kind])


@pytest.mark.parametrize("kind,prefix,rest", KEYS.values(), ids=KEYS)
def test_a_role_text_with_a_key_the_scan_finds_cannot_be_saved(kind, prefix, rest):
    """Else moshpit commits the text, and no branch with that commit can be pushed or merged."""
    letters = "".join(c if not c.isdigit() else "b" for c in rest) if kind != "AWS access key" else rest
    texts = [f"one\n{lead}{prefix}{end}" for end in (rest, letters) for lead in ("", "x ", "x", *(f"x{e}" for e in ESCAPES))
             if push_scan._hits(f"{lead}{prefix}{end}")]
    assert len(texts) >= 2 * (len(ESCAPES) + 2)
    assert {t: privacy.secret_line(t) for t in texts} == dict.fromkeys(texts, 2)


def test_a_key_in_a_json_string_and_after_an_odd_letter_in_a_file_name_is_found(repo):
    kind, prefix, rest = KEYS["private key"]
    sha = repo.commit({"b.json": f'{{"tls": "cert\\n{prefix}{rest}\\nMII"}}\n'})
    assert repo.scan() == (kind, sha)
    repo.git("reset", "-q", "--hard", repo.first)
    kind, prefix, rest = KEYS["api"]
    sha = repo.commit({f"ö{prefix}{rest}.txt": "x\n"})
    assert repo.scan() == (kind, sha)


def test_a_key_in_the_message_or_a_file_name_is_found(repo):
    _, prefix, rest = KEYS["gitlab glpat-"]
    sha = repo.commit({}, message=f"use {prefix}{rest}")
    assert repo.scan() == ("GitLab token", sha)
    repo.git("reset", "-q", "--hard", repo.first)
    sha = repo.commit({f"{prefix}{rest}.txt": "x\n"})
    assert repo.scan() == ("GitLab token", sha)


# Names and words that end like the start of a key, some longer than a key.
NAMES = ["test_highs_and_lows_are_reported_for_each_sensor", "weighs_the_parcel_before_it_leaves_the_hall",
         "laughs_" + "a1" * 18, "task_live_progress_updates_count", "disk_live_usage_percent_total",
         "network_live_status_of_each_node", "wxapp-component-library-for-mini-programs",
         "maxapp-settings-page-for-the-second-user", "task-" + "a1" * 20, "disk-" + "a1" * 20]


@pytest.mark.parametrize("name", NAMES)
def test_a_name_that_ends_like_the_start_of_a_key_is_no_key(name):
    text = f"def {name}(): ..."
    assert (push_scan._hits(text), privacy.secret_line(text)) == ([], None)
    assert privacy.safe_text(name) == name


def test_normal_source_text_has_no_key(repo):
    repo.commit({"b.txt": "\n".join([
        "import sklearn  # sk-learn", *NAMES, "class='sk-loading-spinner-container-wide-screen'", "task-" + "a1" * 20, "disk-" + "a1" * 20, "20sk-" + "a1" * 20,
        "password = os.environ['DB_PASSWORD']", "token: ${{ secrets.DEPLOY }}", "sha512-" + "Ab1" * 28 + "==",
        "f" * 40, "-----BEGIN " + "PUBLIC KEY-----", "-----BEGIN " + "CERTIFICATE-----", "A" * 5000]) + "\n"})
    assert repo.scan() is None


def test_a_credential_that_a_later_commit_removes_is_found(repo):
    sha = repo.commit({"b.txt": f"{FAKE_TOKEN}\n"})
    repo.commit({"b.txt": None})
    repo.commit({"c.txt": "clean\n"})
    assert repo.scan() == (TOKEN, sha)


HIDDEN_CONTENT = {
    "after a NUL byte": b"\0\0\n" + FAKE_TOKEN.encode() + b"\n",
    "after a carriage return": b"x\r" + FAKE_TOKEN.encode() + b"\n",
    "after a form feed": b"x\x0c" + FAKE_TOKEN.encode() + b"\n",
    "in bytes that are not UTF-8": b"\xff\xfe" + FAKE_TOKEN.encode() + b"\n",
    "without a line end": FAKE_TOKEN.encode(),
    "after lines like a diff": f"diff --git a/x b/x\ndeleted file mode 100644\n@@ x\n-- \n{'a' * 40}\n{FAKE_TOKEN}\n".encode(),
}


@pytest.mark.parametrize("content", HIDDEN_CONTENT.values(), ids=HIDDEN_CONTENT.keys())
def test_file_content_cannot_hide_a_credential(repo, content):
    sha = repo.commit({"b.bin": content})
    assert repo.scan() == (TOKEN, sha)


def test_an_attributes_file_cannot_hide_a_credential(repo):
    sha = repo.commit({".gitattributes": "* -diff binary\n", "b.txt": f"{FAKE_TOKEN}\n"})
    assert repo.scan() == (TOKEN, sha)


def test_a_credential_in_the_message_is_found(repo):
    sha = repo.commit({}, message=f"use {FAKE_TOKEN}")
    assert repo.scan() == (TOKEN, sha)


HIDDEN_IN_COMMIT = {
    "a declared encoding": (b"encoding UTF-16\n", FAKE_TOKEN.encode() + b"\n"),
    "after a NUL in the message": (b"", b"x\0" + FAKE_TOKEN.encode() + b"\n"),
    "an extra header": (b"note " + FAKE_TOKEN.encode() + b"\n", b"x\n"),
}


@pytest.mark.parametrize("headers,message", HIDDEN_IN_COMMIT.values(), ids=HIDDEN_IN_COMMIT.keys())
def test_the_commit_object_cannot_hide_a_credential(repo, headers, message):
    sha = repo.raw_commit(headers, message)
    assert repo.scan() == (TOKEN, sha)


def test_a_file_name_is_scanned_also_for_an_empty_file(repo):
    sha = repo.commit({f"{FAKE_TOKEN}.txt": ""})
    assert repo.scan() == (TOKEN, sha)


def test_removing_what_main_already_has_is_no_hit(repo):
    """Main is on the server already. A removed line, a deleted file and an unchanged line near a change bring
    nothing new."""
    repo.git("checkout", "-q", "main")
    repo.commit({"doc.txt": f"def f(): {FAKE_TOKEN}\n" + " x\n" * 9, "gone.txt": f"{FAKE_TOKEN}\n", f"d/{CRED_FILE}": "x\n"})
    repo.git("checkout", "-q", "-B", "task")
    repo.commit({"doc.txt": f"def f(): {FAKE_TOKEN}\n" + " x\n" * 8 + " y\n", "gone.txt": None, f"d/{CRED_FILE}": None})
    assert repo.scan() is None
    repo.commit({"doc.txt": "clean\n"})
    assert repo.scan() is None


def test_a_merge_of_main_brings_no_hit_for_what_main_has(repo):
    repo.git("checkout", "-q", "main")
    repo.commit({"doc.txt": f"about {FAKE_TOKEN}\n"})
    repo.git("checkout", "-q", "task")
    repo.git("merge", "-q", "--no-edit", "main")
    assert repo.scan() is None


def test_a_merge_that_keeps_one_side_as_it_is_brings_no_hit(repo):
    repo.git("checkout", "-q", "main")
    repo.commit({"doc.txt": f"about {FAKE_TOKEN}\n"})
    repo.git("checkout", "-q", "task")
    repo.git("merge", "-q", "--no-edit", "--no-commit", "main")
    repo.git("rm", "-q", "-f", "a.txt")
    repo.git("commit", "-q", "-m", "merge")  # the tree of main: no diff against that parent
    assert repo.scan() is None


def test_a_credential_added_inside_a_merge_commit_is_found(repo):
    repo.git("checkout", "-q", "main")
    repo.commit({"doc.txt": "main\n"})
    repo.git("checkout", "-q", "task")
    repo.git("merge", "-q", "--no-edit", "--no-commit", "main")
    sha = repo.commit({"b.txt": f"{FAKE_TOKEN}\n"}, message="merge")
    assert repo.scan() == (TOKEN, sha)


def test_a_credential_on_a_merged_side_branch_is_found(repo):
    repo.git("checkout", "-q", "-b", "side")
    sha = repo.commit({"b.txt": f"{FAKE_TOKEN}\n"})
    repo.git("checkout", "-q", "task")
    repo.commit({"c.txt": "x\n"})
    repo.git("merge", "-q", "--no-edit", "side")
    assert repo.scan() == (TOKEN, sha)


def test_a_first_commit_without_parents_is_scanned(repo):
    repo.git("checkout", "-q", "--orphan", "root")
    sha = repo.commit({"b.txt": f"{FAKE_TOKEN}\n"})
    assert repo.scan() == (TOKEN, sha)


def test_without_a_base_the_whole_history_is_scanned(repo):
    repo.commit({"c.txt": "clean\n"})
    repo.scan()
    head = repo.git("rev-parse", "HEAD")
    assert push_scan.find_credential(repo.mirror, None, head) is None
    repo.git("checkout", "-q", "main")
    sha = repo.commit({"plan.md": f"{FAKE_TOKEN}\n"})
    repo.commit({"plan.md": None})
    repo.git("checkout", "-q", "-B", "task")
    head = repo.commit({"c.txt": "clean\n"})
    assert repo.scan() is None  # main has it
    assert push_scan.find_credential(repo.mirror, None, head) == (TOKEN, sha)


def test_the_commits_of_main_after_the_base_are_scanned(repo):
    """The base is a commit the server has; local main may be ahead of it with a plan commit or an earlier task."""
    repo.git("checkout", "-q", "main")
    sha = repo.commit({"plan.md": f"{FAKE_TOKEN}\n"})
    repo.commit({"plan.md": None})
    repo.git("checkout", "-q", "-B", "task")
    head = repo.commit({"c.txt": "clean\n"})
    repo.scan()
    assert push_scan.find_credential(repo.mirror, repo.main, head) == (TOKEN, sha)


def test_commits_over_the_size_limit_are_refused(repo):
    repo.commit({"big.txt": "x" * 5000})
    with pytest.raises(push_scan.ScanFailed) as e:
        repo.scan(max_output=4000)
    assert str(e.value) == push_scan.ScanFailed.TOO_LARGE


def test_more_commits_than_the_limit_are_refused(repo):
    repo.commit({"b.txt": "two\n"})
    assert repo.scan(max_commits=2) is None
    repo.commit({"b.txt": "three\n"})
    with pytest.raises(push_scan.ScanFailed) as e:
        repo.scan(max_commits=2)
    assert str(e.value) == push_scan.ScanFailed.TOO_LARGE


def test_the_size_limit_holds_for_all_commit_objects_together(repo):
    repo.commit({}, message="x" * 3000)
    assert repo.scan(max_output=5000) is None
    repo.commit({}, message="y" * 3000)
    with pytest.raises(push_scan.ScanFailed) as e:
        repo.scan(max_output=5000)
    assert str(e.value) == push_scan.ScanFailed.TOO_LARGE


def test_a_file_that_is_moved_is_scanned_as_a_new_file(repo):
    """Read in full under its new name, and not judged by the old one."""
    repo.git("checkout", "-q", "main")
    repo.commit({"doc.txt": f"about {FAKE_TOKEN}\n", f"d/{CRED_FILE}": "sample\n"})
    repo.git("checkout", "-q", "-B", "task")
    repo.git("mv", f"d/{CRED_FILE}", "d/sample.json")
    repo.git("commit", "-q", "-m", "move")
    assert repo.scan() is None
    repo.git("mv", "doc.txt", "moved.txt")
    repo.git("commit", "-q", "-m", "move")
    assert repo.scan() == (TOKEN, repo.git("rev-parse", "HEAD"))


NOT_A_COMMIT = {
    "unknown": lambda r: "f" * 40, "name": lambda r: "main", "HEAD": lambda r: "HEAD", "option": lambda r: "--all",
    "empty": lambda r: "", "short": lambda r: r.first[:12], "upper case": lambda r: r.first.upper(),
    "line break": lambda r: r.first + "\n", "range": lambda r: f"{r.main}..{r.first}",
    "tree": lambda r: r.git("rev-parse", f"{r.first}^{{tree}}"), "blob": lambda r: r.git("rev-parse", f"{r.first}:a.txt"),
}


@pytest.mark.parametrize("bad", NOT_A_COMMIT.values(), ids=NOT_A_COMMIT)
def test_what_is_not_the_full_id_of_a_commit_is_refused_with_a_fixed_text(repo, bad):
    repo.scan()
    value = bad(repo)
    for base, sha in ((value, repo.first), (repo.main, value), (None, value)):
        with pytest.raises(push_scan.ScanFailed) as e:
            push_scan.find_credential(repo.mirror, base, sha)
        assert str(e.value) == push_scan.ScanFailed.TEXT


def test_a_log_that_stops_at_a_missing_object_is_refused(repo):
    """git prints the commits it could read, then fails: that part must not pass for the whole."""
    head = repo.commit({"b.txt": "clean\n"})
    assert repo.scan() is None
    blob = repo.git("rev-parse", f"{repo.first}:a.txt")
    (repo.mirror / "objects" / blob[:2] / blob[2:]).unlink()
    with pytest.raises(push_scan.ScanFailed) as e:
        push_scan.find_credential(repo.mirror, repo.main, head)
    assert str(e.value) == push_scan.ScanFailed.TEXT


def test_a_mirror_that_is_gone_is_refused_with_a_fixed_text(repo, tmp_path):
    with pytest.raises(push_scan.ScanFailed) as e:
        push_scan.find_credential(tmp_path / "none.git", repo.main, repo.first)
    assert str(e.value) == push_scan.ScanFailed.TEXT


# ---------------------------------------------------------------- the same scan in the project's own clone

HIDING_CONFIG = {
    "none": [], "merge diffs off": [("log.diffMerges", "off")], "first parent only": [("log.diffMerges", "first-parent")],
    "a converter": [("diff.x.textconv", "true"), ("diff.x.binary", "true")],
    "colour": [("color.ui", "always")], "no prefix": [("diff.noprefix", "true")],
}


def _in_clone(repo: Repo) -> push_scan.Hit | None:
    return push_scan.find_in_clone(repo.dir, repo.git("rev-parse", "main"), repo.git("rev-parse", "HEAD"))


@pytest.mark.parametrize("config", HIDING_CONFIG.values(), ids=HIDING_CONFIG)
def test_the_config_of_the_clone_cannot_hide_a_key(repo, config):
    """moshpit does not own that config. The key is only in the merge commit, then in a plain one."""
    for key, value in config:
        repo.git("config", key, value)
    repo.commit({".gitattributes": "* diff=x\n"})
    repo.git("checkout", "-q", "-b", "side", repo.first)
    repo.commit({"side.txt": "clean\n"})
    repo.git("checkout", "-q", "task")
    repo.git("merge", "-q", "--no-ff", "--no-commit", "side")
    kind, prefix, rest = KEYS["gitlab glpat-"]
    merge = repo.commit({"m.txt": f"{prefix}{rest}\n"})
    repo.commit({"m.txt": None})
    assert _in_clone(repo) == (kind, merge)
    repo.git("reset", "-q", "--hard", repo.first)
    sha = repo.commit({".gitattributes": "* diff=x\n", "b.txt": f"{prefix}{rest}\n"})
    assert _in_clone(repo) == (kind, sha)


def test_a_root_commit_in_the_clone_is_read_whatever_its_config_says(repo):
    repo.git("config", "log.showRoot", "false")
    kind, prefix, rest = KEYS["gitlab glpat-"]
    repo.git("checkout", "-q", "--orphan", "alone")
    sha = repo.commit({"b.txt": f"{prefix}{rest}\n"})
    assert _in_clone(repo) == (kind, sha)


def test_no_program_of_the_clones_config_runs(repo, tmp_path):
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\ntouch {tmp_path}/ran\n")
    program.chmod(0o755)
    for key, value in (("log.showSignature", "true"), ("gpg.program", str(program)), ("diff.x.textconv", str(program))):
        repo.git("config", key, value)
    repo.commit({".gitattributes": "* diff=x\n", "b.txt": "clean\n"})
    repo.raw_commit(b"gpgsig -----BEGIN PGP SIGNATURE-----\n x\n -----END PGP SIGNATURE-----\n", b"signed\n")
    assert _in_clone(repo) is None
    assert not (tmp_path / "ran").exists()


def test_a_log_of_the_clone_that_stops_at_a_missing_object_is_refused(repo):
    repo.commit({"b.txt": "clean\n"})
    blob = repo.git("rev-parse", f"{repo.first}:a.txt")
    (repo.dir / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    with pytest.raises(push_scan.ScanFailed, match=push_scan.ScanFailed.TEXT):
        _in_clone(repo)


def test_a_clean_clone_has_no_hit_and_odd_bytes_are_read(repo):
    repo.commit({"b.bin": b"\xff\xfe\0x\n"})
    assert _in_clone(repo) is None
    sha = repo.commit({"c.bin": b"\xff\0" + FAKE_TOKEN.encode() + b"\n"})
    assert _in_clone(repo) == (TOKEN, sha)


def test_the_clone_scan_has_the_same_limits_and_refusals(repo, tmp_path):
    head = repo.commit({"b.txt": "x" * 5000 + "\n"})
    with pytest.raises(push_scan.ScanFailed, match=push_scan.ScanFailed.TOO_LARGE):
        push_scan.find_in_clone(repo.dir, repo.main, head, max_output=1000)
    for base, sha in ((repo.main, "task"), ("main", head), (repo.main, "f" * 40)):
        with pytest.raises(push_scan.ScanFailed, match=push_scan.ScanFailed.TEXT):
            push_scan.find_in_clone(repo.dir, base, sha)
    with pytest.raises(push_scan.ScanFailed, match=push_scan.ScanFailed.TEXT):
        push_scan.find_in_clone(tmp_path / "none", repo.main, head)


def _forged_graph(repo: Repo, head: str) -> None:
    """A commit-graph that says the parent of `head` is the first commit. git does not check the file's hash."""
    repo.git("commit-graph", "write", "--reachable")
    path = repo.dir / ".git" / "objects" / "info" / "commit-graph"
    raw = bytearray(path.read_bytes())
    at = {bytes(raw[i:i + 4]): int.from_bytes(raw[i + 4:i + 12], "big") for i in range(8, 8 + 12 * raw[6], 12)}
    ids = [bytes(raw[i:i + 20]).hex() for i in range(at[b"OIDL"], at[b"CDAT"], 20)]
    row = at[b"CDAT"] + 36 * ids.index(head)
    raw[row + 20:row + 24] = ids.index(repo.first).to_bytes(4, "big")
    path.chmod(0o644)
    path.write_bytes(raw)


def _git_file(name: str, line: str):
    def write(repo: Repo, head: str) -> None:
        path = repo.dir / ".git" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(line.format(head=head, first=repo.first) + "\n")
    return write


def _setting(key: str, value: str):
    return lambda repo, head: repo.git("config", key, value)


HIDING_STATE = {
    "log in UTF-16": _setting("i18n.logOutputEncoding", "UTF-16"),
    "log in EBCDIC": _setting("i18n.logOutputEncoding", "EBCDIC-US"),
    "a grafts file": _git_file("info/grafts", "{head} {first}"), "a shallow file": _git_file("shallow", "{head}"),
    "a forged commit graph": _forged_graph,
}


@pytest.mark.parametrize("hide", HIDING_STATE.values(), ids=HIDING_STATE)
def test_the_state_of_the_clones_git_folder_cannot_hide_a_commit(repo, hide):
    kind, prefix, rest = KEYS["gitlab glpat-"]
    sha = repo.commit({"b.txt": f"{prefix}{rest}\n"})
    hidden_by = repo.commit({"b.txt": None})
    repo.commit({"c.txt": "clean\n"})  # git reads the newest commit itself, a commit graph only counts below it
    hide(repo, hidden_by)
    assert _in_clone(repo) == (kind, sha)


def test_a_submodule_entry_with_a_key_as_its_name_is_found_whatever_the_config_says(repo):
    repo.git("config", "diff.submodule", "log")
    kind, prefix, rest = KEYS["gitlab glpat-"]
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{repo.first},{prefix}{rest}")
    repo.git("commit", "-q", "-m", "entry")
    assert _in_clone(repo) == (kind, repo.git("rev-parse", "HEAD"))


def test_a_partial_clone_with_a_missing_object_is_refused_and_starts_no_program(repo, tmp_path):
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\ntouch {tmp_path}/ran\nexit 1\n")
    program.chmod(0o755)
    repo.commit({"b.txt": "gone\n"})
    blob = repo.git("rev-parse", "HEAD:b.txt")
    for key, value in (("core.repositoryFormatVersion", "1"), ("extensions.partialClone", "origin"),
                       ("remote.origin.url", "ssh://nobody@fake.invalid/r.git"), ("remote.origin.promisor", "true"),
                       ("remote.origin.partialCloneFilter", "blob:none"), ("core.sshCommand", str(program))):
        repo.git("config", key, value)
    (repo.dir / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    with pytest.raises(push_scan.ScanFailed, match=push_scan.ScanFailed.TEXT):
        _in_clone(repo)
    assert not (tmp_path / "ran").exists()


@pytest.mark.parametrize("name", ["with:colon", 'with"quote', "with\\backslash"])
def test_a_project_folder_with_an_odd_name_is_read(repo, tmp_path, name):
    sha = repo.commit({"b.txt": f"{FAKE_TOKEN}\n"})
    repo.dir = repo.dir.rename(tmp_path / name)
    assert _in_clone(repo) == (TOKEN, sha)


def test_a_shallow_project_can_still_be_checked(repo, tmp_path):
    base = repo.commit({"b.txt": "clean\n"})
    shallow = tmp_path / "shallow"
    repo.git("clone", "-q", "--depth", "1", f"file://{repo.dir}", str(shallow))
    repo.dir = shallow
    head = repo.commit({"c.txt": "clean\n"})
    assert push_scan.find_in_clone(shallow, base, head) is None


def _fake_git(tmp_path, monkeypatch, body: str) -> None:
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "git").write_text(f"#!/bin/sh\n{body}\n")
    (folder / "git").chmod(0o755)
    gitsafe.require_git()
    monkeypatch.setattr(gitsafe, "FIXED_PATH", f"{folder}:{gitsafe.FIXED_PATH}")


SCANS = {"clone": lambda repo, **k: push_scan.find_in_clone(repo.dir, repo.main, repo.git("rev-parse", "task"), **k),
         "mirror": lambda repo, **k: repo.scan(**k)}


@pytest.mark.parametrize("scan,limit", [(SCANS["clone"], 15), (SCANS["mirror"], 120)], ids=SCANS)
def test_all_git_calls_of_a_scan_share_one_time_limit(repo, monkeypatch, scan, limit):
    repo.commit({"b.txt": "clean\n"})
    given, now = [], [1000.0]
    real = gitsafe._spawn

    def spawn(argv, env, cwd, input, timeout, max_output, *a):
        given.append((timeout, max_output))
        now[0] += limit / 3
        return real(argv, env, cwd, input, 60, max_output, *a)
    monkeypatch.setattr(gitsafe, "_spawn", spawn)
    monkeypatch.setattr(push_scan, "monotonic", lambda: now[0])
    with pytest.raises(push_scan.ScanFailed, match=push_scan.ScanFailed.TOO_LONG):
        scan(repo)
    assert [t for t, _ in given] == [limit, limit * 2 / 3, limit / 3] and all(0 < n <= push_scan.MAX_OUTPUT for _, n in given)


def test_the_scan_before_a_merge_ends_long_before_other_writers_give_up(conn):
    """That scan holds the database lock."""
    assert push_scan.CLONE_TIME_LIMIT_S * 2 <= conn.execute("PRAGMA busy_timeout").fetchone()[0] / 1000


def test_git_is_stopped_at_the_limits_and_not_read_to_the_end(repo, tmp_path, monkeypatch):
    repo.commit({"b.txt": "clean\n"})
    monkeypatch.setattr(push_scan, "CLONE_TIME_LIMIT_S", 0.5)
    _fake_git(tmp_path, monkeypatch, "sleep 60")
    with pytest.raises(push_scan.ScanFailed, match=push_scan.ScanFailed.TOO_LONG):
        _in_clone(repo)


def test_a_log_that_has_no_commit_in_a_known_form_is_refused(repo, monkeypatch):
    repo.commit({"b.txt": "clean\n"})
    real = gitsafe.run_objects

    def odd(repo, *args, **kwargs):
        r = real(repo, *args, **kwargs)
        return r if args[0] != "log" else subprocess.CompletedProcess(r.args, 0, "\0".join(r.stdout), "")
    monkeypatch.setattr(gitsafe, "run_objects", odd)
    with pytest.raises(push_scan.ScanFailed, match=push_scan.ScanFailed.TEXT):
        _in_clone(repo)


@pytest.mark.parametrize("scan", SCANS.values(), ids=SCANS)
@pytest.mark.parametrize("name", SEAT_NAMES.values(), ids=SEAT_NAMES)
def test_a_commit_that_only_names_a_seat_credential_passes(repo, name, scan):
    """Removing the name again must be enough. The final diff is checked for names by the merge rules."""
    repo.commit({"b.txt": f"{name}\n", f"d/{CRED_FILE}": ""}, name)
    assert scan(repo) is None
    sha = repo.commit({"c.txt": f"{name}={FAKE_TOKEN}\n"})
    assert scan(repo) == (TOKEN, sha)
