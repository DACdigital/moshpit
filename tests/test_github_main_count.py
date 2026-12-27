"""The project page says how many commits of the project's main are not on GitHub, and a person can ask moshpit to look at
GitHub's main now. The server is a local bare repo behind a fake ssh. Keys are FAKE."""

import asyncio
import shutil
import subprocess

import pytest

from moshpit import stops
from moshpit.flow import github_main
from tests.conftest import run_git
from tests.test_flow import build_flow  # noqa: F401  (fixture)
from tests.test_github_main import a  # noqa: F401  (fixture)
from tests.test_open_pr import configure
from tests.test_post_guard import HOLDS
from tests.test_push_caller import forge  # noqa: F401  (fixture)

LOCAL = "http://127.0.0.1:8787"
UI = {"origin": LOCAL, "sec-fetch-site": "same-origin"}  # what a browser sends from moshpit's own page
LOOK = f"{LOCAL}/v1/projects/demo/github-main/look"


@pytest.fixture
def n(a):  # noqa: F811
    a.ahead = lambda: a.f.get("/next").json()["github_main"]["ahead"]
    a.ask = lambda: a.f.c.post(LOOK, headers=UI)

    def commit(name):
        (a.f.repo / name).write_text("x\n")
        a.f.git("add", name)
        a.f.git("commit", "-q", "-m", name)
    a.commit = commit
    return a


# ---------------------------------------------------------------- the count


def test_the_count_follows_the_projects_main(n):
    n.ask()
    first = n.ahead()
    n.commit("one.txt")
    n.commit("two.txt")
    assert n.ahead() == first + 2  # at once, with no look
    run_git(n.f.repo, "push", "-q", str(n.server), "main:refs/heads/main")
    n.ask()
    assert n.ahead() == 0


def test_the_merge_commit_of_a_look_counts_too(n):
    n.commit("one.txt")
    n.ask()
    before = n.ahead()
    n.on_github("a.txt", "a\n")
    assert n.ahead() == before  # what is only on GitHub is not in this count
    n.ask()
    assert n.ahead() == before + 1


def test_a_look_that_a_person_must_decide_still_counts(n):
    n.ask()
    before = n.ahead()
    n.on_github("README.md", "there\n")
    (n.f.repo / "README.md").write_text("here\n")
    n.f.git("commit", "-q", "-a", "-m", "here")
    assert n.ask().json()["code"] == "CONFLICT" and n.ahead() == before + 1


def test_before_the_first_look_the_count_is_unknown(n):
    assert n.ahead() is None


def test_a_first_look_that_fails_has_seen_nothing(n):
    shutil.rmtree(n.server)
    assert n.ask().json()["outcome"] == "failed"
    assert n.f.get("/next").json()["github_main"] == {"ahead": None, "looked": False} and len(n.page()) == 1


def test_a_commit_that_git_removed_from_the_project_is_passed_over(n):
    """A commit in conflict is copied, but no branch has it: git removes it some day. The one before it counts."""
    n.ask()
    before = n.ahead()
    sha = n.on_github("README.md", "there\n")
    (n.f.repo / "README.md").write_text("here\n")
    n.f.git("commit", "-q", "-a", "-m", "here")
    assert n.ask().json()["code"] == "CONFLICT"
    n.f.git("reflog", "expire", "--expire=now", "--all")
    n.f.git("gc", "-q", "--prune=now")
    with pytest.raises(subprocess.CalledProcessError):
        n.f.git("cat-file", "-e", sha)
    assert n.ahead() == before + 1


def test_a_look_by_itself_tells_the_open_page_when_the_count_changes(n, monkeypatch):
    bus, seen = n.f.c.app.state.bus, []
    real = bus.publish
    monkeypatch.setattr(bus, "publish", lambda event: (seen.append(event["kind"]), real(event)))
    n.look()
    n.idle()
    assert n.ahead() is not None and n.page() == [] and seen.count("push") == 1
    n.look()
    n.idle()
    assert seen.count("push") == 1  # nothing changed


