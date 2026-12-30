"""The tag after each green merge to main: which tag is next, and when to do nothing.

The pure rules are tested directly. The thin caller is tested with a fake runner, so no test starts gh or uses the
network; one test runs real git on a small temporary repository, because the byte layout git writes is what the fakes
must match."""

import subprocess

import pytest

from tools import release_tag as rt

HEAD = "a" * 40
OLD = "b" * 40
OTHER = "c" * 40
REPO = "owner/name"


@pytest.mark.parametrize("name, want", [
    ("v0.1.0", (0, 1, 0)),
    ("v10.20.30", (10, 20, 30)),
    ("v1.2", None),
    ("1.2.3", None),
    ("v1.2.3-rc1", None),
    ("v1.2.3.4", None),
    ("v01.2.3", None),
    ("vx.y.z", None),
    ("release-1", None),
    ("", None),
])
def test_only_vx_y_z_names_are_versions(name, want):
    assert rt.parse_tag(name) == want


def test_latest_is_the_highest_in_semver_order_not_text_order():
    assert rt.latest_tag(["v0.9.0", "v0.10.0", "v0.2.0"]) == "v0.10.0"
    assert rt.latest_tag(["v1.0.0", "v0.99.99"]) == "v1.0.0"


def test_non_semver_tags_are_ignored():
    assert rt.latest_tag(["v0.1.0", "v9", "latest", "v2.0.0-rc1", "nightly"]) == "v0.1.0"


def test_no_tags_means_no_latest():
    assert rt.latest_tag([]) is None
    assert rt.latest_tag(["latest", "v1"]) is None


def test_the_next_tag_adds_one_to_the_patch_and_the_first_is_v0_1_0():
    assert rt.next_tag(None) == "v0.1.0"
    assert rt.next_tag("v0.1.0") == "v0.1.1"
    assert rt.next_tag("v0.9.9") == "v0.9.10"
    assert rt.next_tag("v3.0.0") == "v3.0.1"


def test_a_feat_title_raises_the_minor_and_the_other_types_the_patch():
    assert rt.next_tag("v0.1.340", has_feat=True) == "v0.2.0"
    assert rt.next_tag("v0.1.340") == "v0.1.341"
    assert rt.next_tag("v1.0.0", has_feat=True) == "v1.1.0"
    assert rt.next_tag(None, has_feat=True) == "v0.1.0"


def test_the_type_is_the_anchored_first_token_of_the_title():
    assert rt.title_type("feat: Do the thing (XXX-123)") == "feat"
    assert rt.title_type("refactor: Split the runner (XXX-123)") == "refactor"
    assert rt.title_type("the feat rule (XXX-123)") is None
    assert rt.title_type("Feature: a capital is not the type (XXX-123)") is None
    assert (rt.title_type("feat(ui): A scope is not the type (XXX-123)") is None
            and rt.title_type("feat!: A bang is not the type (XXX-123)") is None)


def merge_text(*messages):
    # git writes a newline after every NUL: each record after the first starts with an empty line
    return "".join(m + "\0\n" for m in messages)


def titles_runner(messages=(), code=0):
    def runner(argv):
        assert argv[:2] == ["git", "log"] and argv[2] == "--merges"
        assert "--format=%B%x00" in argv  # records split safely
        return code, merge_text(*messages), ""
    return runner


def test_only_merge_pull_request_commits_give_a_title():
    titles = rt.merge_titles(titles_runner([
        "Merge pull request #683 from dac/x\n\nfeat: Do the thing (XXX-123)\n",
        "Merge remote-tracking branch 'origin/main' into feat/x\n\nfeat: looks like one (XXX-124)\n",
        "Merge pull request #684 from dac/y\n\nShort sentence with no type\n",
        "Merge pull request #685 from dac/z\n",
    ]), OLD, HEAD)
    assert titles == ["feat: Do the thing (XXX-123)", "Short sentence with no type"]


def test_a_git_log_that_fails_raises_for_the_caller():
    with pytest.raises(RuntimeError):
        rt.merge_titles(titles_runner(code=128), OLD, HEAD)


