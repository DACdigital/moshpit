"""The manual GitLab check: argument handling and the step logic with a fake glab. Nothing here touches a real GitLab."""

import os
import stat
import subprocess
import threading

import pytest

from tests import waiting
from tests.forge_helpers import scoped_gitlab
from tests.test_gitlab import FakeGlab
from tools import gitlab_sandbox_check as chk

TOKEN = "FAKE-sandbox-token"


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
    assert chk.run_checks(scoped_gitlab(g), 7, lines.append, sha="abc1234") is True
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
    assert chk.run_checks(scoped_gitlab(g), 7, lines.append) is False
    out = "\n".join(lines)
    assert out.startswith("FAIL step 1") and "403" in out
    assert "zed" not in out and "glpat" not in out and "Sandbox check" not in out and len(lines) == 1  # stops at the first FAIL


def test_the_lines_picked_are_one_added_one_context_and_one_removed():
    patch = "@@ -10,4 +10,4 @@\n a\n-old\n+new\n c\n d\n"  # 10 context, 11 added, 12 and 13 context
    g = StatefulGlab(diff_pages=[[{"old_path": "src/a.py", "new_path": "src/a.py", "diff": patch}]])
    picked = chk._pick(scoped_gitlab(g), 7)
    assert picked["path"] == "src/a.py" and picked["added"] == 11 and picked["context"] in (10, 12, 13)
    assert picked["removed"] == 11  # the old-side number of the removed line


def test_round_1_comments_on_an_added_line_and_on_a_context_line_and_says_so():
    patch = "@@ -10,3 +10,4 @@\n a\n+b\n c\n d\n"
    g, lines = StatefulGlab(diff_pages=[[{"old_path": "src/a.py", "new_path": "src/a.py", "diff": patch}]]), []
    assert chk.run_checks(scoped_gitlab(g), 7, lines.append) is True
    positions = [b["position"] for m, p, b in g.writes() if p.endswith("/discussions")][:2]
    assert [("old_line" in x) for x in positions] == [False, True]  # added: new_line only; context: both
    assert "added" in lines[0] and "context" in lines[0]


def test_a_diff_with_no_added_line_is_a_clear_failed_setup():
    patch = "@@ -1,2 +1,2 @@\n a\n b\n"
    lines: list[str] = []
    g = StatefulGlab(diff_pages=[[{"old_path": "x.py", "new_path": "x.py", "diff": patch}]])
    assert chk.run_checks(scoped_gitlab(g), 7, lines.append) is False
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
    assert chk.run_checks(scoped_gitlab(ThirdRejected()), 7, lines.append) is False
    assert lines[-1].startswith("FAIL step 4")


def test_a_merge_request_without_a_diff_is_a_failed_setup():
    lines: list[str] = []
    assert chk.run_checks(scoped_gitlab(StatefulGlab(diff_pages=[[]])), 7, lines.append) is False
    assert lines[0].startswith("FAIL setup")


def test_a_summary_note_that_cannot_be_found_is_a_failed_step():
    class Reposting(StatefulGlab):
        def answer(self, method, path, body):
            if method == "GET" and path.endswith("/notes"):
                return []  # the marker is never found
            return super().answer(method, path, body)
    lines: list[str] = []
    assert chk.run_checks(scoped_gitlab(Reposting()), 7, lines.append) is False
    assert lines[0].startswith("FAIL step 1")  # the summary note is not found in the list


# arguments ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [
    [], ["--host", "gitlab.example.com"], ["--host", "gitlab.example.com", "--project", "acme/repo"],
    ["--project", "acme/repo", "--mr-iid", "1"], ["--host", "gitlab.example.com", "--mr-iid", "1"],
    ["--host", "https://gitlab.example.com", "--project", "acme/repo", "--mr-iid", "1"],
    ["--host", "gitlab.example.com/x", "--project", "acme/repo", "--mr-iid", "1"],
    ["--host", "gitlab.example.com", "--project", "2522", "--mr-iid", "1"],  # the id is not accepted: the path is
    ["--host", "gitlab.example.com", "--project", "acme/repo/../x", "--mr-iid", "1"],
    ["--host", "gitlab.example.com", "--project", "acme/repo", "--mr-iid", "0"],
    ["--host", "gitlab.example.com", "--project", "acme/repo", "--mr-iid", "1", "--sha", "not a sha"],
])
def test_host_project_and_mr_are_all_required_and_checked(argv, capsys):
    with pytest.raises(SystemExit) as e:
        chk.parse(argv)
    assert e.value.code == 2


