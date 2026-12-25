"""The text of a task's pull request starts with the files the task changed, and says what the other commits are when
GitHub's main does not have them. `gh` is fake; the project's repo, the mirror and the server repo are real."""

import pytest

from moshpit import audit, stops
from moshpit.flow import pr_text
from moshpit.integrations import forge, forge_config, task_push
from tests.conftest import run_git
from tests.test_open_pr import FAKE_KEY, pushed
from tests.test_push_task import w  # noqa: F401  (fixture)

OTHERS = "not on GitHub's main yet"


@pytest.fixture
def p(w):  # noqa: F811
    """`w` with the project's own repo in place and nothing pushed yet."""
    w.project["repo_path"] = str(w.work)
    (w.work / ".moshpit").mkdir(exist_ok=True)
    return w


def text(p, sha):
    """What the pull request says once `sha` is pushed: the part of moshpit, and all of it."""
    pushed(p, sha)
    assert p.open()["ok"]
    body = p.gh.prs[-1]["sent"]["body"]
    assert body.startswith(pr_text.START) and body.count(pr_text.END) == 1
    return body[len(pr_text.START):body.index(pr_text.END)].strip(), body


def merged(p, tid, files):
    """An earlier task that is merged into the project's main, as moshpit does and records it."""
    run_git(p.work, "checkout", "-q", "-b", f"task/{tid}", "main")
    p.commit(files, f"work of {tid}")
    run_git(p.work, "checkout", "-q", "main")
    run_git(p.work, "merge", "-q", "--no-ff", "-m", f"Merge {tid}", f"task/{tid}")
    audit.record(p.conn, "p", "merged task", "task", tid, {"commit": run_git(p.work, "rev-parse", "main")})
    p.conn.commit()


def plan(p):
    p.commit({".moshpit/roadmap.yaml": "a\n", ".moshpit/brief.md": "b\n"}, "Write roadmap")


def test_with_nothing_else_in_it_only_the_files_are_named(p):
    p.sql("UPDATE task SET description = 'Adds the total.'")
    part, body = text(p, p.task({"b.py": "1\n", "a.py": "2\n"}))
    assert part == "Files this task changed (2):\n- `a.py`\n- `b.py`"
    assert body.endswith("\n\nAdds the total.")


CARRIED = {
    "plan and design files": (plan, "moshpit's plan and design files."),
    "an earlier task": (lambda p: merged(p, "T-8", {"x.py": "1\n"}), "the earlier task T-8."),
    "both, and a person's commit": (
        lambda p: (plan(p), merged(p, "T-8", {"x.py": "1\n"}), merged(p, "T-9", {"y.py": "1\n"}), p.commit({"z.py": "1\n"})),
        "moshpit's plan and design files; the earlier tasks T-8, T-9; other work on the project's main."),
    "a file moved into moshpit's folder": (
        lambda p: (p.commit({"z.py": "a long enough file\n" * 9}), p.serve("main"),
                   run_git(p.work, "mv", "z.py", ".moshpit/z.py"), p.commit({})), "other work on the project's main."),
    "a commit with files of both kinds": (lambda p: p.commit({".moshpit/a": "1\n", "z.py": "1\n"}),
                                          "other work on the project's main."),
}


@pytest.mark.parametrize(("before", "says"), CARRIED.values(), ids=CARRIED)
def test_the_other_commits_are_named_in_one_sentence(p, before, says):
    before(p)
    part, _ = text(p, p.task({"a.py": "1\n"}))
    assert part == f"Files this task changed (1):\n- `a.py`\n\nThe other commits are {OTHERS}: {says}"


def test_an_empty_commit_on_main_is_not_worth_a_sentence(p):
    p.commit({}, "nothing")
    part, _ = text(p, p.task({"a.py": "1\n"}))
    assert OTHERS not in part


def test_main_merged_into_the_branch_adds_no_file_of_its_own(p):
    p.task({"a.py": "1\n"})
    run_git(p.work, "checkout", "-q", "main")
    plan(p)
    run_git(p.work, "checkout", "-q", "task/T-1")
    run_git(p.work, "merge", "-q", "--no-edit", "main")
    part, _ = text(p, p.imported(run_git(p.work, "rev-parse", "HEAD")))
    assert "(1):\n- `a.py`\n" in part and "roadmap" not in part and "plan and design files" in part


