"""Go, wait or stop for the checks of the commit that would be merged. No call and no state: the caller reads the checks,
says how long they have looked the same, and acts on the answer."""

from dataclasses import dataclass

from moshpit.integrations.forge_merge import Checks

QUIET_SECONDS = 120  # checks start one after another: green has to last this long


@dataclass(frozen=True)
class Decision:
    verdict: str  # "go", "wait" or "stop"
    why: str  # "green", "no_checks", "settling", "running", "empty", "unreadable" or "failed"
    names: tuple[str, ...] = ()  # the checks that are the reason; they are GitHub's words


def snapshot(sha: str, checks: Checks) -> tuple:
    """What has to stay the same for QUIET_SECONDS: the commit and its checks. The order GitHub gives does not count."""
    return (sha, tuple(sorted(checks.entries)), checks.suites_running)


def decide(checks: Checks | None, *, no_checks: bool, unchanged_for: float) -> Decision:
    """`checks`: None when they could not be read. `no_checks`: a person signed that there are none (`forge.no_checks`).
    `unchanged_for`: seconds since `snapshot` of them last changed."""
    if checks is None:
        return Decision("wait", "unreadable")

    def named(outcome: str) -> tuple[str, ...]:
        return tuple(name for name, got in checks.entries if got == outcome)

    if failed := named("failed"):
        return Decision("stop", "failed", failed)
    if other := tuple(name for name, got in checks.entries if got not in ("ok", "running")):
        return Decision("wait", "unreadable", other)
    running = named("running")
    if running or checks.suites_running:
        return Decision("wait", "running", running)
    if not checks.entries and not no_checks:
        return Decision("wait", "empty")
    if unchanged_for < QUIET_SECONDS:
        return Decision("wait", "settling")
    return Decision("go", "green" if checks.entries else "no_checks")
