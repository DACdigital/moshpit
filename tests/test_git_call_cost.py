"""What one of moshpit's git calls costs: the number of git processes it starts."""

import json

from moshpit.flow import gitio


def test_a_git_call_reads_the_config_once(repo, tmp_path, monkeypatch):
    """The call itself, one reading of the config and one question about `.gitmodules`."""
    trace = tmp_path / "trace"
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    gitio.git(repo, "rev-parse", "HEAD")
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    started = [e["argv"] for e in events if e["event"] == "start"]
    assert len(started) <= 3, started
