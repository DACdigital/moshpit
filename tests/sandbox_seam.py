"""Start agent runs without the Bash sandbox, for tests that look at another layer. It replaces a function inside the
test process: moshpit itself has no setting for this, in the environment or in a project file."""

from moshpit.workers import claude


def without_bash_sandbox(monkeypatch) -> None:
    real = claude.sandbox_settings
    monkeypatch.setattr(claude, "sandbox_settings",
                        lambda deny_read, hosts=None: (None, real(deny_read, hosts)[1]))  # the Read deny rules stay
