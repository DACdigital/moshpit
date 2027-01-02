"""A person starts and stops the first reading of an attached folder, and follows it: the routes of the page."""

import asyncio
import threading

import pytest

from moshpit import db
from moshpit.flow import readers, reading_page, snapshot
from moshpit.gates.errors import GateError
from moshpit.sync import sync_project
from moshpit.template import template_definition
from tests.conftest import init_repo, run_git
from tests.test_appraisal_writer import build  # noqa: F401
from tests.test_snapshot import _checksum

NAMES = ["a", "b", "c", "d"]
AID = "old-shop"
URL = f"/v1/attach/{AID}/reading"


class Readers:
    """The fake readers. Each reports its one file, after `release` when `held`."""

    def __init__(self, f, held=False, cost=0.0):
        self.f, self.held, self.cost, self.names, self.gate = f, held, cost, [], asyncio.Event()
        f.script.on["code-reader"] = self.run

    async def run(self, client, text, run_tools):
        name = text.split('named "')[1].split('"')[0]
        self.names.append(name)
        if self.cost:
            with self.f.c.app.state.flow.conn() as c:
                c.execute("INSERT INTO usage_record (project_id, uid, run_id, ts, model, cost_estimate_usd_micro,"
                          " created_at) VALUES (?, ?, ?, ?, 'sonnet', ?, ?)",
                          (AID, db.new_uid(), run_tools.lv.run_id, db.now(), round(self.cost * 1e6), db.now()))
                c.commit()
        if self.held:
            await self.gate.wait()
        folder = "a" if name == reading_page.WHOLE else name
        await run_tools.reading_write({"summary": f"Area {name}.", "lines": [
            {"text": f"{name} is there.", "files": [f"{folder}/{folder}.py"]}]})

    def release(self):
        self.f.c.portal.call(self.gate.set)


@pytest.fixture
def old(build, tmp_path, monkeypatch):  # noqa: F811
    """A running app with the reading switched on and one attached folder of four areas."""
    f = build
    f.c.app.state.reading_on = True
    folder = init_repo(tmp_path.parent / f"{tmp_path.name}-old")
    for name in NAMES:
        (folder / name).mkdir()
        (folder / name / f"{name}.py").write_text(f"{name} = 1\n")
    run_git(folder, "add", "-A")
    run_git(folder, "commit", "-qm", "files")

    def cut(files):
        return {"areas": [{"name": n, "files": [f"{n}/{n}.py"], "source": 1, "tests": 0} for n in NAMES]}

    monkeypatch.setattr(readers, "cut", cut)
    monkeypatch.setattr(reading_page, "cut", cut)
    f.ok(f.c.post("/v1/attach", json={"name": "Old shop", "repo_path": str(folder)}), 201)
    f.folder = folder
    return f


def _view(f):
    return f.ok(f.c.get(URL), 200)


def _over(f, state="done"):
    f.until(lambda: _view(f)["state"] == state, f"the reading is {state}")
    return _view(f)


def _rows(f, sql, *args):
    with f.c.app.state.flow.conn() as c:
        return [tuple(r) for r in c.execute(sql, args)]


def _refused(response, status, code):
    assert (response.status_code, response.json()["error"]["code"]) == (status, code), response.text


def test_switched_off_nothing_starts(old):
    f = old
    f.c.app.state.reading_on = False
    assert _view(f) == {"on": False}
    _refused(f.c.post(URL, json={}), 409, "READING_OFF")
    assert not _rows(f, "SELECT id FROM project WHERE id = ?", AID)


def test_a_new_app_has_the_reading_switched_on(build):  # noqa: F811
    assert build.c.app.state.reading_on is True


def test_before_the_start_the_page_gets_the_areas_and_the_prices(old):
    view = _view(old)
    assert (view["state"], view["cost_usd"], view["limit_usd"]) == (None, 0, readers.LIMIT_USD)
    assert [(a["name"], a["files"], a["state"]) for a in view["areas"]] == [(n, 1, None) for n in NAMES]
    assert view["price_usd"] == {"reader": [0.52, 0.71], "check": [0.67, 0.89], "join": 0.3}


def test_a_whole_reading_leaves_the_folder_as_it_was(old):
    f = old
    Readers(f, cost=0.25)
    before = _checksum(f.folder)
    f.ok(f.c.post(URL, json={}), 201)
    view = _over(f)
    assert [(a["name"], a["state"]) for a in view["areas"]] == [(n, "read") for n in NAMES]
    [(spent,)] = _rows(f, "SELECT SUM(cost_estimate_usd_micro) FROM usage_record WHERE project_id = ?", AID)
    assert view["cost_usd"] == pytest.approx(spent / 1e6) and view["cost_usd"] >= 1.0
    assert _checksum(f.folder) == before
    assert _rows(f, "SELECT current_phase FROM project WHERE id = ?", AID) == [("build",)]
    assert _rows(f, "SELECT id FROM phase WHERE project_id = ? AND status = 'done' ORDER BY id", AID) == [
        ("design",), ("discovery",)]
    assert _rows(f, "SELECT state FROM attach WHERE id = ?", AID) == [("reading",)]


