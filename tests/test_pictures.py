"""moshpit's own pictures of a UI change (flow/pictures.py): a fresh checkout of one commit, its app and a browser.
The app tells what it saw by the address it sends the page to."""

import os
import shutil
import struct
import threading
from pathlib import Path

import pytest

from moshpit.flow import browser, pictures
from moshpit.flow.render import find_chrome
from tests.conftest import init_repo, run_git

pytestmark = [pytest.mark.usefixtures("real_home"), pytest.mark.skipif(not find_chrome(), reason="no browser")]
URL = "http://127.0.0.1:{port}/"
SETUP = ["python3", "setup.py"]
START = ["python3", "app.py", "{port}"]
APP = """
import http.server, os, sys
VERSION = "%s"
def seen(path):
    try:
        return open(path).read().strip()
    except OSError:
        return "nothing"
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        to = {"/": "/" + VERSION, "/setup": "/by-" + seen("made.txt"),
              "/outside": "/read-" + seen(seen("where.txt")), "/away": "http://127.0.0.1:1/",
              "/login-only": "/login", "/where": "/at" + os.getcwd()}.get(self.path)
        if self.path == "/dies":
            os._exit(1)
        self.send_response(302 if to else 200)
        if to:
            self.send_header("Location", to)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<h1>page</h1>")
    def log_message(self, *args):
        pass
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Page).serve_forever()
"""


def commit(folder, files):
    for name, text in files.items():
        (folder / name).write_text(text)
    run_git(folder, "add", "-A")
    run_git(folder, "commit", "-qm", "change")
    return run_git(folder, "rev-parse", "HEAD").strip()


@pytest.fixture
def project(tmp_path):
    """A project with its base commit on main and a builder's folder."""
    repo = tmp_path / "repo"
    init_repo(repo)
    base = commit(repo, {"app.py": APP % "old", "setup.py": "open('made.txt', 'w').write('base')\n"})
    builder = repo / ".worktrees" / "T-1"
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-1", str(builder))
    return repo, base, builder


def take(repo, base, head, pages=("/",), **kw):
    return pictures.take(repo, **{"base": base, "commit": head, "pages": list(pages), "setup": SETUP,
                                  "command": START, "url": URL, "app_hide": [], **kw})


def reached(taken):
    return [(s.page, s.reached.rsplit("4173", 1)[-1], s.size) for s in taken.shots]


def left(repo):
    return run_git(repo, "worktree", "list", "--porcelain").count("worktree ")


def test_each_page_is_pictured_at_both_sizes_from_the_commit_alone(project):
    repo, base, builder = project
    head = commit(builder, {"app.py": APP % "new"})
    (builder / "app.py").write_text(APP % "uncommitted")
    taken = take(repo, base, head, ["/", "/b"])
    assert taken.reason is None and taken.commit == head and not taken.old_packages
    assert reached(taken) == [("/", "/new", "phone"), ("/", "/new", "desktop"), ("/b", "/b", "phone"),
                              ("/b", "/b", "desktop")]
    widths = [struct.unpack(">I", s.png[16:20])[0] for s in taken.shots]
    assert widths == [browser.SIZES[s.size][0] for s in taken.shots]
    assert left(repo) == 2  # the project and the builder's folder


def test_setup_runs_the_base_commit_not_the_builders(project):
    repo, base, builder = project
    head = commit(builder, {"setup.py": "open('made.txt', 'w').write('builder')\n"})
    assert reached(take(repo, base, head, ["/setup"]))[0][1] == "/by-base"


def test_a_file_the_commit_tracks_replaces_the_one_setup_made(project):
    repo, base, builder = project
    head = commit(builder, {"made.txt": "tracked"})
    assert reached(take(repo, base, head, ["/setup"]))[0][1] == "/by-tracked"


