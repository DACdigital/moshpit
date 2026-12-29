"""Pytest plugin: run one part of the suite, and say which tests that part collected and ran.

Load it with `-p tests.ci_part --ci-part=K/N [--ci-part-report=PATH]`. Part K takes every Nth test of the sorted
node ids, so the N parts are disjoint, cover the suite and are the same size to within one test, and the tests of
one file (the slow ones often sit together) are spread over the parts. Under xdist each worker cuts the same part,
and only the controller writes the report:
{"part": K, "of": N, "collected": [every node id of the suite], "ran": [node ids that started],
 "failed": [node ids that failed, in any phase]}.
tools/check_parts.py reads the reports of all parts.
"""

import json
import os
from pathlib import Path

import pytest


def pytest_addoption(parser):
    parser.addoption("--ci-part", default=None, metavar="K/N", help="run part K of N parts of the suite")
    parser.addoption("--ci-part-report", default=None, metavar="PATH", help="write what this part collected and ran")


def pytest_configure(config):
    value = config.getoption("--ci-part")
    if value is None:
        return
    k, _, n = value.partition("/")
    if not (k.isdecimal() and n.isdecimal() and 1 <= int(k) <= int(n)):
        raise pytest.UsageError(f"--ci-part wants K/N with 1 <= K <= N, not {value!r}")
    config.pluginmanager.register(CiPart(config, int(k), int(n)), "ci-part-runner")


class CiPart:
    def __init__(self, config, part: int, of: int):
        self.config = config
        self.part = part
        self.of = of
        self.collected: list[str] = []
        self.ran: set[str] = set()
        self.failed: set[str] = set()

    @pytest.hookimpl(trylast=True)  # after -k and -m took theirs out
    def pytest_collection_modifyitems(self, config, items):
        self.collected = sorted(item.nodeid for item in items)
        mine = set(self.collected[self.part - 1::self.of])
        dropped = [item for item in items if item.nodeid not in mine]
        items[:] = [item for item in items if item.nodeid in mine]
        config.hook.pytest_deselected(items=dropped)
        if hasattr(config, "workeroutput"):
            config.workeroutput["ci_part_collected"] = self.collected

    @pytest.hookimpl(optionalhook=True)  # an xdist hook: the controller does not collect, a worker tells it
    def pytest_testnodedown(self, node, error):
        self.collected = getattr(node, "workeroutput", {}).get("ci_part_collected", self.collected)

    def pytest_runtest_logreport(self, report):
        self.ran.add(report.nodeid)
        if report.failed:
            self.failed.add(report.nodeid)

    def pytest_collectreport(self, report):
        if report.failed:  # a file that does not import has no test to name
            self.failed.add(report.nodeid)

    def pytest_sessionfinish(self, session):
        path = self.config.getoption("--ci-part-report")
        if not path or hasattr(self.config, "workerinput"):
            return
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps({"part": self.part, "of": self.of, "collected": self.collected,
                                   "ran": sorted(self.ran), "failed": sorted(self.failed)}))
        os.replace(tmp, target)
