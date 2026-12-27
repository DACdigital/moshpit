"""The runner moshpit uses for a project whose tests are unittest tests, run as a program like the merge check runs it."""

import os
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET

import pytest

from moshpit.flow import unittest_runner

HEAD = "import asyncio, atexit, os, sys, unittest\n"


def run(tmp_path, body, *, package=False):
    """(exit code, {test name: (tag or "pass", message)} or None without a results file, the printed text)."""
    folder = tmp_path / "tests" / "acceptance" / "R-1"
    folder.mkdir(parents=True, exist_ok=True)
    if package:
        for f in (folder, folder.parent, folder.parent.parent):
            (f / "__init__.py").write_text("")
        (folder / "helpers.py").write_text("ONE = 1\n")
    (tmp_path / "product.py").write_text("ONE = 1\n")
    (folder / "test_story.py").write_text(HEAD + textwrap.dedent(body))
    results = tmp_path / "results.xml"
    p = subprocess.run([sys.executable, unittest_runner.__file__, "tests/acceptance/R-1", str(results)], cwd=tmp_path,
                       capture_output=True, text=True, timeout=60, env={**os.environ, "RESULTS": str(results)})
    if not results.exists():
        return p.returncode, None, p.stderr
    cases = {}
    for tc in ET.parse(results).getroot().iter("testcase"):
        kid = next(iter(tc), None)
        cases[tc.get("name")] = ("pass", "") if kid is None else (kid.tag, kid.get("message"))
    return p.returncode, cases, p.stderr


def case(body):
    return "class T(unittest.TestCase):\n" + textwrap.indent(textwrap.dedent(body), "    ")


@pytest.mark.parametrize("body,tag,code", [
    ("def test_s1(self): pass", "pass", 0),
    ("def test_s1(self): self.assertEqual(1, 2)", "failure", 1),
    ("def test_s1(self): raise KeyError('x')", "error", 1),
    ("def test_s1(self): sys.exit(0)", "error", 1),
    ("def setUp(self): raise RuntimeError('no')\ndef test_s1(self): pass", "error", 1),
    ("@unittest.skip('later')\ndef test_s1(self): pass", "skipped", 0),
    ("@unittest.expectedFailure\ndef test_s1(self): self.fail('no')", "skipped", 0),
    ("@unittest.expectedFailure\ndef test_s1(self): pass", "failure", 1),
    ("async def test_s1(self): self.fail('never reached')", "failure", 1),
    ("def test_s1(self):\n    self.fail('never reached')\n    yield", "failure", 1),
    ("async def test_s1(self):\n    self.fail('never reached')\n    yield", "failure", 1),
    ("def test_s1(self):\n    self.params = ['a']\n    self.fail('no')", "failure", 1),
], ids=["passes", "assertion", "exception", "sys exit", "setup", "skipped", "expected failure",
        "unexpected success", "coroutine never awaited", "generator never run", "async generator", "a test with its own params"])
def test_only_a_test_that_ran_and_passed_is_a_pass(tmp_path, body, tag, code):
    got_code, cases, _ = run(tmp_path, case(body))
    assert (got_code, cases["test_s1"][0]) == (code, tag)


WRAPPERS = """
import functools

def make_async(f):
    @functools.wraps(f)
    async def inner(self): return f(self)
    return inner

def make_generator(f):
    @functools.wraps(f)
    def inner(self):
        yield f(self)
    return inner

def make_plain(f):
    @functools.wraps(f)
    def inner(self): return f(self)
    return inner

def bare(f):
    def inner(self): return f(self)
    return inner

async def later(): raise AssertionError("never reached")
"""


@pytest.mark.parametrize("base,method", [
    ("TestCase", "@make_async\ndef test_s1(self): self.fail()"),
    ("TestCase", "@make_generator\ndef test_s1(self): self.fail()"),
    ("IsolatedAsyncioTestCase", "@make_plain\nasync def test_s1(self): self.fail()"),
    ("TestCase", "@bare\nasync def test_s1(self): self.fail()"),
    ("TestCase", "def test_s1(self): return later()"),
    ("IsolatedAsyncioTestCase", "async def test_s1(self): return later()"),
    ("TestCase", "def test_s1(self): return True"),
], ids=["async around plain", "generator around plain", "plain around async", "bare around async",
        "returns a coroutine", "async returns a coroutine", "returns a value"])
def test_a_body_that_a_wrapper_leaves_unrun_is_not_a_pass(tmp_path, base, method):
    code, cases, _ = run(tmp_path, WRAPPERS + f"class T(unittest.{base}):\n" + textwrap.indent(method, "    "))
    assert (code, cases["test_s1"][0]) == (1, "failure")