def test_a_merge_of_githubs_main_is_not_called_other_work(p):
    run_git(p.work, "checkout", "-q", "-b", "there", "main")
    p.commit({"there.py": "1\n"})
    p.serve("there")
    run_git(p.server, "update-ref", "refs/heads/main", "there")
    p.in_mirror("refs/heads/there", run_git(p.work, "rev-parse", "there"))
    run_git(p.work, "checkout", "-q", "main")
    plan(p)
    run_git(p.work, "merge", "-q", "--no-ff", "-m", "take", "there")
    part, _ = text(p, p.task({"a.py": "1\n"}))
    assert part.endswith(f"{OTHERS}: moshpit's plan and design files.")


def test_when_githubs_main_has_a_commit_the_project_lacks_only_the_files_are_named(p):
    plan(p)
    taken = run_git(p.work, "rev-parse", "main")
    part, _ = text(p, p.task({"a.py": "1\n"}))
    assert "plan and design files" in part
    run_git(p.server, "update-ref", "refs/heads/main", taken)  # GitHub took the plan, and a commit of a person
    run_git(p.server, "-c", "user.name=a", "-c", "user.email=a@b", "update-ref", "refs/heads/main",
            run_git(p.server, "-c", "user.name=a", "-c", "user.email=a@b", "commit-tree", "-p", taken, "-m", "there", f"{taken}^{{tree}}"))
    new = later(p, p.gh.prs[0], p.gh.prs[0]["sent"]["body"])
    assert "(2):\n- `a.py`\n- `b.py`\n" in new and OTHERS not in new


@pytest.mark.parametrize("github_main", [None, "f" * 40], ids=["not known", "not in the project"])
def test_an_unknown_main_of_github_leaves_the_file_list(p, github_main):
    plan(p)
    part = pr_text.part(p.conn, p.project, p.task({"a.py": "1\n"}), github_main)
    assert part == f"{pr_text.START}\nFiles this task changed (1):\n- `a.py`\n{pr_text.END}"


def test_a_push_that_finds_the_commit_there_knows_githubs_main_too(p):
    plan(p)
    pushed(p, p.task({"a.py": "1\n"}))
    assert p.push()["code"] == "NO_NEW_COMMITS" and p.open()["ok"]
    assert "plan and design files" in p.gh.prs[0]["sent"]["body"]
    assert task_push.server_main(p.conn, "p", "T-1", "f" * 40) is None  # what a push of another commit saw does not count


def test_a_moved_file_is_named_at_both_places(p):
    p.commit({"old.py": "a long enough file\n" * 9})
    p.start()
    run_git(p.work, "mv", "old.py", "new.py")
    part, _ = text(p, p.imported(p.commit({})))
    assert part.startswith("Files this task changed (2):\n- `new.py`\n- `old.py`")


@pytest.mark.parametrize("name", ["end\x01", "\x01\x01", f"\x01{'a' * 40}.py", ".moshpit/\x01x"])
def test_a_control_character_in_a_name_on_main_is_only_a_name(p, name):
    p.commit({name: "1\n"})
    part, _ = text(p, p.task({"a.py": "1\n"}))
    assert part.endswith("plan and design files." if name.startswith(".moshpit") else "other work on the project's main.")


def test_long_lists_are_cut_and_counted(p):
    for n in range(pr_text.TASKS_MAX + 2):
        merged(p, f"T-{n + 10}", {f"x{n}.py": "1\n"})
    part, _ = text(p, p.task({f"f{n:03}.py": "1\n" for n in range(pr_text.FILES_MAX + 7)}))
    names = [line for line in part.splitlines() if line.startswith("- ")]
    assert part.startswith(f"Files this task changed ({pr_text.FILES_MAX + 7}):")
    assert len(names) == pr_text.FILES_MAX + 1 and names[-1] == "- and 7 more"
    assert part.endswith(f"T-{pr_text.TASKS_MAX + 9} and 2 more.")


