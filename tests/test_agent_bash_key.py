"""In API key mode a command of an agent has no API key, and the CLI still signs its model requests with it. Real CLI,
real bubblewrap and socat, a fake model and a fake key: these tests fail, and do not skip, without the sandbox tools."""

import pytest

from moshpit.workers import claude
from moshpit.workers.claude import resolve_cli
from tests.test_sandbox_real_cli import disk, drive  # noqa: F401  (`disk` is a fixture)

# Built from parts, so that neither this file nor a command line holds the whole value.
KEY = "-".join(["FAKE", "agent", "shell", "key"])

# Run by Bash: looks in its own env, in the env and command line of every process it can see (Bash is one of them) and
# in every file it was started with already open.
LOOK = """
import glob, os
key = "-".join(["FAKE", "agent", "shell", "key"]).encode()
found = ["own env" for value in os.environ.values() if key.decode() in value]
read = 0
for path in glob.glob("/proc/[0-9]*/environ") + glob.glob("/proc/[0-9]*/cmdline"):
    try:
        data = open(path, "rb").read()
    except OSError:
        continue
    read += 1
    found += [path] if key in data else []
for fd in [int(name) for name in os.listdir("/proc/self/fd") if int(name) > 2]:
    try:
        os.set_blocking(fd, False)
        found += [f"descriptor {fd}"] if key in os.read(fd, 65536) else []
    except OSError:
        pass
print("looked at", "some" if read else "no", "processes; found:", found)
"""


@pytest.fixture(autouse=True)
def _real_cli(monkeypatch):
    monkeypatch.setattr(claude, "resolve_cli", resolve_cli)  # the suite points it at a fake path


def test_bash_and_a_program_it_starts_cannot_read_the_api_key(disk):  # noqa: F811
    work = disk / "work"
    work.mkdir()
    (work / "look.py").write_text(LOOK)
    signed: list = []

    _, _, results = drive(disk, ["env; cat /proc/[0-9]*/environ", "python3 look.py"], api_key=KEY, keys=signed)

    assert signed and set(signed) == {KEY}  # the CLI works, with this key
    assert len(results) == 2 and "ANTHROPIC_BASE_URL" in str(results[0]) and KEY not in str(results), results
    assert "looked at some processes; found: []" in str(results[1]), results