@pytest.mark.parametrize("where", ["in the project", "named by the caller"])
def test_the_app_cannot_read_what_is_hidden_from_it(project, tmp_path, monkeypatch, where):
    """A folder on PATH is shown to a project command, so only the hiding keeps it out."""
    repo, base, builder = project
    folder = (builder if where == "in the project" else tmp_path / "private") / "bin"
    folder.mkdir(parents=True)
    (folder / "uncommitted.txt").write_text("secret")
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    head = commit(repo, {"where.txt": str(folder / "uncommitted.txt")})
    hide = [] if where == "in the project" else [folder.parent]
    assert reached(take(repo, base, head, ["/outside"], app_hide=hide))[0][1] == "/read-nothing"


def test_setup_runs_no_program_of_the_project_that_is_on_the_path(project, monkeypatch):
    repo, base, builder = project
    (builder / "bin").mkdir()
    (builder / "bin" / "python3").write_text("#!/bin/sh\necho builder > made.txt\n")
    (builder / "bin" / "python3").chmod(0o755)
    monkeypatch.setenv("PATH", f"{builder / 'bin'}{os.pathsep}{os.environ['PATH']}")
    assert reached(take(repo, base, base, ["/setup"]))[0][1] == "/by-base"


def test_a_commit_with_no_history_in_common_gives_a_reason(project):
    repo, base, builder = project
    run_git(builder, "checkout", "-q", "--orphan", "other")
    head = commit(builder, {"app.py": APP % "other"})
    taken = take(repo, base, head)
    assert taken.shots == [] and taken.reason == "the pictures could not be taken"


def test_a_commit_that_git_is_not_run_on_gives_a_reason(project):
    repo, _, _ = project
    names = "".join(f'[submodule "m{n}"]\n\tpath = m{n}\n\tignore = all\n' for n in range(501))
    base = commit(repo, {".gitmodules": names})
    taken = take(repo, base, base)
    assert taken.shots == [] and taken.reason == "the pictures could not be taken"


def test_folders_without_write_rights_do_not_keep_the_temp_folder(project):
    repo, base, _ = project
    base = commit(repo, {"setup.py": "import os\nos.makedirs('pk/a')\nopen('pk/a/f', 'w').write('1')\n"
                                     "os.chmod('pk/a', 0o555)\nos.chmod('pk', 0o555)\n"})
    at = reached(take(repo, base, base, ["/where"]))[0][1].removeprefix("/at")
    assert Path(at).name == "checkout" and not Path(at).parent.exists()


def test_a_project_with_sha256_commit_ids_is_pictured(tmp_path):
    repo = tmp_path / "sha256"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main", "--object-format=sha256")
    base = commit(repo, {"app.py": APP % "long", "setup.py": ""})
    assert len(base) == 64
    assert reached(take(repo, base, base))[0][1] == "/long"


def test_a_changed_dependency_file_says_the_packages_are_old(project):
    repo, base, builder = project
    head = commit(builder, {"requirements.txt": "httpx\n"})
    assert take(repo, base, head).old_packages is True


def test_a_changed_file_with_a_name_that_is_not_utf8_does_not_cost_the_pictures(project):
    repo, base, builder = project
    head = commit(builder, {os.fsdecode(b"caf\xe9.txt"): "x\n", "requirements.txt": "httpx\n"})
    taken = take(repo, base, head)
    assert [s.size for s in taken.shots] == ["phone", "desktop"] and taken.old_packages is True and taken.reason is None


class Session:
    def __init__(self, stop):
        self.stop, self.opened = stop, []

    def open(self, page):
        self.opened.append(page)
        self.stop.set()
        return page

    def picture(self, size):
        return b"png"

    def close(self):
        return True


def test_a_stop_during_setup_ends_it_and_starts_no_app(project):
    repo, base, builder = project
    head = commit(builder, {"x.txt": "x\n"})
    stop, started, took = threading.Event(), [], []
    threading.Timer(1, stop.set).start()
    taking = threading.Thread(target=lambda: took.append(take(
        repo, base, head, setup=["python3", "-c", "import threading; threading.Event().wait(90)"], stop=stop,
        start=lambda *a, **kw: started.append(1))), daemon=True)
    taking.start()
    taking.join(45)  # well before the command would end by itself
    assert not taking.is_alive()
    assert started == [] and took[0].shots == [] and took[0].reason == pictures.STOPPED


