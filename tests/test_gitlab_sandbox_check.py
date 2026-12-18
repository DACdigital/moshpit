"""The manual GitLab check: argument handling and the step logic with a fake glab. Nothing here touches a real GitLab."""

import subprocess

import pytest

from moshpit.integrations import gitlab
from tests.test_gitlab import FakeGlab
from tools import gitlab_sandbox_check as chk


class StatefulGlab(FakeGlab):
    """FakeGlab that also keeps the discussions, their replies and their resolved state."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.store: list[dict] = []
        self.discussions = [self.store]

    def answer(self, method, path, body):
        out = super().answer(method, path, body)
        p = path.removeprefix("projects/:id/")
        if p.endswith("/discussions") and method == "POST" and isinstance(out, dict):
            self.store.append({"id": out["id"], "notes": [{"id": out["notes"][0]["id"], "resolvable": True,
                                                           "resolved": False, "body": body["body"]}]})
        elif "/discussions/" in p and p.endswith("/notes") and method == "POST":
            d = next(x for x in self.store if x["id"] == p.split("/discussions/")[1].split("/")[0])
            d["notes"].append({"id": 7000 + len(d["notes"]), "body": body["body"]})
        elif "/discussions/" in p and method == "PUT":
            next(x for x in self.store if x["id"] == p.split("/discussions/")[1])["notes"][0]["resolved"] = True
        return out


def test_all_four_steps_pass_and_nothing_appears_twice():
    g, lines = StatefulGlab(), []
    assert chk.run_checks(gitlab.GitLab(g), 7, lines.append, sha="abc1234") is True
    assert [ln.split(" (")[0] for ln in lines] == ["PASS step 1 post a round", "PASS step 2 post it again",
                                                   "PASS step 3 fix reply", "PASS step 4 approval resolves"]
    assert "notes before 1, after 1" in lines[1]
    assert len(g.notes) == 2  # the summary of round 1 once, the approval's summary once
    assert len([1 for m, p, b in g.writes() if p.endswith("/discussions")]) == 3  # 2 + the approval's own
    replies = [b["body"] for m, p, b in g.writes() if "/discussions/d" in p and p.endswith("/notes")]
    assert replies == ["Fixed in abc1234."] * 2
    assert "approve" not in " ".join(" ".join(a) for a in g.argvs)  # no merge request approval call


def test_the_output_has_no_note_text_and_no_error_text():
    g, lines = StatefulGlab(fail={"POST projects/:id/merge_requests/7/notes": "HTTP 403 /home/zed/token glpat-secret"}), []
    assert chk.run_checks(gitlab.GitLab(g), 7, lines.append) is False
    out = "\n".join(lines)
    assert out.startswith("FAIL step 1") and "403" in out
    assert "zed" not in out and "glpat" not in out and "Sandbox check" not in out and len(lines) == 1  # stops at the first FAIL


def test_the_lines_picked_are_one_added_one_context_and_one_removed():
    patch = "@@ -10,4 +10,4 @@\n a\n-old\n+new\n c\n d\n"  # 10 context, 11 added, 12 and 13 context
    g = StatefulGlab(diff_pages=[[{"old_path": "src/a.py", "new_path": "src/a.py", "diff": patch}]])
    picked = chk._pick(gitlab.GitLab(g), 7)
    assert picked["path"] == "src/a.py" and picked["added"] == 11 and picked["context"] in (10, 12, 13)
    assert picked["removed"] == 11  # the old-side number of the removed line


def test_round_1_comments_on_an_added_line_and_on_a_context_line_and_says_so():
    patch = "@@ -10,3 +10,4 @@\n a\n+b\n c\n d\n"
    g, lines = StatefulGlab(diff_pages=[[{"old_path": "src/a.py", "new_path": "src/a.py", "diff": patch}]]), []
    assert chk.run_checks(gitlab.GitLab(g), 7, lines.append) is True
    positions = [b["position"] for m, p, b in g.writes() if p.endswith("/discussions")][:2]
    assert [("old_line" in x) for x in positions] == [False, True]  # added: new_line only; context: both
    assert "added" in lines[0] and "context" in lines[0]


def test_a_diff_with_no_added_line_is_a_clear_failed_setup():
    patch = "@@ -1,2 +1,2 @@\n a\n b\n"
    lines: list[str] = []
    g = StatefulGlab(diff_pages=[[{"old_path": "x.py", "new_path": "x.py", "diff": patch}]])
    assert chk.run_checks(gitlab.GitLab(g), 7, lines.append) is False
    assert lines == ["FAIL setup the merge request diff has no added line to comment on"]
    assert not g.writes()


def test_the_approval_must_have_its_own_open_discussion():
    class ThirdRejected(StatefulGlab):  # GitLab refuses the approval's position: its finding goes in the note
        def answer(self, method, path, body):
            if method == "POST" and path.endswith("/discussions") and self.attempts == 2:
                self.attempts += 1
                return subprocess.CompletedProcess([], 1, "", "400 line_code can't be blank")
            return super().answer(method, path, body)
    lines: list[str] = []
    assert chk.run_checks(gitlab.GitLab(ThirdRejected()), 7, lines.append) is False
    assert lines[-1].startswith("FAIL step 4")


def test_a_merge_request_without_a_diff_is_a_failed_setup():
    lines: list[str] = []
    assert chk.run_checks(gitlab.GitLab(StatefulGlab(diff_pages=[[]])), 7, lines.append) is False
    assert lines[0].startswith("FAIL setup")


def test_a_summary_note_that_cannot_be_found_is_a_failed_step():
    class Reposting(StatefulGlab):
        def answer(self, method, path, body):
            if method == "GET" and path.endswith("/notes"):
                return []  # the marker is never found
            return super().answer(method, path, body)
    lines: list[str] = []
    assert chk.run_checks(gitlab.GitLab(Reposting()), 7, lines.append) is False
    assert lines[0].startswith("FAIL step 1")  # the summary note is not found in the list


# arguments ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [
    [], ["--host", "gitlab.example.com"], ["--host", "gitlab.example.com", "--project-id", "2522"],
    ["--project-id", "2522", "--mr-iid", "1"], ["--host", "gitlab.example.com", "--mr-iid", "1"],
    ["--host", "https://gitlab.example.com", "--project-id", "2522", "--mr-iid", "1"],
    ["--host", "gitlab.example.com/x", "--project-id", "2522", "--mr-iid", "1"],
    ["--host", "gitlab.example.com", "--project-id", "group/repo", "--mr-iid", "1"],
    ["--host", "gitlab.example.com", "--project-id", "2522", "--mr-iid", "0"],
    ["--host", "gitlab.example.com", "--project-id", "2522", "--mr-iid", "1", "--sha", "not a sha"],
])
def test_host_project_and_mr_are_all_required_and_checked(argv, capsys):
    with pytest.raises(SystemExit) as e:
        chk.parse(argv)
    assert e.value.code == 2


def test_valid_arguments_parse():
    a = chk.parse(["--host", "gitlab.example.com:8443", "--project-id", "2522", "--mr-iid", "1", "--sha", "abc1234"])
    assert (a.host, a.project_id, a.mr_iid, a.sha) == ("gitlab.example.com:8443", "2522", 1, "abc1234")


def test_every_call_goes_to_the_given_host_and_project():
    seen: list[list[str]] = []

    def runner(argv, stdin=None, cwd=None):
        seen.append(argv)
    chk.scoped(runner, "gitlab.example.com", "2522")(["glab", "api", "projects/:id/merge_requests/1/notes", "--paginate"])
    assert seen == [["glab", "api", "projects/2522/merge_requests/1/notes", "--hostname", "gitlab.example.com", "--paginate"]]


def test_main_runs_the_steps_through_the_scoped_runner(capsys):
    fake = StatefulGlab()

    def back(argv, stdin=None, cwd=None):  # undo the scoping, then answer like the fake GitLab
        argv = list(argv)
        i = argv.index("--hostname")
        assert argv[i + 1] == "gitlab.example.com" and "projects/2522/" in argv[2]
        del argv[i:i + 2]
        argv[2] = argv[2].replace("projects/2522/", "projects/:id/")
        return fake(argv, stdin=stdin, cwd=cwd)
    assert chk.main(["--host", "gitlab.example.com", "--project-id", "2522", "--mr-iid", "7"], runner=back) == 0
    assert capsys.readouterr().out.count("PASS step") == 4


def test_the_check_is_not_part_of_the_test_run():
    import pathlib
    assert not pathlib.Path(chk.__file__).name.startswith("test_")  # pytest never collects it