def test_real_git_reads_the_title_of_every_merge(tmp_path):
    """Three merges in a small temporary repository, a feat in the middle: git writes a newline after every NUL, and
    without stripping each record every merge but the newest is dropped."""
    def g(*args):
        p = subprocess.run(["git", *args], cwd=tmp_path, capture_output=True, text=True, check=True, timeout=60)
        return p.stdout.strip()

    g("init", "-q")
    g("symbolic-ref", "HEAD", "refs/heads/main")
    g("config", "user.name", "Fake Worker")
    g("config", "user.email", "fake@example.invalid")
    g("config", "commit.gpgsign", "false")
    (tmp_path / "file.txt").write_text("start\n")
    g("add", "file.txt")
    g("commit", "-q", "-m", "start")
    base = g("rev-parse", "HEAD")
    for n, (branch, title) in enumerate([("chore-branch", "chore: Clean up (XXX-123)"),
                                         ("feat-branch", "feat: Add the page (XXX-124)"),
                                         ("fix-branch", "fix: Repair the thing (XXX-125)")], start=2):
        g("checkout", "-q", "-b", branch)
        (tmp_path / f"{branch}.txt").write_text(f"{branch}\n")
        g("add", f"{branch}.txt")
        g("commit", "-q", "-m", f"{branch} work")
        g("checkout", "-q", "main")
        g("merge", "--no-ff", "-q", "-m", f"Merge pull request #{n} from dac/{branch}", "-m", title, branch)
    head = g("rev-parse", "HEAD")

    def runner(argv):
        p = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, check=False, timeout=60)
        return p.returncode, p.stdout, p.stderr

    # git log shows the newest merge first: fix, feat in the middle, chore
    assert rt.merge_titles(runner, base, head) == ["fix: Repair the thing (XXX-125)",
                                                   "feat: Add the page (XXX-124)",
                                                   "chore: Clean up (XXX-123)"]


def descends(*pairs):
    """is_ancestor from a list of (ancestor, descendant) pairs; a commit is its own ancestor."""
    return lambda a, b: a == b or (a, b) in pairs


def test_a_new_merge_gets_the_next_tag():
    p = rt.plan({"v0.1.0": OLD}, HEAD, descends((OLD, HEAD)), on_main=True)
    assert (p.tag, p.reason) == ("v0.1.1", "")


def test_the_first_merge_gets_v0_1_0():
    assert rt.plan({}, HEAD, descends(), on_main=True).tag == "v0.1.0"


def test_a_minor_bump_by_hand_is_continued_from_the_highest():
    p = rt.plan({"v0.1.4": OLD, "v0.2.0": OLD}, HEAD, descends((OLD, HEAD)), on_main=True)
    assert p.tag == "v0.2.1"


def test_a_commit_that_has_a_tag_is_skipped():
    p = rt.plan({"v0.1.0": OLD, "v0.1.1": HEAD}, HEAD, descends((OLD, HEAD)), on_main=True)
    assert p.tag is None and "already" in p.reason


def test_a_tag_by_hand_on_the_commit_also_counts_as_tagged():
    p = rt.plan({"v0.1.0": OLD, "v0.5.0": HEAD}, HEAD, descends((OLD, HEAD)), on_main=True)
    assert p.tag is None and "already" in p.reason


def test_an_older_run_finishing_late_is_skipped():
    # HEAD is older than the latest tagged commit: a newer run already tagged
    p = rt.plan({"v0.1.0": OTHER}, HEAD, descends((HEAD, OTHER)), on_main=True)
    assert p.tag is None and "descend" in p.reason


def test_a_commit_not_on_main_is_skipped_before_anything_else():
    p = rt.plan({}, HEAD, descends(), on_main=False)
    assert p.tag is None and "main" in p.reason


def test_a_feat_merge_raises_the_minor_number():
    p = rt.plan({"v0.1.340": OLD}, HEAD, descends((OLD, HEAD)), on_main=True,
                titles=["feat: Do the thing (XXX-123)"])
    assert p.tag == "v0.2.0"


def test_a_fix_merge_raises_the_patch_number():
    p = rt.plan({"v0.1.340": OLD}, HEAD, descends((OLD, HEAD)), on_main=True,
                titles=["fix: Do the thing (XXX-123)"])
    assert p.tag == "v0.1.341"


def test_one_feat_among_several_merges_raises_the_minor_number():
    p = rt.plan({"v0.1.340": OLD}, HEAD, descends((OLD, HEAD)), on_main=True,
                titles=["fix: One (XXX-123)", "feat: Two (XXX-124)", "chore: Three (XXX-125)"])
    assert p.tag == "v0.2.0"


def test_a_tag_set_by_hand_is_continued_and_a_feat_raises_its_minor():
    p = rt.plan({"v0.1.4": OLD, "v0.2.0": OLD}, HEAD, descends((OLD, HEAD)), on_main=True,
                titles=["feat: Do the thing (XXX-123)"])
    assert p.tag == "v0.3.0"


