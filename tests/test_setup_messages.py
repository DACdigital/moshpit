"""moshpit says what a new setup still misses: pull requests in supervised mode, the built web pages, and the keys of the
forge section. Tokens are FAKE."""

import pytest
import yaml

from moshpit.api import project_detail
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


def test_a_supervised_project_with_push_and_forge_says_that_it_opens_no_pull_request(setup):
    assert setup(push=PUSH, forge=FORGE)["pr_note"] == SUPERVISED
    assert setup("autonomous", push=PUSH, forge=FORGE)["pr_note"] is None


@pytest.mark.parametrize("sections", [{}, {"push": PUSH}, {"forge": FORGE}], ids=["nothing", "push", "forge"])
def test_a_project_not_set_up_for_pull_requests_gets_no_such_note(setup, sections):
    assert setup(**sections)["pr_note"] is None


def test_a_config_that_cannot_be_read_gives_no_such_note(setup, conn, data_dir):
    setup(push=PUSH, forge=FORGE)
    (data_dir / "integrations.yaml").write_text("- not\n- a mapping\n")
    assert project_detail(conn, "p", data_dir)["pr_note"] is None


# the built web pages -----------------------------------------------------------------------------------------------

# the real command line, up to the moment the server would listen
SERVE = "import uvicorn, moshpit\nuvicorn.run = lambda app, **k: print('listening')\nmoshpit.main()\n"


def test_serve_says_that_the_web_pages_are_not_built_and_how_to_build_them(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    env = {"MOSHPIT_UI_DIST": str(dist), "HOME": str(tmp_path)}
    r = child(SERVE, "serve", "--db", str(tmp_path / "data" / "x.db"), env=env)
    assert r.returncode == 0 and "listening" in r.stdout, output(r)  # it says so and goes on
    assert "UI not built" in r.stderr and "npm install && npm run build" in r.stderr and str(dist) in r.stderr
    (dist / "index.html").write_text("<html></html>")
    r = child(SERVE, "serve", "--db", str(tmp_path / "data" / "x.db"), env=env)
    assert "listening" in r.stdout and "UI not built" not in output(r)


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
