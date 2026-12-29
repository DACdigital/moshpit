"""Start agent runs without the Bash sandbox, for tests that look at another layer. It replaces a method inside the
test process: moshpit itself has no setting for this, in the environment or in a project file."""

import sys

from moshpit.workers.claude import ClaudeAdapter


def without_bash_sandbox(monkeypatch) -> None:
    real = ClaudeAdapter.build_options

    def bare(*args, **kwargs):
        options = real(*args, **kwargs)
        options.sandbox = None  # the Read deny rules stay, they are in the settings
        return options

    monkeypatch.setattr(ClaudeAdapter, "build_options", bare)
    # the limit is for the sockets of the sandbox these runs do not get; a test folder path can be longer
    monkeypatch.setattr(ClaudeAdapter, "max_scratch_bytes", sys.maxsize)