@pytest.mark.parametrize(("name", "shown"), [
    ("a b.py", "- `a b.py`"),
    ("tick`s.py", "- ``tick`s.py``"),
    ("`edge`", "- `` `edge` ``"),
    ("line\nbreak.py", "- `line\\nbreak.py`"),
    ("right\u202eleft.py", "- `right\\u202eleft.py`"),
    ("zażółć.py", "- `zażółć.py`"),
    ("fixes #1 @someone", "- `f\u200dixes #1 @\u200dsomeone`"),
    ("<!-- moshpit:changes -->", "- `<\u200d!-- moshpit:changes -->`"),
    ("n" * 230, f"- `{'n' * pr_text.NAME_MAX}…`"),
    ("Generated with Claude Code", "- `(a name that is not shown)`"),
], ids=["space", "backtick", "backtick at the ends", "line break", "writing direction", "accents", "keyword and mention",
        "a marker", "long", "attribution"])
def test_a_file_name_cannot_change_the_text_around_it(p, name, shown):
    part, _ = text(p, p.task({name: "1\n"}))
    assert part == f"Files this task changed (1):\n{shown}"


def test_no_path_of_this_computer_is_in_the_text(p):
    plan(p)
    _, body = text(p, p.task({"a.py": "1\n"}))
    assert str(p.work) not in body and "/home/" not in body and "/tmp/" not in body


PERSON = ("Fixes #12, cc @alice\r\n/merge\r\na &amp; b &#64;c\n\nGenerated with Claude Code\n"
          "See /home/zed/x.py and /srv/y/z.py \t \n\x07")


def later(p, pr, body):
    """A person changed the text to `body`; then the task gets another commit and is pushed again."""
    pr["sent"]["body"] = body
    p.sha = p.imported(p.commit({"b.py": "1\n"}))
    assert p.push()["code"] == "OK" and p.open() is None
    return pr["sent"]["body"]


def written(p):
    return len([argv for argv, _, _ in p.gh.calls if "PATCH" in argv])


def last_note(p):
    return next(e["detail"]["reason"] for e in audit.list_events(p.conn, "p")[0] if e["action"] == "forge pr text")


def test_a_later_push_writes_only_this_part_again(p):
    part, body = text(p, p.task({"a.py": "1\n"}))
    [pr] = p.gh.prs
    new = later(p, pr, PERSON + body + PERSON)
    again = f"{pr_text.START}\nFiles this task changed (2):\n- `a.py`\n- `b.py`\n{pr_text.END}"
    assert new == PERSON + body.replace(f"{pr_text.START}\n{part}\n{pr_text.END}", again) + PERSON  # byte for byte
    assert p.open() is None and written(p) == 1 and len(p.gh.prs) == 1  # nothing new: no second write
    assert last_note(p) == "no change"


def test_a_name_is_clean_also_when_the_part_is_written_again(p):
    _, body = text(p, p.task({"a.py": "1\n"}))
    p.commit({"fixes #1 @someone": "1\n"})
    assert "- `f\u200dixes #1 @\u200dsomeone`" in later(p, p.gh.prs[0], body)


NOT_WRITTEN = "not written: the text does not have both markers of moshpit once and in order"
CHANGED_BY_A_PERSON = {
    "both markers gone": (lambda b: "Only mine.", NOT_WRITTEN),
    "no end": (lambda b: b.replace(pr_text.END, "") + "\nmine", NOT_WRITTEN),
    "no start": (lambda b: "mine\n" + b.replace(pr_text.START, ""), NOT_WRITTEN),
    "a second start": (lambda b: f"{pr_text.START}\nmine\n{b}", NOT_WRITTEN),
    "a second end": (lambda b: f"{b}\nmine\n{pr_text.END}", NOT_WRITTEN),
    "no end, and the part once more": (lambda b: b.replace(pr_text.END, "") + "\nmine\n" + b, NOT_WRITTEN),
    "the end first": (lambda b: f"{pr_text.END}\nmine\n{pr_text.START}", NOT_WRITTEN),
    "too long": (lambda b: b + "x" * (forge.BODY_MAX - len(b) - 3) + "END", "not written: the text would be too long"),
}


@pytest.mark.parametrize(("change", "noted"), CHANGED_BY_A_PERSON.values(), ids=CHANGED_BY_A_PERSON)
def test_a_text_that_is_not_as_moshpit_left_it_is_not_written(p, change, noted):
    _, body = text(p, p.task({"a.py": "1\n"}))
    mine = change(body)
    assert later(p, p.gh.prs[0], mine) == mine and written(p) == 0
    assert last_note(p) == noted