def test_a_stop_between_two_pages_opens_no_second_one(project):
    repo, base, _ = project
    stop = threading.Event()
    session = Session(stop)
    taken = take(repo, base, base, pages=("/a", "/b"), setup=None, stop=stop, start=lambda *a, **kw: session)
    assert session.opened == ["/a"] and taken.reason == pictures.STOPPED


def test_a_token_in_a_failed_pages_path_is_not_in_the_reason(project):
    repo, base, _ = project
    token = "sk-ant-api03-" + "A" * 40

    class Fails(Session):
        def open(self, page):
            raise browser.Refused("bad_path")

    taken = take(repo, base, base, pages=(f"/reset/{token}",), setup=None,
                 start=lambda *a, **kw: Fails(threading.Event()))
    assert token not in taken.reason and taken.reason.startswith("/reset/<secret>: ")


def test_the_checkout_enters_no_submodule_and_runs_no_filter_or_hook_of_the_project(project, tmp_path):
    """moshpit checks out with a git dir of its own: what the project's config names is not there."""
    repo, _, builder = project
    ran = tmp_path / "ran"
    hooks = repo / ".git" / "hooks"
    (hooks / "post-checkout").write_text(f"#!/bin/sh\necho hook >> {ran}\n")
    (hooks / "post-checkout").chmod(0o755)
    for key, value in (("filter.mark.smudge", f"sh -c 'echo filter >> {ran}; cat'"), ("submodule.recurse", "true"),
                       ("submodule.sm.url", str(repo)), ("submodule.sm.active", "true")):
        run_git(repo, "config", key, value)
    (builder / ".gitattributes").write_text("*.txt filter=mark\n")
    (builder / ".gitmodules").write_text(f'[submodule "sm"]\n\tpath = sm\n\turl = {repo}\n\tupdate = checkout\n')
    (builder / "a.txt").write_text("x\n")
    sub = run_git(repo, "rev-parse", "HEAD").strip()
    run_git(builder, "add", ".gitattributes", ".gitmodules", "a.txt")
    run_git(builder, "update-index", "--add", "--cacheinfo", f"160000,{sub},sm")
    run_git(builder, "commit", "-qm", "a submodule and a filter")
    head = run_git(builder, "rev-parse", "HEAD").strip()
    ran.unlink(missing_ok=True)  # the builder's own commands may have run them
    seen = {}

    def start(command, url, *, cwd, **kw):
        seen.update(entered=sorted(p.name for p in (cwd / "sm").iterdir()), text=(cwd / "a.txt").read_text())
        raise browser.BrowserError("enough was seen")

    take(repo, head, head, setup=None, start=start)
    assert seen == {"entered": [], "text": "x\n"} and not ran.exists()


def test_it_starts_the_command_it_was_given_and_none_the_commit_names(project):
    repo, base, builder = project
    other = "mobile_start: [sh, -c, other]\nmobile_check: {url: 'http://127.0.0.1:{port}/other'}\n"
    (builder / ".moshpit").mkdir(exist_ok=True)
    head = commit(builder, {".moshpit/project.yaml": other, "package.json": '{"scripts": {"start": "other"}}'})
    seen = []

    def start(command, url, **kw):
        seen.append((command, url))
        raise browser.BrowserError("enough was seen")

    take(repo, base, head, setup=None, start=start)
    assert seen == [(START, URL)]


@pytest.mark.parametrize("name", ["main", "task/T-1", "HEAD", "", "--force", "abc123"])
@pytest.mark.parametrize("which", ["base", "commit"])
def test_only_a_whole_commit_id_is_taken(project, which, name):
    repo, base, _ = project
    taken = take(repo, **{"base": base, "head": base, **{{"commit": "head"}.get(which, which): name}})
    assert taken.shots == [] and taken.reason == "there is no recorded commit"