def test_a_title_with_no_type_raises_the_patch_number():
    p = rt.plan({"v0.1.340": OLD}, HEAD, descends((OLD, HEAD)), on_main=True,
                titles=["Short sentence with no type"])
    assert p.tag == "v0.1.341"


def test_the_word_feat_inside_a_sentence_is_not_a_type():
    p = rt.plan({"v0.1.340": OLD}, HEAD, descends((OLD, HEAD)), on_main=True,
                titles=["chore: the feat rule in the docs (XXX-123)",
                        "docs: feat is a type word (XXX-124)"])
    assert p.tag == "v0.1.341"


class FakeRunner:
    """Stands in for git and gh. `tags` is the tag list gh shows; `create_results` is what each create call returns;
    `after_conflict` changes `tags` when a create call fails with 'exists' (somebody else tagged first)."""

    def __init__(self, tags, ancestors=(), on_main=True, create_results=("ok",), after_conflict=None,
                 peel=None, merges=(), log_fails=False):
        self.tags = dict(tags)  # name -> commit sha
        self.ancestors = set(ancestors)
        self.on_main = on_main
        self.create_results = list(create_results)
        self.after_conflict = after_conflict
        self.peel = peel or {}  # annotated tag object sha -> commit sha
        self.merges = list(merges)  # the full messages of the merge commits git log shows
        self.log_fails = log_fails
        self.created = []
        self.calls = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[:2] == ["git", "merge-base"]:
            a, b = argv[-2], argv[-1]
            if b == "HEAD":  # on a push the job has checked out the commit itself: always an ancestor of HEAD
                return 0, "", ""
            if b == "origin/main":  # main as the job fetched it
                return (0 if self.on_main else 1), "", ""
            return (0 if a == b or (a, b) in self.ancestors else 1), "", ""
        if argv[:2] == ["git", "log"]:
            if self.log_fails:
                return 128, "", "fatal: bad revision range"
            return 0, "".join(m + "\0\n" for m in self.merges), ""  # git writes a newline after every NUL
        if argv[:2] == ["gh", "api"] and any("matching-refs" in x for x in argv):
            rows = []
            for name, sha in self.tags.items():
                obj = next((o for o, c in self.peel.items() if c == sha), None)
                rows.append(f"refs/tags/{name}\t{'tag' if obj else 'commit'}\t{obj or sha}")
            return 0, "\n".join(rows) + ("\n" if rows else ""), ""
        if argv[:2] == ["gh", "api"] and any("/git/tags/" in x for x in argv):
            return 0, self.peel[argv[2].rsplit("/", 1)[1]] + "\n", ""
        if argv[:2] == ["gh", "api"] and any(x.endswith("/git/refs") for x in argv):
            ref = next(x for x in argv if x.startswith("ref=")).split("=", 1)[1]
            sha = next(x for x in argv if x.startswith("sha=")).split("=", 1)[1]
            result = self.create_results.pop(0)
            if result == "ok":
                self.created.append((ref, sha))
                return 0, "{}", ""
            if result == "exists":
                if self.after_conflict:
                    self.after_conflict(self)
                return 1, "", "gh: Reference already exists (HTTP 422)"
            return 1, "", "gh: Bad credentials (HTTP 401)"
        raise AssertionError(f"unexpected command {argv}")


def run(runner, log=None):
    lines = [] if log is None else log
    code = rt.run(HEAD, REPO, runner, lines.append)
    return code, lines


def test_a_green_merge_creates_the_next_tag_on_the_head_commit():
    r = FakeRunner({"v0.1.0": OLD}, ancestors={(OLD, HEAD)})
    code, _ = run(r)
    assert code == 0
    assert r.created == [("refs/tags/v0.1.1", HEAD)]


def test_the_tag_is_made_with_the_refs_api_of_the_repo():
    r = FakeRunner({}, ancestors=())
    run(r)
    create = next(c for c in r.calls if f"repos/{REPO}/git/refs" in c)
    assert create[:2] == ["gh", "api"]


def test_a_tagged_commit_is_skipped_with_exit_0_and_a_reason():
    r = FakeRunner({"v0.1.0": HEAD})
    code, log = run(r)
    assert code == 0 and r.created == []
    assert any("already" in line for line in log)


def test_an_annotated_tag_is_followed_to_its_commit():
    r = FakeRunner({"v0.1.0": HEAD}, peel={"d" * 40: HEAD})
    code, log = run(r)
    assert code == 0 and r.created == []
    assert any("already" in line for line in log)