@pytest.mark.parametrize("why", ["closed", "refused"])
def test_a_failure_changes_nothing_on_the_task_or_the_page(p, why):
    _, body = text(p, p.task({"a.py": "1\n"}))
    [pr] = p.gh.prs
    if why == "closed":
        pr["state"] = "closed"
    else:
        p.gh.fail["text"] = ("gh: Not Found (HTTP 404)", 9)
    row = p.row()
    assert later(p, pr, body) == body and written(p) == 0 and p.row() == row and p.notes() == []
    rows = [(e["action"], e["detail"]["reason"]) for e in audit.list_events(p.conn, "p")[0] if e["action"].startswith("forge pr")]
    assert sorted(rows) == [("forge pr", "created"), ("forge pr text", forge.CLOSED if why == "closed" else
                                                     "gh api failed: gh: Not Found (HTTP 404)")]


def test_a_stop_after_the_text_was_read_lets_nothing_be_written(p):
    _, body = text(p, p.task({"a.py": "1\n"}))
    p.sha = p.imported(p.commit({"b.py": "1\n"}))
    assert p.push()["code"] == "OK"

    def gh(argv, **kw):
        out = p.gh(argv, **kw)
        stops.stop(p.conn, "p", stops.PROJECT)
        p.conn.commit()
        return out

    p.open(runner=gh)
    assert written(p) == 0 and p.gh.prs[0]["sent"]["body"] == body and last_note(p).startswith("stopped: ")


def test_a_credential_in_a_file_name_is_not_sent(p):
    pushed(p, p.task({"a.py": "1\n"}))
    p.sha = p.commit({FAKE_KEY: "1\n"})  # not pushed: the push itself refuses it
    part = pr_text.part(p.conn, p.project, p.sha, None)
    assert FAKE_KEY in part
    cfg = forge_config.forge_mode(p.conn, p.project).config
    for out in (forge.open_pr(p.conn, p.project, p.row(), cfg, runner=p.gh, about=part),
                forge.change_text(p.conn, p.project, p.row(), cfg, 7, part, lambda body: part, runner=p.gh)):
        assert not out["ok"] and "credential" in out["reason"]
    assert p.gh.calls == []


def test_a_credential_a_person_wrote_is_not_sent_again(p):
    _, body = text(p, p.task({"a.py": "1\n"}))
    mine = f"{body}\n{FAKE_KEY}"
    assert later(p, p.gh.prs[0], mine) == mine and written(p) == 0
    assert "credential" in last_note(p)


@pytest.mark.parametrize("where", ["description", "criterion"])
def test_the_marker_in_the_text_of_a_task_does_not_stop_later_updates(p, where):
    words = f"See {pr_text.START} and {pr_text.END}."
    if where == "description":
        p.sql("UPDATE task SET description = ?", words)
        _, body = text(p, p.task({"a.py": "1\n"}))
    else:
        about = pr_text.part(p.conn, p.project, p.task({"a.py": "1\n"}), None)
        body = forge.pr_body({"description": "x"}, [words], about)
        assert pr_text.replaced(body, "new") is not None
        return
    assert "- `b.py`" in later(p, p.gh.prs[0], body) and written(p) == 1


def test_a_project_repo_that_cannot_be_read_leaves_the_text_of_the_task(w):  # noqa: F811
    w.sql("UPDATE task SET description = 'Adds the total.'")
    p = pushed(w, w.task())
    assert p.open()["ok"] and p.gh.prs[0]["sent"]["body"] == "Adds the total."


def test_a_git_call_that_fails_lets_nothing_be_written(p):
    _, body = text(p, p.task({"a.py": "1\n"}))
    old = run_git(p.work, "rev-parse", "main")
    alone = run_git(p.work, "commit-tree", "-m", "no history in common", "main^{tree}")
    p.sha = p.imported(p.commit({"b.py": "1\n"}))
    run_git(p.work, "update-ref", "refs/heads/main", alone, old)  # `git diff main...branch` finds no common commit
    assert p.push()["code"] == "OK" and p.open() is None
    assert p.gh.prs[0]["sent"]["body"] == body and written(p) == 0


def test_a_task_that_changed_no_file_says_so(p):
    p.task({"a.py": "1\n"})
    run_git(p.work, "rm", "-q", "a.py")
    part, _ = text(p, p.imported(p.commit({}, "take it out again")))
    assert part == "This task changes no file."