@pytest.mark.parametrize(("change", "kw", "reason"), [
    ({}, {"pages": []}, "no page was named"),
    ({}, {"base": "0" * 40}, "the commit could not be checked out"),
    ({}, {"head": "0" * 40}, "the commit could not be checked out"),
    ({}, {"setup": ["python3", "-c", "print('TOKEN'); raise SystemExit(1)"]}, "the setup command failed"),
    ({"app.py": "raise SystemExit(1)\n"}, {}, "app did not start"),
])
def test_what_fails_gives_a_reason_and_leaves_nothing(project, change, kw, reason):
    repo, base, builder = project
    head = commit(builder, change) if change else base
    taken = take(repo, **{"base": base, "head": head, **kw})
    assert taken.shots == [] and reason in taken.reason and "TOKEN" not in taken.reason
    assert left(repo) == 2


def test_a_page_that_cannot_be_opened_does_not_lose_the_others(project):
    repo, base, _ = project
    taken = take(repo, base, base, ["//elsewhere", "/b"])
    assert [r[0] for r in reached(taken)] == ["/b", "/b"] and "//elsewhere" in taken.reason


def test_the_address_the_page_ended_on_is_kept_and_one_that_left_the_app_is_not_pictured(project):
    repo, base, _ = project
    taken = take(repo, base, base, ["/login-only", "/away", "/b"])
    assert [r[:2] for r in reached(taken)][::2] == [("/login-only", "/login"), ("/b", "/b")]
    assert taken.reason.startswith("/away: ")


@pytest.mark.parametrize("odd", ["/\ud800", "/a b%zz", "/" + "x" * 5000])
def test_an_odd_page_path_costs_at_most_its_own_picture(project, odd):
    repo, base, _ = project
    taken = take(repo, base, base, [odd, "/b"])
    assert [r[0] for r in reached(taken)][-2:] == ["/b", "/b"]
    said = [taken.reason or "", *(s.page for s in taken.shots)]
    assert all(t.encode() is not None and len(t) < 3000 for t in said)  # it can be stored


def test_a_page_that_ends_the_app_does_not_lose_the_pages_before_it(project):
    repo, base, _ = project
    taken = take(repo, base, base, ["/b", "/dies", "/c"])
    assert [r[0] for r in reached(taken)] == ["/b", "/b", "/c", "/c"] and "/dies: " in taken.reason
    assert left(repo) == 2


def test_setup_gets_no_git_folder_and_cannot_reach_the_one_moshpit_uses(project):
    repo, base, _ = project
    probe = ("import os\nseen = [p for p in ('.git', '../git/config') if os.path.exists(p)]\n"
             "open('made.txt', 'w').write('-'.join(seen).replace('/', '_') or 'none')\n")
    base = commit(repo, {"setup.py": probe})
    assert reached(take(repo, base, base, ["/setup"]))[0][1] == "/by-none"


def test_the_checkout_is_removed_afterwards(project):
    repo, base, _ = project
    at = reached(take(repo, base, base, ["/where"]))[0][1].removeprefix("/at")
    assert Path(at).name == "checkout" and not Path(at).parent.exists()


def test_a_folder_that_is_no_project_checkout_gives_a_reason(project):
    repo, base, builder = project
    taken = take(builder, base, base)
    assert taken.shots == [] and taken.reason == "the pictures could not be taken"


class Stuck:
    """A session that fails on its first page and is not seen to end."""

    def open(self, path):
        raise browser.BrowserError("the browser session ended")

    def close(self):
        return False


@pytest.mark.parametrize("fails", ["at the start", "on a page"])
def test_a_session_that_is_not_seen_to_end_keeps_its_folder_and_no_other_starts(project, fails):
    repo, base, _ = project
    folders = []

    def start(command, url, *, cwd, **kw):
        folders.append(Path(cwd))
        if fails == "on a page":
            return Stuck()
        error = browser.BrowserError("the app did not start")
        error.still_running = Stuck()
        raise error

    taken = take(repo, base, base, ["/", "/b"], start=start)
    assert taken.shots == [] and len(folders) == 1
    assert folders[0].is_dir()  # something may still write there
    shutil.rmtree(folders[0].parent)