def test_only_the_ticked_areas_are_read(old):
    f = old
    fake = Readers(f)
    f.ok(f.c.post(URL, json={"areas": ["b", "d"], "limit_usd": 3}), 201)
    view = _over(f)
    assert sorted(fake.names) == ["b", "d"] and view["limit_usd"] == 3
    assert [a["state"] for a in view["areas"]] == ["not_read", "read", "not_read", "read"]


def test_a_quick_look_is_one_reader_for_everything(old):
    f = old
    fake = Readers(f)
    f.ok(f.c.post(URL, json={"quick": True}), 201)
    view = _over(f)
    assert fake.names == [reading_page.WHOLE]
    assert [(a["name"], a["files"], a["state"]) for a in view["areas"]] == [(reading_page.WHOLE, 4, "read")]


@pytest.mark.parametrize("body, code", [({"areas": ["a", "zz"]}, "UNKNOWN_AREA"), ({"areas": []}, "NO_AREA")])
def test_a_wrong_choice_makes_nothing(old, body, code):
    f = old
    _refused(f.c.post(URL, json=body), 422, code)
    assert not _rows(f, "SELECT id FROM project WHERE id = ?", AID)
    assert _rows(f, "SELECT state FROM attach WHERE id = ?", AID) == [("looking",)]


def test_a_folder_that_started_is_not_read(old):
    f = old
    f.ok(f.c.post(f"/v1/attach/{AID}/skip"), 201)
    _refused(f.c.post(URL, json={}), 409, "ATTACH_STATE")


def test_a_folder_that_got_moshpit_files_is_not_read(old):
    f = old
    (f.folder / ".moshpit").mkdir()
    _refused(f.c.post(URL, json={}), 409, "ALREADY_HAS_MOSHPIT")
    assert not _rows(f, "SELECT id FROM project WHERE id = ?", AID)


def test_another_project_with_the_same_name_is_not_taken_over(old, tmp_path):
    f = old
    other = init_repo(tmp_path.parent / f"{tmp_path.name}-other")
    with f.c.app.state.flow.conn() as c:
        sync_project(c, other, definition=template_definition("Other", AID, "main"))
    _refused(f.c.post(URL, json={}), 409, "PROJECT_EXISTS")
    assert not _rows(f, "SELECT state FROM reading WHERE project_id = ?", AID)


def _project(f, folder, pid):
    with f.c.app.state.flow.conn() as c:
        sync_project(c, folder, definition=template_definition("Other", pid, "main"))


def test_a_project_added_for_the_folder_while_it_waits_is_not_taken_over(old):
    f = old
    _project(f, f.folder, AID)  # the same name and folder, and not made by a start of this page
    _refused(f.c.post(URL, json={}), 409, "PROJECT_EXISTS")
    _refused(f.c.post(f"/v1/attach/{AID}/skip"), 409, "PROJECT_EXISTS")
    assert not _rows(f, "SELECT state FROM reading") and not (f.folder / ".moshpit").exists()


def test_a_folder_of_another_project_is_not_read(old):
    f = old
    _project(f, f.folder, "other")
    _refused(f.c.post(URL, json={}), 409, "PROJECT_EXISTS")
    assert not _rows(f, "SELECT state FROM reading")


def test_a_half_started_folder_does_not_take_a_project_of_another_folder(old, tmp_path):
    f = old
    _project(f, init_repo(tmp_path.parent / f"{tmp_path.name}-other"), AID)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE attach SET state = 'reading' WHERE id = ?", (AID,))
        c.commit()
    _refused(f.c.post(URL, json={}), 409, "PROJECT_EXISTS")
    _refused(f.c.post(f"/v1/attach/{AID}/skip"), 409, "PROJECT_EXISTS")
    assert not _rows(f, "SELECT state FROM reading") and not (f.folder / ".moshpit").exists()


