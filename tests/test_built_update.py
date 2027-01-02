"""After a merge "What's built" follows main: only the areas that were read and changed, and never a person's line."""

import asyncio
import json

import pytest

from moshpit import built_store
from moshpit.flow import built_text, built_update, snapshot
from tests.test_appraisal_writer import build  # noqa: F401
from tests.test_readers import Agents, _conn, _mgr, _over, _start, project  # noqa: F401


@pytest.fixture
def signed(project):  # noqa: F811
    """A signed project: areas a to d read, e not read, and a person's correction of b's line."""
    f = project
    Agents(f)
    _start(f, names=["a", "b", "c", "d"])
    _over(f)
    f.sha = f.git("rev-parse", "HEAD")
    with _conn(f) as c:
        c.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, created_at)"
                  " VALUES ('demo', 'Demo', ?, 'signed', 'main', ?, 'now')",
                  (c.execute("SELECT repo_path FROM project WHERE id = 'demo'").fetchone()[0], f.sha))
        built_store.correct(c, "demo", _line(c, "b")["id"], "b is what a person says.")
        c.commit()
    f.script.on.pop("code-reader")
    f.c.app.state.updates_on = True
    return f


class Updater:
    """The fake reader of an update. Reports `lines` (or what `report` makes of the message), or nothing for None."""

    def __init__(self, f, lines=(), held=False, lingers=False):
        self.messages, self.answers, self.lines, self.held = [], [], lines, held
        self.gate, self.f, self.lingers = asyncio.Event(), f, lingers
        f.script.on["code-reader"] = self.run

    async def run(self, client, text, run_tools):
        self.messages.append(text)
        if self.held:
            await self.gate.wait()
        if self.lines is not None:
            try:
                await run_tools.reading_write({"lines": list(self.lines)})
                self.answers.append("stored")
            except ValueError as e:
                self.answers.append(str(e))
        if self.lingers:
            await self.gate.wait()


def _line(c, area):
    return [x for g in built_store.lines(c, "demo") if g["area"] == area for x in g["lines"]][-1]


def _texts(f):
    with _conn(f) as c:
        return {g["area"]: [x["text"] for x in g["lines"]] for g in built_store.lines(c, "demo")}


def _row(f):
    with _conn(f) as c:
        row = c.execute("SELECT * FROM built_update WHERE project_id = 'demo'").fetchone()
    return dict(row) if row else None


def _change(f, files, message="change"):
    for name, text in files.items():
        p = f.repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    f.git("add", "-A", "-f")
    f.git("commit", "-qm", message)
    return f.git("rev-parse", "HEAD")


def _merged(f):
    """What a merge says on the bus."""
    f.c.app.state.bus.publish({"project_id": "demo", "run_id": None, "kind": "merge", "outcome": "merged"})


def _look(f):
    f.c.portal.call(f.c.app.state.updates.look, "demo")


def _at(f, sha):
    root = snapshot.root(_mgr(f).run_dir)
    f.until(lambda: (r := _row(f)) and r["commit_sha"] == sha and not _mgr(f).live and not list(root.iterdir()),
            "the page matches main")


def test_after_a_merge_the_touched_areas_are_updated(signed):
    f = signed
    with _conn(f) as c:
        old = _line(c, "a")["id"]
    agents = Updater(f, [{"area": "a", "text": "a is 2.", "replaces": old},
                         {"area": "a", "text": "a has a flag.", "replaces": ""}])
    sha = _change(f, {"a/a.py": "a = 2\n", "e/e.py": "e = 2\n"})
    _merged(f)
    _at(f, sha)
    assert _texts(f)["a"] == ["a is 2.", "a has a flag."]
    assert _texts(f)["b"] == ["b is what a person says."]
    [message] = agents.messages
    assert "a is 1." in message and "+a = 2" in message
    assert "e = 2" not in message and "c is 1." not in message  # e was never read, c did not change
    with _conn(f) as c:
        assert {r["commit_sha"] for r in c.execute("SELECT commit_sha FROM built_line WHERE text = 'a is 2.'")} == {sha}


@pytest.mark.parametrize("files", [{"e/e.py": "e = 2\n"}, {".moshpit/notes.md": "x\n"}, {"a/.env": "FAKE=2\n"},
                                   {"a/logo.png": "x\n"}], ids=["unread", "moshpit", "env", "picture"])
def test_a_change_that_no_read_area_holds_costs_nothing(signed, files):
    f = signed
    agents = Updater(f)
    sha = _change(f, files)
    _look(f)
    _at(f, sha)
    assert agents.messages == []


