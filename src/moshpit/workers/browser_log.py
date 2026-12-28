"""What of a moshpit_browser call (workers/mcp.py) is written down: the run's events, and so all that reads them.

The text given to `fill` is not kept: whether it went into a password field is known only after the call is logged. A
page that shows it, or a target that holds it, is kept like any other text. Of the rest only what the tool takes is kept,
cut and cleaned of secrets."""

from typing import Any

from moshpit.privacy import hide_secrets

TOOL = "mcp__moshpit__moshpit_browser"
CUT = 200  # characters of an action, a path or a target
NOT_KEPT = "<not kept>"
REFUSED = "the call was refused"  # in place of an error, which may quote what was typed


def _path(path: str) -> str:
    """Without the query and the fragment: a form sent with GET puts the typed password there."""
    cut = min((at for at in (path.find("?"), path.find("#")) if at >= 0), default=-1)
    return path if cut < 0 else f"{path[:cut]}{path[cut]}..."


def logged_input(given: dict[str, Any]) -> dict[str, str]:
    kept = {name: given[name] for name in ("action", "path", "target", "size") if isinstance(given.get(name), str)}
    if "path" in kept:
        kept["path"] = _path(kept["path"])
    kept = {name: hide_secrets(value)[:CUT] for name, value in kept.items()}
    return {**kept, "text": NOT_KEPT} if "text" in given else kept


def logged_result(text: str, is_error: bool) -> str:
    """The whole text of a result, before anyone cuts it: a cut could leave a piece of a key."""
    return REFUSED if is_error else hide_secrets(text)
