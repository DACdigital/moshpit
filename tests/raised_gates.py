"""Open a gate the way moshpit's own code does: the API has no route that raises one."""

import contextlib

from moshpit import db
from moshpit.gates import approvals


def open_gate(app, gate: str, title: str, pid: str = "demo", **kw) -> dict:
    """The new approval, shaped as GET returns it. A gate denied by a rule fails the test."""
    with contextlib.closing(db.connect(app.state.db_path)) as conn:
        res = approvals.raise_gate(conn, app.state.bus, pid, gate, title, **kw)
    assert res.approval is not None, res.decision
    return res.approval
