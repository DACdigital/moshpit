"""Pytest plugin: write every skipped test, by pytest's own node id and reason, to a file for the skip gate.

Load it with `-p tests.skip_report --skip-report=PATH`. At the end of the run it writes PATH once, as
{"ran": <reports seen>, "skips": [{"nodeid": ..., "reason": ...}]}: a temp file in the same directory,
then os.replace, so a run that dies before the end leaves no file and the gate fails closed.

A skip is a skipped report (setup, call, teardown or collection, so a module-level skip too) that is not
an expected failure: a report with wasxfail (xfail marker or pytest.xfail()) is ignored. Under xdist only
the controller records: the reports of the workers reach it through the same two hooks.
tools/check_skips.py reads the file.
"""

import json
import os
import tempfile
from pathlib import Path

SKIPPED_PREFIX = "Skipped: "


def pytest_addoption(parser):
    parser.addoption("--skip-report", default=None, metavar="PATH", help="write the skipped tests to this JSON file")


def pytest_configure(config):
    path = config.getoption("--skip-report")
    if path and not hasattr(config, "workerinput"):  # workers have workerinput; only the controller writes
        config.pluginmanager.register(SkipRecorder(Path(path)), "skip-recorder")


def reason_of(report):
    """The skip reason of a skipped report: pytest keeps it as the third item of the longrepr tuple."""
    longrepr = report.longrepr
    text = str(longrepr[2] if isinstance(longrepr, (tuple, list)) and len(longrepr) == 3 else longrepr)
    return text.removeprefix(SKIPPED_PREFIX)


class SkipRecorder:
    def __init__(self, path: Path):
        self.path = path
        self.ran = 0
        self.skips: list[dict[str, str]] = []

    def record(self, report):
        self.ran += 1
        if not report.skipped or hasattr(report, "wasxfail"):
            return
        entry = {"nodeid": report.nodeid, "reason": reason_of(report)}
        if entry not in self.skips:  # xdist reports a module skip once per worker
            self.skips.append(entry)

    def pytest_runtest_logreport(self, report):
        self.record(report)

    def pytest_collectreport(self, report):
        self.record(report)

    def pytest_sessionfinish(self, session):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"ran": self.ran, "skips": self.skips}, f)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