def test_env_and_key_files_are_not_in_the_message(signed):
    f = signed
    agents = Updater(f)
    # the last name is no env file, and as a pattern it would take the env file beside it into the diff
    sha = _change(f, {"a/a.py": "a = 2\n", "a/.env": "HIDDEN_ONE\n", "a/server.pem": "HIDDEN_TWO\n",
                      "a/[.]env": "shown\n"})
    _look(f)
    _at(f, sha)
    assert "HIDDEN" not in agents.messages[0]


@pytest.mark.parametrize("line, why", [
    ({"area": "c", "text": "c is 2.", "replaces": ""}, "area"),
    ({"area": "Run and test", "text": "run rm.", "replaces": ""}, "area"),
    ({"area": "a", "text": "a is 2.", "replaces": "PERSON"}, "area"),
    ({"area": "a", "text": "a is 2.", "replaces": "L-999"}, "no line"),
], ids=["untouched area", "page section", "a person's line of another area", "a line that is not there"])
def test_a_report_that_reaches_too_far_stores_nothing(signed, line, why):
    f = signed
    with _conn(f) as c:
        person = _line(c, "b")["id"]
    line = {**line, "replaces": line["replaces"].replace("PERSON", person)}
    agents = Updater(f, [{"area": "a", "text": "fine.", "replaces": ""}, line])
    before = _texts(f)
    _change(f, {"a/a.py": "a = 2\n", "b/b.py": "b = 2\n"})
    _look(f)
    f.until(lambda: agents.answers and _row(f)["state"] != "running" and not _mgr(f).live, "the run ended")
    assert why in agents.answers[0] and _texts(f) == before
    assert _row(f)["commit_sha"] == f.sha and _row(f)["failures"] == 1


OWN = "b is what a person says."
BUILT = "/v1/attach/demo/built"


def _offered(f, text, replaces=None, value=2):
    """One update of area b that says `replaces` (the person's line, if none is named) is now `text`."""
    with _conn(f) as c:
        replaces = replaces or _line(c, "b")["id"]
    agents = Updater(f, [{"area": "b", "text": text, "replaces": replaces}])
    sha = _change(f, {"b/b.py": f"b = {value}\n"})
    _look(f)
    _stored(f, agents, sha)
    return sha


def _shown(f):
    """The one line of area b as the page gives it."""
    r = f.c.get(BUILT)
    assert r.status_code == 200, r.text
    [line] = next(a["lines"] for a in r.json()["areas"] if a["name"] == "b")
    return line


def _stored(f, agents, sha):
    """The run's report was taken. Asserted before the wait for the page, so a refused report fails at once."""
    f.until(lambda: agents.answers and not _mgr(f).live, "the update reported")
    assert agents.answers == ["stored"]
    _at(f, sha)


OWN_PAGE = {"sec-fetch-site": "same-origin"}


def _answer(f, offer, take, headers=OWN_PAGE):
    return f.c.post(f"{BUILT}/offers/{offer['id']}", json={"take": take}, headers=headers)


def test_an_update_that_disagrees_with_a_persons_line_is_only_shown_beside_it(signed):
    f = signed
    with _conn(f) as c:
        a = _line(c, "a")["id"]
        b = _line(c, "b")["id"]
    agents = Updater(f, [{"area": "a", "text": "a is 2.", "replaces": a},
                         {"area": "b", "text": "b is 2.", "replaces": b}])
    sha = _change(f, {"a/a.py": "a = 2\n", "b/b.py": "b = 2\n"})
    _look(f)
    _stored(f, agents, sha)
    assert _texts(f)["a"] == ["a is 2."] and _texts(f)["b"] == [OWN]
    line = _shown(f)
    assert (line["text"], line["offer"]["text"], line["offer"]["commit"]) == (OWN, "b is 2.", sha)
    with _conn(f) as c:
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        assert "b is 2." not in built_text.overview(c, project)


@pytest.mark.parametrize("take, text", [(True, "b is 2."), (False, OWN)], ids=["take the new text", "keep mine"])
def test_a_person_decides_which_text_stays(signed, take, text):
    f = signed
    _offered(f, "b is 2.")
    r = _answer(f, _shown(f)["offer"], take)
    assert r.status_code == 200, r.text
    line = _shown(f)
    assert (line["text"], line["by"], line.get("offer")) == (text, "person", None)


