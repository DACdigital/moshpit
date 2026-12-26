"""Pytest plugin: on GitHub Actions, write one error annotation for each failed test, so that `gh run view` names it.

Load it with `-p tests.failure_annotations`. A failed setup, call, teardown or collection counts; a test is named
once, and one run (one CI job) names LIMIT tests at most. The test id is the title and also starts the message,
because `gh run view` prints no titles. The lines are written at the end of the run, each at the
start of a line; under xdist the controller's lines are the ones in the log. A run that is killed writes none."""

import os

LIMIT = 10


def pytest_configure(config):
    if os.environ.get("GITHUB_ACTIONS") == "true":
        config.pluginmanager.register(Annotations(), "failure-annotation-writer")


def escape(text):
    """Text for the message of a workflow command: GitHub reads these three back."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text):
    """Text for a property of a workflow command, where `:` and `,` also separate."""
    return escape(text).replace(":", "%3A").replace(",", "%2C")


def first_line(report):
    crash = getattr(report.longrepr, "reprcrash", None)
    text = crash.message if crash else str(report.longrepr)
    return next(iter(text.strip().splitlines()), "")


class Annotations:
    def __init__(self):
        self.failed: dict[str, str] = {}

    def record(self, report):
        if not report.failed or report.nodeid in self.failed or len(self.failed) >= LIMIT:
            return
        # a collection report has no location: the node id starts with the file
        file, line, _ = getattr(report, "location", None) or (report.nodeid.split("::")[0], 0, "")
        self.failed[report.nodeid] = (f"::error file={escape_property(file)},line={(line or 0) + 1},"
                                      f"title={escape_property(report.nodeid)}::{escape(f'{report.nodeid}: {first_line(report)}')}")

    def pytest_runtest_logreport(self, report):
        self.record(report)

    def pytest_collectreport(self, report):
        self.record(report)

    def pytest_terminal_summary(self, terminalreporter):
        for command in self.failed.values():
            terminalreporter.write_line(command)