@pytest.mark.parametrize("broken", [
    "class B(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls): raise ValueError('no server')\n"
    "    def test_s2(self): pass\n",
    "class B(unittest.TestCase):\n    @classmethod\n    def tearDownClass(cls): raise ValueError('no server')\n"
    "    def test_s2(self): pass\n",
    "def setUpModule(): raise ValueError('no server')\nclass B(unittest.TestCase):\n    def test_s2(self): pass\n",
], ids=["class setup", "class teardown", "module setup"])
def test_an_error_around_the_tests_is_reported_and_keeps_the_other_results(tmp_path, broken):
    (tmp_path / "tests" / "acceptance" / "R-1").mkdir(parents=True)
    (tmp_path / "tests" / "acceptance" / "R-1" / "test_other.py").write_text(HEAD + case("def test_s1(self): pass"))
    code, cases, _ = run(tmp_path, broken)
    assert code == 1 and cases["test_s1"][0] == "pass"
    assert any(tag == "error" and "no server" in message for tag, message in cases.values())


def test_an_async_test_case_runs_and_passes(tmp_path):
    body = "class T(unittest.IsolatedAsyncioTestCase):\n    async def test_s1(self): await asyncio.sleep(0)\n"
    assert run(tmp_path, body)[:2] == (0, {"test_s1": ("pass", "")})


@pytest.mark.parametrize("second,tag,name", [
    ("self.fail('too wide')", "failure", "test_s1[desktop]"),
    ("self.skipTest('no browser')", "skipped", "test_s1"),
    ("pass", "pass", "test_s1[phone desktop]"),  # the sizes that passed: moshpit sees a size that never ran
], ids=["a size fails", "a size is skipped", "every size passes"])
def test_one_screen_size_decides_the_whole_test(tmp_path, second, tag, name):
    _, cases, _ = run(tmp_path, case(f"""
        def test_s1(self):
            for size in ("phone", "desktop"):
                with self.subTest(viewport=size):
                    if size == "desktop":
                        {second}
    """))
    assert list(cases) == [name] and cases[name][0] == tag


def test_a_screen_size_is_listed_once(tmp_path):
    _, cases, _ = run(tmp_path, case("""
        def test_s1(self):
            for size in ("phone", "desktop", "phone"):
                with self.subTest(viewport=size):
                    pass
    """))
    assert list(cases) == ["test_s1[phone desktop]"]


def test_a_file_that_does_not_import_fails_under_its_name_and_says_why(tmp_path):
    code, cases, printed = run(tmp_path, "import not_there\n")
    assert code == 1 and cases["test_story"][0] == "error"
    assert "not_there" in cases["test_story"][1] and "Traceback" in printed


@pytest.mark.parametrize("body", [
    "@classmethod\ndef setUpClass(cls): sys.exit(0)\ndef test_s1(self): pass",
    "def test_s1(self): os._exit(0)",
    "def test_s1(self): raise KeyboardInterrupt",
], ids=["exit in class setup", "process ends", "interrupt"])
def test_a_run_that_ends_early_leaves_no_results(tmp_path, body):
    code, cases, _ = run(tmp_path, case(body))
    assert cases is None and (code != 0 or "os._exit" in body)


def test_the_results_file_replaces_one_a_test_wrote(tmp_path):
    fake = '<testsuite><testcase name="test_s1"/></testsuite>'
    _, cases, _ = run(tmp_path, case(f"def test_s1(self):\n    open(os.environ['RESULTS'], 'w').write('{fake}')\n"
                                     "    self.fail('no')"))
    assert cases["test_s1"][0] == "failure"


def test_no_test_found_is_not_a_success(tmp_path):
    assert run(tmp_path, "def test_s1(): pass\n")[:2] == (5, {})


def test_a_message_with_control_characters_still_makes_a_readable_file(tmp_path):
    _, cases, _ = run(tmp_path, case("def test_s1(self): self.fail('a\\x00b\\x1bc')"))
    assert "a?b?c" in cases["test_s1"][1]


@pytest.mark.parametrize("package", [False, True], ids=["plain folders", "packages"])
def test_the_tests_import_the_product_and_their_own_helpers(tmp_path, package):
    helper = "from .helpers import ONE as two\n" if package else "two = 1\n"
    assert run(tmp_path, helper + "import product\n" + case("def test_s1(self): self.assertEqual(product.ONE, two)"),
               package=package)[0] == 0