def test_valid_arguments_parse():
    a = chk.parse(["--host", "gitlab.example.com:8443", "--project", "group/sub/repo", "--mr-iid", "1", "--sha", "abc1234",
                   "--token-file", "/FAKE/t"])
    assert (a.host, a.project, a.mr_iid, a.sha, a.token_file) == ("gitlab.example.com:8443", "group/sub/repo", 1,
                                                                  "abc1234", "/FAKE/t")


ARGV = ["--host", "gitlab.com", "--project", "acme/repo", "--mr-iid", "7"]


def _token_file(tmp_path, text=TOKEN + "\n", mode=0o600):
    p = tmp_path / "sandbox.token"
    p.write_text(text)
    p.chmod(mode)
    return str(p)


def test_main_builds_the_host_from_the_arguments_and_a_token_file(capsys, tmp_path):
    fake, envs, cwds = StatefulGlab(), [], []

    def runner(argv, stdin=None, cwd=None, env=None):
        envs.append(env)
        cwds.append(cwd)
        return fake(argv, stdin=stdin, cwd=cwd, env=env)
    assert chk.main([*ARGV, "--token-file", _token_file(tmp_path)], runner=runner) == 0
    out = capsys.readouterr()
    assert out.out.count("PASS step") == 4
    assert envs and all(e["GITLAB_TOKEN"] == TOKEN and "GLAB_CONFIG_DIR" in e for e in envs)
    assert all(c == e["HOME"] for c, e in zip(cwds, envs, strict=True))  # the neutral dir, never the cwd of the person
    assert TOKEN not in out.out + out.err


def test_main_asks_for_the_token_when_there_is_no_file_and_never_prints_it(capsys):
    fake, envs, asked = StatefulGlab(), [], []

    def runner(argv, stdin=None, cwd=None, env=None):
        envs.append(env)
        return fake(argv, stdin=stdin, cwd=cwd, env=env)

    def prompt(text):
        asked.append(text)
        return TOKEN
    assert chk.main(ARGV, runner=runner, prompt=prompt) == 0
    out = capsys.readouterr()
    assert len(asked) == 1 and TOKEN not in asked[0] and TOKEN not in out.out + out.err
    assert all(e["GITLAB_TOKEN"] == TOKEN for e in envs)


@pytest.mark.parametrize("text,mode", [("", 0o600), ("  \n", 0o600), (TOKEN, 0o644)])
def test_main_refuses_an_empty_or_open_token_file_without_a_call(capsys, tmp_path, text, mode):
    called = []
    rc = chk.main([*ARGV, "--token-file", _token_file(tmp_path, text, mode)],
                  runner=lambda *a, **k: called.append(a))
    out = capsys.readouterr()
    assert rc == 1 and not called and TOKEN not in out.out + out.err


def test_main_refuses_a_symlink_token_file_without_a_call(capsys, tmp_path):
    target = tmp_path / "real.token"
    target.write_text(TOKEN + "\n")
    target.chmod(0o600)
    link = tmp_path / "link.token"
    link.symlink_to(target)  # a link to a readable token must be refused, not followed
    called = []
    rc = chk.main([*ARGV, "--token-file", str(link)], runner=lambda *a, **k: called.append(a))
    out = capsys.readouterr()
    assert rc == 1 and not called and TOKEN not in out.out + out.err
    assert target.read_text() == TOKEN + "\n"  # the target was left alone


