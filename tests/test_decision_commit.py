"""A decision is written to .moshpit/decisions.md and committed as one step: when the commit fails, the file and
the git index are as before. The commit fails for real: a pre-commit hook that refuses it."""

import pytest

from moshpit import db
from moshpit.flow import po
from moshpit.gates.errors import GateError
from tests.conftest import run_git
from tests.decide_failures import refuse_commit_of
from tests.raised_gates import open_gate
from tests.test_exception_decisions import env  # noqa: F401 (env is a fixture)

pytestmark = pytest.mark.usefixtures("repo_hooks_run")

DECISIONS = ".moshpit/decisions.md"


@pytest.fixture
def conn(tmp_path, repo):
    db.init_db(tmp_path / "po.db")
    c = db.connect(tmp_path / "po.db")
    c.execute("INSERT INTO project (id, uid, name, repo_path, current_phase, created_at) VALUES ('p','u','P',?,'x',?)",
              (str(repo), db.now()))
    yield c
    c.close()


def add(conn, repo, question="Which colour?", **kw):
    return po.add(conn, {"id": "p", "repo_path": str(repo)}, question, "Green.", by="human", **kw)


def status(repo) -> str:
    return run_git(repo, "status", "--porcelain", "--", DECISIONS).strip()


def test_a_failed_commit_removes_a_new_decisions_file(repo, conn):
    (repo / ".moshpit").mkdir(exist_ok=True)
    refuse_commit_of(repo, DECISIONS)
    with pytest.raises(GateError) as e:
        add(conn, repo)
    assert e.value.code == "GIT_FAILED"
    assert not (repo / DECISIONS).exists() and status(repo) == ""


def test_a_failed_commit_puts_back_the_earlier_decisions(repo, conn):
    (repo / ".moshpit").mkdir(exist_ok=True)
    add(conn, repo)
    conn.commit()
    before = (repo / DECISIONS).read_bytes()
    refuse_commit_of(repo, DECISIONS)
    with pytest.raises(GateError):
        add(conn, repo, "Which size?", replaces="D-1")
    assert (repo / DECISIONS).read_bytes() == before and status(repo) == ""


def test_a_failed_override_leaves_the_earlier_answer(env):
    f = env
    before = (f.repo / DECISIONS).read_bytes()
    did = po.list_decisions(f.repo)[-1]["id"]
    refuse_commit_of(f.repo, DECISIONS)
    r = f.post(f"/decisions/{did}/override", {"answer": "Something else"})
    assert r.status_code == 409, r.text
    assert (f.repo / DECISIONS).read_bytes() == before and status(f.repo) == ""


def test_a_failed_answer_to_a_question_leaves_the_file_as_it_was(env):
    f = env
    before = (f.repo / DECISIONS).read_bytes()
    a = open_gate(f.c.app, gate="question", title="Which colour?", payload={"question": "Which colour?"})
    refuse_commit_of(f.repo, DECISIONS)
    r = f.decide(a["id"], "answer", answer="Green")
    assert r.status_code == 409, r.text
    assert (f.repo / DECISIONS).read_bytes() == before and status(f.repo) == ""
