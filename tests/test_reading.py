"""The stored reading of a project: a reader run's report, and what it opened."""


import pytest

from moshpit import db
from moshpit.events import append_run_event
from moshpit.flow import reading
from moshpit.privacy import safe_text
from tests.test_appraisal_writer import build  # noqa: F401
from tests.test_reader_role import add_reader, copy_of, ended

FILES = ["README.md", "src/a.py"]


def _conn(f):
    return f.c.app.state.flow.conn()


def _lines(f):
    with _conn(f) as c:
        return [(r["area"], r["text"], r["author"]) for r in c.execute(
            "SELECT area, text, author FROM built_line WHERE project_id = 'demo' ORDER BY rowid")]


def _area(f, n=0):
    with _conn(f) as c:
        return reading.areas(c, "demo")[n]


def _files_in_repo(f):
    (f.repo / "src").mkdir(exist_ok=True)
    (f.repo / "src" / "a.py").write_text("x = 1\n")
    (f.repo / "README.md").write_text("demo\n")
    f.git("add", "-A")
    f.git("commit", "-qm", "files")


def _reading(f, limit=10.0):
    with _conn(f) as c:
        reading.new_reading(c, "demo", f.git("rev-parse", "HEAD"), limit, [("src", FILES, "waiting")])
        c.commit()


def _run(f, script):
    """Start a reader run that area 0 waits for."""
    _files_in_repo(f)
    add_reader(f)
    _reading(f)
    snap = copy_of(f)
    mgr = f.c.app.state.flow.get_mgr()
    mgr.reader_ended_hook = None  # the store alone: flow/readers, which also moves the area at a run's end, is not here

    def note(run_id):
        with _conn(f) as c:
            reading.assign(c, "demo", 0, run_id)
            c.commit()

    f.script.on["code-reader"] = script
    run_id = f.c.portal.call(lambda: mgr.start_phase_run("demo", "A-18", "Read.", snapshot=str(snap.path),
                                                         on_run_id=note))["id"]
    ended(f, run_id)
    return run_id, snap


def _report(**line):
    return {"summary": "One module.", "lines": [{"text": "x is 1.", "files": ["src/a.py"], **line}]}


def test_a_report_of_the_run_that_reads_an_area_is_stored_once(build):
    f = build
    secret = "pass" + "word=hunter2-FAKE"
    said = []

    async def script(client, text, run_tools):
        said.append(await run_tools.reading_write({"summary": f"Set with {secret}.", "lines": [
            {"text": f"It signs in with {secret}.", "files": ["src/a.py", "README.md"]}]}))
        with pytest.raises(ValueError, match=reading.NO_READING):
            await run_tools.reading_write(_report())
        said.append("refused")

    _run(f, script)
    assert said == ["The report is stored.", "refused"]
    assert _lines(f) == [("src", safe_text(f"It signs in with {secret}.", secrets=True), "reader")]
    assert "hunter2" not in _lines(f)[0][1]
    area = _area(f)
    assert area["state"] == "read" and "hunter2" not in area["summary"] and area["summary"].startswith("Set with")


@pytest.mark.parametrize("name", ["src/gone.py", "src", "src/" + "n" * 260], ids=["missing", "a folder", "too long"])
def test_a_report_that_names_what_is_no_file_of_the_copy_stores_nothing(build, name):
    f = build
    said = []

    async def script(client, text, run_tools):
        with pytest.raises(ValueError) as e:
            await run_tools.reading_write({"summary": "s", "lines": [
                {"text": "fine", "files": ["src/a.py"]}, {"text": "made up", "files": [name]}]})
        said.append(str(e.value))

    _run(f, script)
    assert len(said) == 1 and "not in your copy" in said[0] and name.split("/")[-1] not in said[0]
    assert _lines(f) == [] and _area(f)["state"] == "reading"