def test_main_refuses_a_fifo_token_file_without_hanging(capsys, tmp_path):
    fifo = tmp_path / "fifo.token"
    os.mkfifo(fifo)  # opening a FIFO for reading waits for a writer unless the open is non-blocking
    called, result = [], []
    t = threading.Thread(target=lambda: result.append(chk.main([*ARGV, "--token-file", str(fifo)],
                                                               runner=lambda *a, **k: called.append(a))), daemon=True)
    t.start()
    try:
        # a guard that is gone leaves main blocked in open(): fail after 5 s, not at the global test timeout
        waiting.until(lambda: result, "main returns for a FIFO token file", wait_s=5, observe=lambda: "main is blocked")
    finally:
        try:  # release a main that is blocked in open(), so no thread outlives the test
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
        t.join(5)
    out = capsys.readouterr()
    assert result == [1] and not called and TOKEN not in out.out + out.err
    assert "the token file is not a regular file" in out.out


def test_main_refuses_an_empty_prompt_answer_without_a_call(capsys):
    called = []
    assert chk.main(ARGV, runner=lambda *a, **k: called.append(a), prompt=lambda t: "  ") == 1
    assert not called


def test_main_keeps_its_scratch_dir_private_and_removes_it(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(chk.tempfile, "tempdir", str(tmp_path))
    fake = StatefulGlab()

    def runner(argv, stdin=None, cwd=None, env=None):
        parent = os.path.dirname(os.path.dirname(cwd))  # <scratch>/gh/<home>
        seen.append(stat.S_IMODE(os.stat(parent).st_mode))
        return fake(argv, stdin=stdin, cwd=cwd, env=env)
    assert chk.main(ARGV, runner=runner, prompt=lambda t: TOKEN) == 0
    assert seen and set(seen) == {0o700}
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("moshpit-sandbox")]


def test_the_check_is_not_part_of_the_test_run():
    import pathlib
    assert not pathlib.Path(chk.__file__).name.startswith("test_")  # pytest never collects it


def _pick_patch(patch):
    g = StatefulGlab(diff_pages=[[{"old_path": "src/a.py", "new_path": "src/a.py", "diff": patch}]])
    return chk._pick(scoped_gitlab(g), 7)


@pytest.mark.parametrize("patch,expected", [
    ("@@ -10,2 +10,3 @@\n+x\n a\n-old\n", 11),  # an added line first does not move the old counter
    ("@@ -10,3 +10,3 @@\n-old\n a\n+n\n b\n", 10),  # a removed line first
    ("@@ -10,4 +10,4 @@\n a\n+x\n b\n-old\n+y\n", 12),  # mixed
])
def test_the_removed_line_number_is_on_the_old_side(patch, expected):
    assert chk._removed_old_line(patch) == expected
    assert _pick_patch(patch)["removed"] == expected


def test_a_removed_line_that_starts_with_two_dashes_is_found():
    patch = "@@ -1,3 +1,3 @@\n a\n--- a sql comment\n+x\n b\n"  # the removed text is "-- a sql comment"
    assert _pick_patch(patch)["removed"] == 2
    assert chk._removed_old_line(patch) == 2


def test_a_hunk_header_is_never_read_as_a_removed_line_and_file_headers_are_not_in_the_patch():
    assert chk._removed_old_line("@@ -1,2 +1,3 @@\n a\n+x\n b\n") is None


def test_a_new_file_has_only_added_lines_and_gets_an_added_line_without_a_context_line():
    patch = "@@ -0,0 +1,3 @@\n+a\n+b\n+c\n"
    picked = _pick_patch(patch)
    assert picked["added"] == 1 and picked["context"] is None
    g, lines = StatefulGlab(diff_pages=[[{"old_path": "n.py", "new_path": "n.py", "diff": patch}]]), []
    assert chk.run_checks(scoped_gitlab(g), 7, lines.append, sha="abc1234") is True
    assert "no unchanged line" in lines[0]
    positions = [b["position"] for m, p, b in g.writes() if p.endswith("/discussions")]
    assert all("old_line" not in x for x in positions)