def test_after_a_rewritten_main_the_last_commit_that_was_taken_counts(n):
    n.commit("one.txt")
    n.on_github("a.txt", "a\n")
    n.ask()
    before = n.ahead()
    run_git(n.dir / "there", "commit", "-q", "--amend", "-m", "rewritten")
    run_git(n.dir / "there", "push", "-q", "-f", "origin", "HEAD:refs/heads/main")
    assert n.ask().json()["code"] == "REWRITTEN" and n.ahead() == before and before >= 2


def test_a_project_that_is_not_on_github_has_no_count_and_no_look(forge):  # noqa: F811
    assert forge.f.get("/next").json()["github_main"] is None
    r = forge.f.c.post(LOOK, headers=UI)
    assert r.status_code == 409 and r.json()["error"]["code"] == "GITHUB_OFF"
    assert not (forge.dir / "calls").exists()


def test_a_project_with_the_push_but_no_forge_section_has_no_count(n):
    n.ask()
    configure(n.data, "demo", n.key, forge=None)
    assert n.f.get("/next").json()["github_main"] is None


def test_the_count_needs_no_server_and_does_not_block_the_others(n, monkeypatch):
    n.ask()
    before, calls, real, on_loop = n.ahead(), (n.dir / "calls").read_text(), github_main.ahead, []

    def ahead(*args):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return real(*args)
    monkeypatch.setattr(github_main, "ahead", ahead)
    shutil.rmtree(n.server)
    n.commit("one.txt")
    assert n.ahead() == before + 1 and on_loop == [False]
    assert (n.dir / "calls").read_text() == calls


def test_a_count_that_git_cannot_make_does_not_break_the_page(n):
    n.ask()
    with n.flow.conn() as c:
        c.execute("UPDATE project SET main_branch = 'gone'")
        c.commit()
    r = n.f.get("/next")
    assert r.status_code == 200 and r.json()["github_main"] == {"ahead": None, "looked": True}


# ---------------------------------------------------------------- the button


@pytest.mark.parametrize(("headers", "code"), [
    ({}, "FOREIGN_ORIGIN"),  # a program that is no browser
    ({"origin": "http://evil.example", "sec-fetch-site": "cross-site"}, "FOREIGN_ORIGIN"),
    (UI | {"host": "192.168.1.5:8787", "origin": "http://192.168.1.5:8787"}, "FOREIGN_HOST"),
])
def test_only_the_ui_on_this_computer_can_ask(n, headers, code):
    sha = n.on_github("a.txt", "a\n")
    r = n.f.c.post(LOOK, headers=headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == code and not n.has(sha)


def test_a_person_asks_and_gets_the_result(n):
    sha = n.on_github("a.txt", "a\n")
    assert n.ask().json()["outcome"] == "taken" and n.has(sha)  # it is done when the answer comes
    assert n.ask().json() == {"outcome": "same", "code": "SAME", "text": ""}
    n.on_github("package.json", "{}\n")
    out = n.ask().json()
    assert out["outcome"] == "refused" and "package.json" in out["text"] and out["text"] in n.page()


@pytest.mark.parametrize("name", ["kill", "paused"])
def test_a_stop_refuses_the_look_and_the_button_does_not_lift_it(n, name):
    hold, _ = HOLDS[name]
    sha = n.on_github("a.txt", "a\n")
    with n.flow.conn() as c:
        hold(c, "demo")
        c.commit()
    r = n.ask()
    assert r.status_code == 409 and "stopped or paused" in r.json()["error"]["message"]
    assert not n.has(sha) and n.steps() == []  # the person asks again; nothing runs later by itself
    with n.flow.conn() as c:
        assert stops.holds_posts(c, "demo")


def test_a_project_that_does_not_exist_has_no_look(n):
    r = n.f.c.post(LOOK.replace("demo", "none"), headers=UI)
    assert r.status_code == 404 and r.json()["error"]["code"] == "PROJECT_NOT_FOUND"