def _opened(f, calls):
    """Store the run's tool events and count: `calls` is (tool, path, answered with a success)."""
    run_id, snap = _run(f, _silent)
    with _conn(f) as c:
        for i, (tool, path, ok) in enumerate(calls):
            given = {"file_path": path.replace("COPY", str(snap.path))}
            append_run_event(c, None, "demo", run_id, "tool_call", {"id": f"t{i}", "name": tool, "input": given})
            if ok is not None:
                append_run_event(c, None, "demo", run_id, "tool_result", {"id": f"t{i}", "ok": ok, "summary": ""})
        reading.count_opened(c, "demo", run_id, snap.path)
        c.commit()
    return _area(f)["opened"]


async def _silent(client, text, run_tools):
    pass


@pytest.mark.parametrize("calls, opened", [
    ([("Read", "COPY/src/a.py", True), ("Read", "src/a.py", True)], 1),
    ([("Read", "COPY/src/a.py", True), ("Read", "COPY/README.md", True)], 2),
    ([("Read", "COPY/src/a.py", False), ("Read", "COPY/README.md", None)], 0),
    ([("Grep", "COPY/src/a.py", True), ("Glob", "COPY/README.md", True)], 0),
    ([("Read", "COPY/src/other.py", True), ("Read", "/etc/passwd", True)], 0),
], ids=["twice the same", "two files", "no successful read", "searches", "not of the area"])
def test_opened_counts_the_files_of_the_area_that_a_read_got_back(build, calls, opened):
    assert _opened(build, calls) == opened


def test_a_refused_report_leaves_no_transaction_open(build):
    f = build
    run_id, snap = _run(f, _silent)
    with _conn(f) as c:
        with pytest.raises(ValueError, match="not in your copy"):
            reading.take_report(c, "demo", run_id, _report(files=["gone.py"]), snap.path)
        assert not c.in_transaction


def test_a_read_that_names_no_file_as_text_is_not_counted(build):
    f = build
    run_id, snap = _run(f, _silent)
    with _conn(f) as c:
        for i, given in enumerate([None, {}, {"file_path": 7}]):
            append_run_event(c, None, "demo", run_id, "tool_call", {"id": f"t{i}", "name": "Read", "input": given})
            append_run_event(c, None, "demo", run_id, "tool_result", {"id": f"t{i}", "ok": True, "summary": ""})
        reading.count_opened(c, "demo", run_id, snap.path)
        c.commit()
    assert _area(f)["opened"] == 0


def test_an_area_given_to_another_run_starts_with_nothing_opened(build):
    f = build
    add_reader(f)
    _reading(f)
    with _conn(f) as c:
        reading.assign(c, "demo", 0, "A-18.1")
        c.execute("UPDATE reading_area SET opened = 3")
        reading.assign(c, "demo", 0, "A-18.2")
        c.commit()
    assert _area(f)["opened"] == 0


def test_a_run_that_reads_no_area_has_nothing_counted(build):
    f = build
    run_id, snap = _run(f, _silent)
    with _conn(f) as c:
        reading.count_opened(c, "demo", "A-03.1", snap.path)
        c.commit()
    assert _area(f)["opened"] == 0


def test_the_cost_is_that_of_the_readings_own_runs(build):
    f = build
    add_reader(f)
    _reading(f)
    with _conn(f) as c:
        reading.assign(c, "demo", 0, "A-18.1")
        reading.assign(c, "demo", 0, "A-18.2")  # read again: the first run still cost money
        for run_id, cost in (("A-18.1", 500_000), ("A-18.2", 250_000), ("A-03.1", 9_000_000)):
            c.execute("INSERT INTO usage_record (project_id, uid, run_id, ts, model, cost_estimate_usd_micro,"
                      " created_at) VALUES ('demo', ?, ?, ?, 'sonnet', ?, ?)",
                      (db.new_uid(), run_id, db.now(), cost, db.now()))
        assert reading.spent_usd(c, "demo") == 0.75
