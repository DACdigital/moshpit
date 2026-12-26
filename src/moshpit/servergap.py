"""Time in which the server itself did not run: the computer slept, or the event loop hung."""


def server_gap(last: float, now: float, every_s: float) -> tuple[float, float] | None:
    """For a check that runs every `every_s`: (from, to) when clearly more time than that has passed since `last`,
    else None."""
    return (last, now) if now - last > 2 * every_s else None