def test_skip_stays_possible_when_the_first_start_failed(old, monkeypatch):
    f = old

    def no_copy(*args):
        raise GateError(409, "SNAPSHOT_FAILED", "the copy was refused")

    monkeypatch.setattr(snapshot, "make", no_copy)
    _refused(f.c.post(URL, json={}), 409, "SNAPSHOT_FAILED")
    assert _view(f)["state"] is None
    f.ok(f.c.post(f"/v1/attach/{AID}/skip"), 201)
    assert (f.folder / ".moshpit").is_dir()
    assert _rows(f, "SELECT state FROM attach WHERE id = ?", AID) == [("skipped",)]
    assert _rows(f, "SELECT current_phase FROM project WHERE id = ?", AID) == [("build",)]


def test_skip_is_refused_while_a_start_is_under_way(old, monkeypatch):
    f = old
    Readers(f)
    copying, go = threading.Event(), threading.Event()
    make = snapshot.make

    def slow_copy(*args):
        copying.set()
        assert go.wait(60)  # a safety net only: the test sets it
        return make(*args)

    monkeypatch.setattr(snapshot, "make", slow_copy)
    started = []
    starter = threading.Thread(target=lambda: started.append(f.c.post(URL, json={})))
    starter.start()
    try:
        assert copying.wait(60)
        _refused(f.c.post(f"/v1/attach/{AID}/skip"), 409, "ATTACH_STATE")
        assert not (f.folder / ".moshpit").exists()
    finally:
        go.set()
        starter.join(60)
    assert started[0].status_code == 201, started[0].text
    _over(f)


def test_skip_is_refused_once_the_project_is_read(old):
    f = old
    Readers(f)
    f.ok(f.c.post(URL, json={"areas": ["a"]}), 201)
    _over(f)
    _refused(f.c.post(f"/v1/attach/{AID}/skip"), 409, "ATTACH_STATE")


def test_stop_keeps_what_was_read_and_the_rest_can_be_read_later(old):
    f = old
    fake = Readers(f, held=True, cost=0.25)
    f.ok(f.c.post(URL, json={}), 201)
    f.until(lambda: len(fake.names) == 3, "three readers work")
    assert [a["state"] for a in _view(f)["areas"]] == ["reading", "reading", "reading", "waiting"]
    _refused(f.c.post(URL, json={}), 409, "READING_RUNNING")
    f.ok(f.c.post(f"{URL}/stop"), 200)
    view = _over(f, "stopped")
    assert {a["state"] for a in view["areas"]} == {"not_read"} and view["cost_usd"] == pytest.approx(0.75)
    _refused(f.c.post(f"{URL}/stop"), 409, "READING_NOT_RUNNING")

    fake.held = False
    f.ok(f.c.post(URL, json={}), 201)
    view = _over(f)
    assert {a["state"] for a in view["areas"]} == {"read"}
    # the limit of "Read the rest" is on top of what was already spent
    assert view["limit_usd"] == pytest.approx(0.75 + readers.LIMIT_USD)


def test_the_note_can_be_written_while_the_project_is_read(old):
    f = old
    fake = Readers(f, held=True)
    f.ok(f.c.post(URL, json={"areas": ["a"]}), 201)
    f.ok(f.c.post(f"/v1/attach/{AID}/note", json={"note": "cards"}), 200)
    folder = f.ok(f.c.get(f"/v1/check-folder?path={f.folder}"), 200)
    assert folder == {"holds_code": True, "attach_id": AID}
    fake.release()
    _over(f)


def test_a_reading_of_an_unknown_folder_is_not_found(old):
    _refused(old.c.get("/v1/attach/nothing/reading"), 404, "ATTACH_NOT_FOUND")
    _refused(old.c.post("/v1/attach/nothing/reading/stop"), 404, "ATTACH_NOT_FOUND")


@pytest.mark.parametrize("how", ["stop", "stop-all", "no report"])
def test_a_reading_that_stored_no_line_can_be_skipped(old, how):
    f = old
    agents = Readers(f, held=how != "no report")
    if how == "no report":  # every reader ends without a report
        async def silent(client, text, run_tools):
            pass

        f.script.on["code-reader"] = silent
    f.ok(f.c.post(URL, json={}), 201)
    if how == "stop":
        f.until(lambda: agents.names, "a reader works")
        f.ok(f.c.post(f"{URL}/stop"), 200)
    elif how == "stop-all":
        f.until(lambda: agents.names, "a reader works")
        f.ok(f.c.post("/v1/stop-all"), 200)
    f.until(lambda: _view(f)["state"] != "running", "the reading is over")
    assert _view(f)["stored"] is False
    assert _view(f)["stopped"] is (how != "no report")  # the only reason for the end that the page names
    f.ok(f.c.post(f"/v1/attach/{AID}/skip"), 201)
    assert _rows(f, "SELECT state FROM attach WHERE id = ?", AID) == [("skipped",)]
    assert _rows(f, "SELECT current_phase FROM project WHERE id = ?", AID) == [("build",)]
    assert (f.folder / ".moshpit").is_dir()