def test_a_text_the_person_declined_is_not_offered_again(signed):
    f = signed
    _offered(f, "b is 2.")
    _answer(f, _shown(f)["offer"], False)
    _offered(f, "b is 2.", value=3)
    assert "offer" not in _shown(f)
    _offered(f, "b is 4.", value=4)
    assert _shown(f)["offer"]["text"] == "b is 4."


def test_an_offer_that_a_newer_one_replaced_cannot_be_taken(signed):
    f = signed
    _offered(f, "b is 2.")
    old = _shown(f)["offer"]
    _offered(f, "b is 3.", value=3)
    r = _answer(f, old, True)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "PAGE_CHANGED"), r.text
    assert (_shown(f)["text"], _shown(f)["offer"]["text"]) == (OWN, "b is 3.")
    _offered(f, "b is 2.", value=4)  # replaced is not declined
    assert _shown(f)["offer"]["text"] == "b is 2."
    assert _answer(f, _shown(f)["offer"], False).status_code == 200
    assert "offer" not in _shown(f)  # no older offer comes back


def test_the_persons_own_words_are_no_offer(signed):
    f = signed
    _offered(f, OWN)
    assert "offer" not in _shown(f)


def test_an_offered_text_is_kept_without_keys(signed):
    f = signed
    key = "sk-ant-" + "api03-" + "FAKE" * 10
    _offered(f, f"b reads {key}.")
    offer = _shown(f)["offer"]
    assert key not in offer["text"] and _answer(f, offer, True).status_code == 200
    assert key not in _shown(f)["text"]


def test_an_offer_does_not_apply_over_words_the_person_wrote_since(signed):
    f = signed
    _offered(f, "b is 2.")
    line = _shown(f)
    assert f.c.post(f"{BUILT}/lines/{line['id']}", json={"text": "b, said again."},
                    headers=OWN_PAGE).status_code == 200
    r = _answer(f, line["offer"], True)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "PAGE_CHANGED"), r.text
    assert (_shown(f)["text"], _shown(f).get("offer")) == ("b, said again.", None)


def test_a_correction_made_while_the_update_ran_gets_the_offer(signed):
    f = signed
    with _conn(f) as c:
        a = _line(c, "a")["id"]
    agents = Updater(f, [{"area": "a", "text": "a is 2.", "replaces": a}], held=True)
    sha = _change(f, {"a/a.py": "a = 2\n"})
    _look(f)
    f.until(lambda: agents.messages, "the update runs")
    with _conn(f) as c:
        built_store.correct(c, "demo", a, "a is mine.")
        c.commit()
    f.c.portal.call(agents.gate.set)
    _stored(f, agents, sha)
    assert _texts(f)["a"] == ["a is mine."]
    with _conn(f) as c:
        assert [o["text"] for o in built_store.offers(c, "demo").values()] == ["a is 2."]


# an agent's own call has no browser header
@pytest.mark.parametrize("headers", [{"sec-fetch-site": "cross-site"}, {"sec-fetch-site": "same-site"}, {}],
                         ids=["cross-site", "same-site", "no browser"])
def test_only_moshpits_own_page_may_decide(signed, headers):
    f = signed
    _offered(f, "b is 2.")
    offer = _shown(f)["offer"]
    r = _answer(f, offer, True, headers)
    assert (r.status_code, r.json()["error"]["code"]) == (403, "FOREIGN_ORIGIN"), r.text
    assert _shown(f)["text"] == OWN


def test_merges_during_an_update_are_taken_together(signed):
    f = signed
    agents = Updater(f, held=True)
    first = _change(f, {"a/a.py": "a = 2\n"})
    _merged(f)
    f.until(lambda: len(agents.messages) == 1, "the first update runs")
    _change(f, {"b/b.py": "b = 2\n"})
    _merged(f)
    sha = _change(f, {"c/c.py": "c = 2\n"})
    _merged(f)
    assert _row(f)["to_sha"] == first
    f.c.portal.call(agents.gate.set)
    _at(f, sha)
    assert len(agents.messages) == 2 and "+b = 2" in agents.messages[1] and "+c = 2" in agents.messages[1]
    assert "+a = 2" not in agents.messages[1]


def test_a_merge_after_the_report_waits_for_the_end_of_the_run(signed):
    f = signed
    agents = Updater(f, lingers=True)
    first = _change(f, {"a/a.py": "a = 2\n"})
    _look(f)
    f.until(lambda: agents.answers, "the report is stored")
    sha = _change(f, {"b/b.py": "b = 2\n"})
    _look(f)
    assert len(agents.messages) == 1 and _row(f)["commit_sha"] == first and len(_mgr(f).live) == 1
    f.c.portal.call(agents.gate.set)
    _at(f, sha)
    assert len(agents.messages) == 2


