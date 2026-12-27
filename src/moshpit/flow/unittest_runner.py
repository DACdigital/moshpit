"""Run the unittest tests of one folder and write JUnit XML: `runner.py <folder> <results file>`.

moshpit copies this file into the run's temp folder and starts it with the project's own interpreter, so it uses only
the standard library. One test case per test: a pass only when the test ran and passed. The results file is written
after the last test; a run that ends early leaves none and exits with a failure.
"""

import functools
import inspect
import os
import re
import sys
import traceback
import unittest
import xml.etree.ElementTree as ET
from typing import Any, cast

RANK = {"pass": 0, "skipped": 1, "failure": 2, "error": 3}  # the worst one counts for the whole test
MAX_MESSAGE, MAX_TRACE, MAX_NAME = 500, 4000, 300
NOT_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _clean(text: str, limit: int) -> str:
    text = NOT_XML.sub("?", text)
    # The start and the end: an import error says what is missing in its last line.
    return text if len(text) <= limit else f"{text[:limit // 3]} ... {text[-(limit - limit // 3 - 5):]}"


def _returns_nothing(test: Any, method: Any) -> Any:
    """`method` as a test method that fails when it returns something: a body behind a coroutine or a generator that
    nobody runs would pass otherwise."""
    def check(result: Any) -> None:
        if result is not None:
            raise test.failureException("the test returned something, so its body may never have run (an async test "
                                        "needs IsolatedAsyncioTestCase)")

    if isinstance(test, unittest.IsolatedAsyncioTestCase) and inspect.iscoroutinefunction(method):
        @functools.wraps(method)
        async def awaited() -> None:
            check(await method())
        return awaited

    @functools.wraps(method)
    def called() -> None:
        check(method())
    return called


class Recorder(unittest.TextTestResult):
    """The text output of unittest, plus the outcome of every test."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.cases: dict[str, dict[str, str]] = {}

    def record(self, test: Any, outcome: str, message: str = "", trace: str = "") -> dict[str, str]:
        whole = getattr(test, "test_case", test)  # a subTest counts for its test
        case = self.cases.setdefault(whole.id(), {"name": getattr(whole, "_testMethodName", whole.id()),
                                                  "outcome": "pass", "message": "", "trace": "", "label": "",
                                                  "sizes": ""})
        if RANK[outcome] > RANK[case["outcome"]]:
            label = ""
            if outcome in ("failure", "error"):  # which subTest
                size = test.params.get("viewport") if whole is not test else None  # a test may have its own params
                label = f"[{size}]" if size else test.id()[len(whole.id()):]
            case.update(outcome=outcome, message=message, trace=trace, label=label)
        return case

    def failed(self, test: Any, err: Any) -> None:
        # None for the stand-in unittest reports a class or module setup error with.
        assertion = getattr(getattr(test, "test_case", test), "failureException", None) or AssertionError
        outcome = "failure" if issubclass(err[0], assertion) else "error"
        self.record(test, outcome, f"{err[0].__name__}: {err[1]}", "".join(traceback.format_exception(*err)))

    def startTest(self, test: Any) -> None:
        super().startTest(test)
        name = getattr(test, "_testMethodName", "")
        method = getattr(test, name, None)
        if method is not None:
            setattr(test, name, _returns_nothing(test, method))  # unittest takes the method after startTest

    def addSuccess(self, test: Any) -> None:
        super().addSuccess(test)
        self.record(test, "pass")

    def addFailure(self, test: Any, err: Any) -> None:
        super().addFailure(test, err)
        self.failed(test, err)

    def addError(self, test: Any, err: Any) -> None:
        super().addError(test, err)
        self.failed(test, err)

    def addSubTest(self, test: Any, subtest: Any, err: Any) -> None:
        super().addSubTest(test, subtest, err)
        if err:
            self.failed(subtest, err)
            return
        case = self.record(subtest, "pass")
        if (size := subtest.params.get("viewport")) and f" {size} " not in f"{case['sizes']} ":
            case["sizes"] += f" {size}"  # each once: a long name is cut, and a size cut out reads as not run

    def addSkip(self, test: Any, reason: str) -> None:
        super().addSkip(test, reason)
        self.record(test, "skipped", reason)

    def addExpectedFailure(self, test: Any, err: Any) -> None:
        super().addExpectedFailure(test, err)
        self.record(test, "skipped", "marked as expected to fail, and it failed")

    def addUnexpectedSuccess(self, test: Any) -> None:
        super().addUnexpectedSuccess(test)
        self.record(test, "failure", "marked as expected to fail, but it passed")


def write(cases: list[dict[str, str]], path: str) -> None:
    suite = ET.Element("testsuite", name="unittest", tests=str(len(cases)))
    for case in cases:
        # moshpit reads the screen sizes from the [..] of a name: those that passed, or the one that failed.
        sizes = f"[{case['sizes'].strip()}]" if case["outcome"] == "pass" and case["sizes"] else case["label"]
        element = ET.SubElement(suite, "testcase", name=_clean(case["name"] + sizes, MAX_NAME))
        if case["outcome"] != "pass":
            child = ET.SubElement(element, case["outcome"], message=_clean(case["message"], MAX_MESSAGE))
            child.text = _clean(case["trace"], MAX_TRACE)
    ET.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


def main(folder: str, results: str) -> int:
    root = os.getcwd()
    sys.path[0] = root  # as `python -m unittest`: the project, not the folder of this file
    start = os.path.abspath(folder)
    package, parts = root, os.path.relpath(start, root).split(os.sep)
    for part in parts:
        package = os.path.join(package, part)
        if not os.path.isfile(os.path.join(package, "__init__.py")):
            top = None
            break
    else:
        top = root  # every folder is a package: relative imports work
    tests = unittest.defaultTestLoader.discover(start, top_level_dir=top)
    result = cast(Recorder, unittest.TextTestRunner(resultclass=Recorder, verbosity=2).run(tests))
    write(list(result.cases.values()), results)
    if not result.cases:
        return 5  # as pytest and unittest: nothing was tested
    failed = any(RANK[c["outcome"]] >= RANK["failure"] for c in result.cases.values())
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        code = main(*sys.argv[1:])
    except BaseException:  # also SystemExit(0) from a class setup: an unfinished run never exits with success
        traceback.print_exc()
        code = 1
    sys.exit(code)
