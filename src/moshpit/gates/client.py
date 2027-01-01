"""EngineGate: the GateClient that workers use, backed by the gate engine and approvals."""

from pathlib import Path

import anyio

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals
from moshpit.netguard import NETWORK_TOOL
from moshpit.workers.base import Decision

POINT_TO_GATE = {"spec": "spec", "risky": "risky", "stuck": "stuck", "role": "role"}
ARG_KEYS = ("command", "file_path", "url", "path", "pattern", "host")


def action_string(action: dict) -> str | None:
    """Claude Code permission syntax for a tool call: `Bash(git push origin)`, or the bare tool name."""
    tool = action.get("tool")
    if not tool:
        return None
    inp = action.get("input") or {}
    for key in ARG_KEYS:
        if isinstance(inp.get(key), str) and inp[key]:
            return f"{tool}({inp[key]})"
    return tool


def _title(point: str, action: dict, action_str: str | None) -> str:
    if point == "spec":
        return "Approve the spec (plan)"
    if point == "risky":
        title = f"Allow {action_str or 'a tool call'}"
        if rule := action.get("asked_by"):  # it is the accepted test command: say why it is asked all the same
            room = 200 - len(title) - len(" (asked by )")  # the rule is cut, never the command
            if room > 3:
                return f"{title} (asked by {rule if len(rule) <= room else rule[:room - 3] + '...'})"
        if action.get("tool") == NETWORK_TOOL and len(title) > 200:  # the end of a host name says who owns it
            return f"{title[:99]}...{title[-98:]}"
        return title[:200]
    if point == "role":
        return f"Role proposal: {(action.get('role') or {}).get('id', 'new role')}"
    text = action.get("question") or ((action.get("questions") or [{}])[0].get("text")) or action.get("reason")
    return f"Question: {text}"[:200] if text else "Agent is stuck"


class EngineGate:
    """Raises the right gate for a worker request and waits for the decision.

    A request is mapped as: approve -> allow, reject -> deny with the note, answer -> allow with
    updated_input["answer"], auto -> allow at once, deny rule -> deny with the reason, no approval.
    """

    def __init__(self, db_path: Path | str, bus: EventBus, wait_timeout: float | None = None):
        self.db_path, self.bus, self.wait_timeout = Path(db_path), bus, wait_timeout
        self.flow = None  # FlowService, set by flow.routes.install; runs effects after a decision

    def _connect(self):
        return db.connect(self.db_path)

    async def request_decision(self, gate_point: str, role: str, action: dict, context: dict) -> Decision:
        if gate_point not in POINT_TO_GATE:
            return Decision(False, f"unknown gate point '{gate_point}'")
        pid = context["project_id"]
        action_str = action_string(action) if gate_point == "risky" else None
        conn = self._connect()
        try:
            res = approvals.raise_gate(
                conn, self.bus, pid, POINT_TO_GATE[gate_point], _title(gate_point, action, action_str),
                role=role, action=action_str, task_id=context.get("task_id"), agent_id=context.get("agent_id"),
                run_id=context.get("run_id"), request_id=context.get("request_id"), payload=dict(action))
        finally:
            conn.close()
        if res.outcome == "denied":
            return Decision(False, res.decision.reason or "Denied by a gate rule.")
        if res.outcome == "approved":
            return Decision(True)
        assert res.approval is not None  # a pending outcome always carries its approval
        a = await approvals.wait_for_decision(self.bus, self._connect, pid, res.approval["id"],
                                              timeout=self.wait_timeout)
        return self._map(a)

    @staticmethod
    def _map(a: dict) -> Decision:
        note = a.get("decision_note")
        if a["status"] == "approved":
            return Decision(True, note)
        if a["status"] == "answered":
            return Decision(True, note, updated_input={"answer": a["answer"]})
        if a["status"] == "rejected":
            return Decision(False, note or "Rejected.")
        if a["status"] == "withdrawn":
            return Decision(False, note or "The approval was withdrawn.")
        return Decision(False, "The approval expired.")

    def _effects(self, conn, out: dict):
        """The same effects as a human decision (accept design, merge, ...), put in `out`."""
        def run(a: dict) -> None:
            if self.flow is not None:
                out.update(self.flow.after_decision(conn, a) or {})
        return run

    async def decide(self, approval_id: str, decision: str, reason: str, decided_by: str, *,
                     project_id: str, inside_scope: bool | None = None,
                     to_person: bool = False, seen: dict[str, str] | None = None,
                     until: str | None = None) -> dict:
        """The lead agent's decision (moshpit_decide). Only the lead's own session calls this."""
        def work() -> dict:
            conn = self._connect()
            fx: dict = {}
            try:
                a = approvals.decide(conn, self.bus, project_id, approval_id, decision, decider_kind="lead",
                                     decider_id=decided_by, note=reason, effects=self._effects(conn, fx),
                                     inside_scope=inside_scope,
                                     to_person=to_person, seen=seen, until=until)
                return {**a, "effects": fx} if fx else a
            finally:
                conn.close()
        # A merge can wait for minutes. An anyio thread, as for the HTTP route: the flow reaches the loop from it.
        return await anyio.to_thread.run_sync(work)

    async def answer(self, approval_id: str, answer: str, reason: str, decided_by: str, *, project_id: str) -> dict:
        """The lead answers a crew question (moshpit_answer); allowed only when the question is set to the lead."""
        conn = self._connect()
        fx: dict = {}
        try:
            a = approvals.decide(conn, self.bus, project_id, approval_id, "answer", decider_kind="lead",
                                 decider_id=decided_by, note=reason, answer=answer, effects=self._effects(conn, fx))
            return {**a, "effects": fx} if fx else a
        finally:
            conn.close()

    async def escalate(self, approval_id: str, reason: str, decided_by: str, *, project_id: str,
                       plain: dict | None = None) -> dict:
        conn = self._connect()
        try:
            return approvals.escalate(conn, self.bus, project_id, approval_id, decider_id=decided_by, note=reason,
                                      plain=plain)
        finally:
            conn.close()