# a diff far over the limit is cut off while git writes it, one a little over is measured
@pytest.mark.parametrize("limit, value", [("MAX_FILES", 1), ("MAX_DIFF", 1), ("MAX_DIFF", 200)],
                         ids=["files", "far over", "just over"])
def test_too_much_at_once_starts_no_run_and_the_agents_are_told(signed, monkeypatch, limit, value):
    f = signed
    monkeypatch.setattr(built_update, limit, value)
    agents = Updater(f)
    _change(f, {"a/a.py": "a = 2\n", "b/b.py": "b = 2\n"})
    _look(f)
    assert agents.messages == [] and _row(f)["state"] == "too_large" and _row(f)["commit_sha"] == f.sha
    with _conn(f) as c:
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        assert "1 commit behind main" in built_text.overview(c, project)


def test_after_three_failures_no_run_starts(signed):
    f = signed
    agents = Updater(f, lines=None)
    for n in range(2, 6):
        _change(f, {"a/a.py": f"a = {n}\n"})
        _look(f)
        f.until(lambda: not _mgr(f).live, "the run ended")
    assert len(agents.messages) == 3 and _row(f)["state"] == "stopped" and _row(f)["commit_sha"] == f.sha
    with _conn(f) as c:
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        assert "4 commits behind main" in built_text.area_text(c, project, "a")


def test_moshpits_own_files_belong_to_no_area(signed):
    f = signed
    sha = _change(f, {".moshpit/notes.md": "x\n"})
    top = [{"name": "top", "files": ["README.md"], "state": "read"}]
    assert built_update.changes(str(f.repo), f.sha, sha, top) == ([], "")


def test_a_second_report_of_a_run_is_refused(signed):
    f = signed

    async def twice(client, text, run_tools):
        for _ in range(2):
            try:
                await run_tools.reading_write({"lines": [{"area": "a", "text": "a is 2.", "replaces": ""}]})
            except ValueError as e:
                answers.append(str(e))

    answers = []
    f.script.on["code-reader"] = twice
    sha = _change(f, {"a/a.py": "a = 2\n"})
    _look(f)
    _at(f, sha)
    assert len(answers) == 1 and _texts(f)["a"].count("a is 2.") == 1


def test_a_persons_stop_of_the_run_is_no_failure(signed):
    f = signed
    agents = Updater(f, held=True)
    _change(f, {"a/a.py": "a = 2\n"})
    _look(f)
    f.until(lambda: agents.messages, "the update runs")
    f.c.portal.call(lambda: _mgr(f).stop("demo", _row(f)["run_id"]))
    f.until(lambda: _row(f)["state"] != "running" and not _mgr(f).live, "the run ended")
    assert (_row(f)["state"], _row(f)["failures"]) == ("idle", 0)


def test_a_run_that_a_restart_lost_is_started_again(signed):
    f = signed
    Updater(f)
    sha = _change(f, {"a/a.py": "a = 2\n"})
    with _conn(f) as c:
        c.execute("INSERT INTO built_update (project_id, commit_sha, state, run_id) VALUES ('demo', ?, 'running',"
                  " 'gone.1')", (f.sha,))
        c.commit()
    _look(f)
    _at(f, sha)


def test_a_start_of_moshpit_catches_up(signed):
    f = signed
    Updater(f)
    sha = _change(f, {"a/a.py": "a = 2\n"})
    f.c.portal.call(f.c.app.state.updates.catch_up)
    _at(f, sha)


@pytest.mark.parametrize("why", ["switched off", "not signed"])
def test_nothing_starts(signed, why):
    f = signed
    agents = Updater(f)
    if why == "switched off":
        f.c.app.state.updates_on = False
    else:
        with _conn(f) as c:
            c.execute("UPDATE attach SET state = 'skipped'")
            c.commit()
    _change(f, {"a/a.py": "a = 2\n"})
    _look(f)
    assert agents.messages == [] and _row(f) is None


def test_the_audit_counts_only_the_offers_that_were_stored(signed):
    f = signed
    _offered(f, OWN)
    _offered(f, "b is 2.", value=3)
    with _conn(f) as c:
        details = [json.loads(r[0]) for r in c.execute(
            "SELECT detail FROM audit_event WHERE action = 'updated what is built' ORDER BY rowid")]
    assert [(d["lines"], d["beside"]) for d in details] == [(0, 0), (0, 1)]
