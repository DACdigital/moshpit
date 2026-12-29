"""moshpit says what a new setup still misses: pull requests in supervised mode, the built web pages, and the keys of the
forge section. Tokens are FAKE."""

import pytest
import yaml

from moshpit.api import project_detail
from moshpit.flow import forge_flow
from moshpit.integrations import review_post
from tests.forge_helpers import write_token
from tests.test_forge_startup import child, output

SUPERVISED = "No pull requests in supervised mode. Switch to autonomous on the Gates page."
PUSH = {"remote": "git@github.com:acme/repo.git", "key": "~/k"}
FORGE = {"kind": "github", "host": "github.com", "token": "acme", "approved": {"by": "Owner", "at": "2026-12-18"}}


@pytest.fixture
def setup(conn, data_dir):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at, main_branch) "
                 "VALUES ('p', 'u', 'P', '/r', 't', 'main')")
    conn.commit()

    def write(autonomy="supervised", **sections):
        conn.execute("UPDATE project SET autonomy = ?", (autonomy,))
        conn.commit()
        (data_dir / "integrations.yaml").write_text(yaml.safe_dump({"p": sections}))
        return project_detail(conn, "p", data_dir)
    return write


@pytest.fixture
def note(setup, conn, data_dir):
    """The line about pull requests, for a project with these settings and a token file."""
    write_token(data_dir, "acme", "FAKE-token-value")

    def read(autonomy="supervised", **sections):
        setup(autonomy, **sections)
        return forge_flow.supervised_note(conn, dict(conn.execute("SELECT * FROM project").fetchone()))
    return read


@pytest.mark.parametrize("more", [{}, {"task_branches": True, "branches": ["main", "task/*"]}], ids=["plain", "named"])
def test_a_supervised_project_that_would_open_pull_requests_says_that_it_does_not(note, more):
    assert note(push=PUSH | more, forge=FORGE) == SUPERVISED
    assert note("autonomous", push=PUSH | more, forge=FORGE) is None


GITLAB = {"push": PUSH | {"remote": "git@gitlab.com:acme/repo.git"}, "forge": FORGE | {"kind": "gitlab", "host": "gitlab.com"}}
NO_PROMISE = {
    "nothing": {}, "no forge": {"push": PUSH}, "no push": {"forge": FORGE}, "gitlab": GITLAB,
    "push switched off": {"push": PUSH | {"task_branches": False}, "forge": FORGE},
    "branches without task": {"push": PUSH | {"task_branches": True, "branches": ["main"]}, "forge": FORGE},
    "branches not a list": {"push": PUSH | {"branches": "task/*"}, "forge": FORGE},
    "no key": {"push": {"remote": PUSH["remote"], "task_branches": True}, "forge": FORGE},
    "not approved": {"push": PUSH, "forge": FORGE | {"approved": None}},
    "no token file": {"push": PUSH, "forge": FORGE | {"token": "other"}},
}


@pytest.mark.parametrize("sections", NO_PROMISE.values(), ids=NO_PROMISE)
def test_where_autonomous_mode_would_open_none_there_is_no_such_line(note, sections):
    assert note(**sections) is None


def test_a_config_that_cannot_be_read_gives_no_such_line(note, conn, data_dir):
    note(push=PUSH, forge=FORGE)
    (data_dir / "integrations.yaml").write_text("- not\n- a mapping\n")
    assert forge_flow.supervised_note(conn, dict(conn.execute("SELECT * FROM project").fetchone())) is None


# the built web pages -----------------------------------------------------------------------------------------------

# the real command line, up to the moment the server would listen; the code repo is a temporary folder
SERVE = """import pathlib, sys, uvicorn, moshpit, moshpit.api
moshpit.api.__file__ = str(pathlib.Path(sys.argv.pop(), "src/moshpit/api.py"))
uvicorn.run = lambda app, **k: print('listening')
moshpit.main()
"""


@pytest.mark.parametrize("named", [False, True], ids=["ui/dist", "MOSHPIT_UI_DIST"])
def test_serve_says_that_there_are_no_web_pages_and_what_to_do(tmp_path, named):
    dist = tmp_path / "pages" if named else tmp_path / "ui" / "dist"
    dist.mkdir(parents=True)
    env = {"HOME": str(tmp_path), **({"MOSHPIT_UI_DIST": str(dist)} if named else {})}

    def serve():
        return child(SERVE, "serve", "--db", str(tmp_path / "data" / "x.db"), str(tmp_path), env=env)
    r = serve()
    assert r.returncode == 0 and "listening" in r.stdout, output(r)  # it says so and goes on
    assert f"No web pages: {dist} has no index.html." in r.stderr
    assert ("npm install && npm run build" in r.stderr) is not named  # that builds ui/dist, not a folder of your own
    assert ("MOSHPIT_UI_DIST" in r.stderr) is named
    assert ("then reload the page." in r.stderr) is not named  # a build shows without a restart
    assert ("then start moshpit again." in r.stderr) is named
    (dist / "index.html").write_text("<html></html>")
    r = serve()
    assert "listening" in r.stdout and "No web pages" not in output(r)


# the keys of the forge section -------------------------------------------------------------------------------------

def without(key):
    return {k: v for k, v in FORGE.items() if k != key}


@pytest.mark.parametrize(("section", "file", "says"), [
    (without("token"), True, "forge.token"), (FORGE, False, "forge.token"),
    (without("approved"), True, "approved: {by, at}")], ids=["no token key", "no token file", "not approved"])
def test_the_note_about_reviews_names_the_missing_key(setup, conn, data_dir, section, file, says):
    if file:
        write_token(data_dir, "acme", "FAKE-token-value")
    setup(push=PUSH, forge=section)
    project = dict(conn.execute("SELECT * FROM project").fetchone())
    assert review_post.host_for(conn, project, data_dir) is None
    note = project_detail(conn, "p", data_dir)["review_note"]
    assert says in note and "integrations.yaml" in note
    assert "FAKE-token-value" not in note and str(data_dir) not in note