def test_a_commit_that_does_not_descend_from_the_latest_tag_is_skipped():
    r = FakeRunner({"v0.3.0": OTHER}, ancestors={(HEAD, OTHER)})
    code, log = run(r)
    assert code == 0 and r.created == []
    assert any("descend" in line for line in log)


def test_a_commit_off_main_is_skipped():
    r = FakeRunner({}, on_main=False)
    code, log = run(r)
    assert code == 0 and r.created == []
    assert any("main" in line for line in log)


def test_a_tag_that_exists_is_recomputed_once_and_retried():
    def somebody_tagged(r):
        r.tags["v0.1.1"] = OTHER
        r.ancestors.add((OTHER, HEAD))

    r = FakeRunner({"v0.1.0": OLD}, ancestors={(OLD, HEAD), (OLD, OTHER)}, create_results=("exists", "ok"),
                   after_conflict=somebody_tagged)
    code, _ = run(r)
    assert code == 0
    assert r.created == [("refs/tags/v0.1.2", HEAD)]


def test_a_tag_that_exists_twice_fails_loudly():
    def somebody_tagged(r):
        r.tags[f"v0.1.{len(r.tags)}"] = OTHER
        r.ancestors.add((OTHER, HEAD))

    r = FakeRunner({"v0.1.0": OLD}, ancestors={(OLD, HEAD), (OLD, OTHER)}, create_results=("exists", "exists"),
                   after_conflict=somebody_tagged)
    code, log = run(r)
    assert code != 0 and r.created == []
    assert any("failed" in line for line in log)


def test_the_retry_that_finds_the_commit_tagged_ends_in_a_skip():
    def same_head_tagged(r):
        r.tags["v0.1.1"] = HEAD

    r = FakeRunner({"v0.1.0": OLD}, ancestors={(OLD, HEAD)}, create_results=("exists",), after_conflict=same_head_tagged)
    code, log = run(r)
    assert code == 0 and r.created == []
    assert any("already" in line for line in log)


def test_a_feat_merge_makes_the_new_tag_raise_the_minor_number():
    r = FakeRunner({"v0.1.340": OLD}, ancestors={(OLD, HEAD)},
                   merges=["Merge pull request #683 from dac/x\n\nfeat: Do the thing (XXX-123)\n"])
    code, _ = run(r)
    assert code == 0
    assert r.created == [("refs/tags/v0.2.0", HEAD)]


def test_a_remote_tracking_merge_raises_nothing():
    r = FakeRunner({"v0.1.340": OLD}, ancestors={(OLD, HEAD)},
                   merges=["Merge remote-tracking branch 'origin/main' into develop/x\n"
                           "\nfeat: Do the thing (XXX-123)\n"])
    code, _ = run(r)
    assert code == 0
    assert r.created == [("refs/tags/v0.1.341", HEAD)]


def test_a_feat_in_the_middle_of_several_merges_raises_the_minor_number():
    r = FakeRunner({"v0.1.340": OLD}, ancestors={(OLD, HEAD)},
                   merges=["Merge pull request #2 from dac/b\n\nfix: Two (XXX-123)\n",
                           "Merge pull request #3 from dac/c\n\nfeat: Three (XXX-124)\n",
                           "Merge pull request #4 from dac/d\n\nchore: Four (XXX-125)\n"])
    code, _ = run(r)
    assert code == 0
    assert r.created == [("refs/tags/v0.2.0", HEAD)]


def test_a_git_log_that_fails_ends_the_run_without_a_tag():
    r = FakeRunner({"v0.1.340": OLD}, ancestors={(OLD, HEAD)}, log_fails=True)
    code, log = run(r)
    assert code != 0 and r.created == []
    assert any("failed" in line for line in log)


def test_a_run_that_would_skip_does_not_read_the_merge_titles():
    # a git log error must not fail a run that skips before the titles are read
    r = FakeRunner({"v0.1.1": HEAD}, log_fails=True)
    code, log = run(r)
    assert code == 0 and r.created == []
    assert any("already" in line for line in log)
    assert not any(c[:2] == ["git", "log"] for c in r.calls)


def test_any_other_api_error_fails_at_once_without_a_retry():
    r = FakeRunner({}, create_results=("denied", "ok"))
    code, log = run(r)
    assert code != 0 and r.created == []
    assert sum(1 for c in r.calls if any(x.endswith("/git/refs") for x in c)) == 1


def test_a_commit_id_that_is_not_40_hex_digits_is_refused_before_any_command():
    r = FakeRunner({})
    assert rt.run("--upload-pack=x", REPO, r, lambda _m: None) != 0
    assert r.calls == []