def test_a_reading_that_runs_or_stored_a_line_is_not_skipped(old):
    f = old
    agents = Readers(f, held=True)
    f.ok(f.c.post(URL, json={}), 201)
    _refused(f.c.post(f"/v1/attach/{AID}/skip"), 409, "ATTACH_STATE")
    agents.release()
    assert _over(f)["stored"] is True
    _refused(f.c.post(f"/v1/attach/{AID}/skip"), 409, "ATTACH_STATE")
    assert not (f.folder / ".moshpit").exists()


def _starts_fail_from(f, monkeypatch, nth):
    """The `nth` start of a reader and every later one fails, as with no seat free to it."""
    mgr, calls = f.c.app.state.runs, []
    real = mgr.start_phase_run

    async def start(*args, **kwargs):
        calls.append(args)
        return {"status": "failed"} if len(calls) >= nth else await real(*args, **kwargs)

    monkeypatch.setattr(mgr, "start_phase_run", start)


def test_a_failed_start_is_not_told_as_a_stop(old, monkeypatch):
    f = old
    Readers(f, held=True)
    _starts_fail_from(f, monkeypatch, 2)  # while the first reader works: moshpit ends it itself
    f.ok(f.c.post(URL, json={}), 201)
    f.until(lambda: _view(f)["state"] != "running", "the reading is over")
    assert _rows(f, "SELECT exit_reason FROM run WHERE project_id = ?", AID) == [("stopped",)]
    assert _view(f)["stopped"] is False


def test_a_stop_before_a_retry_that_failed_is_not_told(old, monkeypatch):
    f = old
    agents = Readers(f, held=True)
    f.ok(f.c.post(URL, json={}), 201)
    f.until(lambda: agents.names, "a reader works")
    f.ok(f.c.post(f"{URL}/stop"), 200)
    _over(f, "stopped")
    _starts_fail_from(f, monkeypatch, 1)
    f.ok(f.c.post(URL, json={}), 201)
    f.until(lambda: _view(f)["state"] != "running", "the retry is over")
    assert _view(f)["stopped"] is False


def test_a_stop_of_everything_after_the_reading_is_not_told(old):
    f = old

    async def silent(client, text, run_tools):
        pass

    f.script.on["code-reader"] = silent
    f.ok(f.c.post(URL, json={}), 201)
    _over(f)
    f.ok(f.c.post("/v1/stop-all"), 200)
    assert _view(f)["stopped"] is False


def test_a_person_who_stops_the_reader_runs_is_told_the_reading_was_stopped(old):
    f = old
    agents = Readers(f, held=True)
    f.ok(f.c.post(URL, json={}), 201)
    f.until(lambda: len(agents.names) == readers.AT_ONCE, "the readers work")
    stopped = set()

    def all_over():
        for (run,) in _rows(f, "SELECT id FROM run WHERE project_id = ? AND status = 'running'", AID):
            if run not in stopped:
                f.ok(f.c.post(f"/v1/projects/{AID}/runs/{run}/stop", json={}), 202)
                stopped.add(run)
        return _view(f)["state"] != "running"

    f.until(all_over, "every reader was stopped")
    assert _view(f)["stopped"] is True


def test_a_kill_while_every_reader_waits_is_told(old, monkeypatch):
    f = old
    Readers(f)
    mgr = f.c.app.state.runs
    monkeypatch.setattr(mgr, "_can_start", lambda entry: False)  # every run waits in the queue
    f.ok(f.c.post(URL, json={}), 201)
    f.until(lambda: mgr.queue, "a reader waits")
    f.ok(f.c.post("/v1/stop-all"), 200)
    f.until(lambda: _view(f)["state"] != "running", "the reading is over")
    assert not _rows(f, "SELECT id FROM run WHERE project_id = ?", AID)
    assert _view(f)["stopped"] is True


def test_all_projects_and_the_project_name_the_unsigned_folder(old):
    f = old
    agents = Readers(f, held=True)

    def named():
        card = next(p for p in f.ok(f.c.get("/v1/overview"), 200)["projects"] if p["id"] == AID)
        return card["unsigned"], f.ok(f.c.get(f"/v1/projects/{AID}"), 200)["unsigned"]

    f.ok(f.c.post(URL, json={}), 201)
    assert named() == (AID, AID)
    f.until(lambda: agents.names, "a reader works")
    f.ok(f.c.post(f"{URL}/stop"), 200)
    _over(f, "stopped")
    assert named() == (AID, AID)  # the reading is over, and still not signed
    f.ok(f.c.post(f"/v1/attach/{AID}/skip"), 201)
    assert named() == (None, None)
