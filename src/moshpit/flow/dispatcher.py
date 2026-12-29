"""The dispatcher: moshpit starts ready tasks by itself (docs/m5/self-dispatch.md).

Picking a task is a rule check, so it is code, not an agent. A pass looks at every ready task, oldest first,
and starts the ones that pass every rule. A task that waits never blocks the tasks behind it. Every start and
every change of a task's waiting reason is audited with actor "dispatcher".

Pause (the off switch) and per-task holds are kept in dispatch_state and dispatch_hold, so they survive a
restart. With no row the dispatcher is on. Waiting reasons and the recent history are kept in memory.
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field

from moshpit import audit, commands, db, models, seat, stops
from moshpit.flow import order, plan, replan, retry, stall
from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunError, local_target, resolve_setup

log = logging.getLogger("moshpit.dispatcher")

ACTOR = "dispatcher"
HISTORY = 20
NOTE_WAITS = "a note for its item waits for the planner"


class _Later(str):
    """A waiting reason that ends without a person: the dispatcher starts the task then."""


@dataclass
class _State:
    reasons: dict[str, str] = field(default_factory=dict)  # task id -> last audited waiting reason
    history: list[dict] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    refused: set[str] = field(default_factory=set)  # task ids whose last start was refused


TRIGGERS = {"task": ("ready", "done", "cancelled", "stuck"), "agent": ("done", "stopped", "failed")}


class Dispatcher:
    def __init__(self, flow, *, tick_s: float = 60.0, health: models.HealthCheck = models.health_ok,
                 health_ttl_s: float = 10.0):
        self.flow = flow
        self.tick_s = tick_s
        self.health, self.health_ttl_s = health, health_ttl_s  # the check of a local endpoint is injectable
        self._health_seen: dict[str, tuple[float, bool]] = {}
        self._state: dict[str, _State] = {}
        self._tasks: list[asyncio.Task] = []
        self._pending: dict[str, asyncio.Task] = {}
        self._queue: asyncio.Queue | None = None
        self._again: set[str] = set()

    # triggers ----------------------------------------------------------------------------------

    async def start(self) -> None:
        """Run a pass when a task becomes ready or ends, a run ends, a gate is decided or a seat resumes,
        and every tick_s. Call from the app's event loop."""
        self._queue = self.flow.bus.subscribe()
        self._tasks = [asyncio.create_task(self._listen(self._queue))]
        if self.tick_s:
            self._tasks.append(asyncio.create_task(self._ticker()))

    async def stop(self) -> None:
        for t in [*self._tasks, *self._pending.values()]:
            t.cancel()
        self._tasks, self._pending = [], {}
        if self._queue:
            self.flow.bus.unsubscribe(self._queue)

    def wants(self, ev: dict) -> bool:
        kind = ev.get("kind")
        if kind == "commands":  # the operator accepted or removed one: a task may have waited for it
            return True
        if kind == "approval":
            return ev.get("status") in ("approved", "rejected", "answered")
        if kind == "seat":
            return ev.get("level") == "resumed"
        if kind in TRIGGERS:
            return ev.get("status", (ev.get("fields") or {}).get("status")) in TRIGGERS[kind]
        return False

    async def _listen(self, q: asyncio.Queue) -> None:
        while True:
            ev = await q.get()
            try:
                if self.wants(ev):
                    for pid in ([ev["project_id"]] if ev.get("project_id") else self._projects()):
                        self.poke(pid)
            except Exception:  # one bad event must not stop the listener
                log.exception("dispatcher: event handling failed")

    def wake(self, pid: str) -> None:
        """Ask for a pass when the dispatcher is running (auto dispatch on); otherwise the human starts tasks."""
        if self._queue is not None:
            self.poke(pid)

    def sends(self, c, pid: str) -> list[dict]:
        """The ready tasks moshpit starts by itself, now or when their reason ends; rows as `evaluate` gives them.
        None without auto dispatch. A task whose start was refused is not one until a start of it succeeds."""
        if self._queue is None:
            return []
        refused = self.state(pid).refused
        return [r for r in self.evaluate(c, pid)
                if r["task_id"] not in refused and (r["agent_id"] or isinstance(r["reason"], _Later))]

    def poke(self, pid: str) -> None:
        """Schedule a pass for the project. An event that comes while one is pending makes it run once more,
        so a change committed during a pass is never missed."""
        t = self._pending.get(pid)
        if t and not t.done():
            self._again.add(pid)
            return

        async def go() -> None:
            while True:
                self._again.discard(pid)
                await asyncio.sleep(0.05)  # let the event's own transaction finish first
                try:
                    await self.run_pass(pid)
                except Exception:
                    log.exception("dispatcher: pass for %s failed", pid)
                if pid not in self._again:
                    return

        self._pending[pid] = asyncio.create_task(go())

    def _projects(self) -> list[str]:
        with self.flow.conn() as c:
            return [r["project_id"] for r in c.execute(
                "SELECT DISTINCT project_id FROM task WHERE status IN ('ready', 'review')")]  # a review may wait

    async def _ticker(self) -> None:
        while True:
            await asyncio.sleep(self.tick_s)
            try:  # a database that is busy now must not end the ticks; each part apart
                for pid in self._projects():
                    self.poke(pid)
            except Exception:
                log.exception("dispatcher: the tick failed")
            try:
                await self.flow.go_on()  # the safety net of the autonomous flow: no event may have told of a change
            except Exception:
                log.exception("dispatcher: the autonomous flow could not go on")
            try:
                await self.flow.retry_posts()
            except Exception:  # one bad tick must not stop the ticker
                log.exception("dispatcher: the retry of failed review posts did not run")

    def state(self, pid: str) -> _State:
        return self._state.setdefault(pid, _State())

    # rules -------------------------------------------------------------------------------------

    def evaluate(self, c, pid: str) -> list[dict]:
        """Each ready task, in the one order (flow.order), with the agent it would get or the reason it waits."""
        paused, holds = self._paused(c, pid), self._holds(c, pid)
        mgr = self.flow.get_mgr()
        proj = c.execute("SELECT max_parallel_agents FROM project WHERE id = ?", (pid,)).fetchone()
        wip = proj["max_parallel_agents"] if proj else 1
        running = sum(1 for (p, _) in mgr.live if p == pid) + sum(1 for e in mgr.queue if e.project_id == pid)
        active = [dict(r) for r in c.execute(
            "SELECT id, owns FROM task WHERE project_id = ? AND status IN ('building', 'review')", (pid,))]
        gated = {r["task_id"] for r in c.execute(
            "SELECT task_id FROM approval WHERE project_id = ? AND status = 'open' AND task_id IS NOT NULL", (pid,))}
        no_setup = commands.refusal(c, pid, "setup")
        if commands.waiting(c, pid, "setup"):
            no_setup = "waiting for you to accept the setup command"
        noted = stall.noted_items(c, pid)
        taken: set[str] = set()
        out = []
        for t in [dict(r) for r in c.execute(
                f"SELECT * FROM task WHERE project_id = ? AND status = 'ready' ORDER BY {order.TOP_FIRST}", (pid,))]:
            row = {"task_id": t["id"], "item_id": t["item_id"], "role": t["role_id"], "agent_id": None, "reason": None}
            out.append(row)
            if paused:
                row["reason"] = f"dispatch paused by {paused['by']}: {paused['reason']}"
                continue
            if t["id"] in holds:
                h = holds[t["id"]]
                row["reason"] = f"held by {h['by']}: {h['reason']}"
                continue
            if stopped := stops.blocked(c, pid, task_id=t["id"], agent_id="", lead=False, person=stops.asked(), handoff=False):
                row["reason"] = stopped[1]  # a stopped task takes no slot and no agent from the ones behind it
                continue
            if no_setup and not t["worktree_path"]:  # a new worktree needs the setup command
                row["reason"] = no_setup
                continue
            if not t["worktree_path"] and (said := retry.start_refused(c, pid, t["id"])):  # the same would fail again
                row["reason"] = f"its start was refused: {said}. Send it yourself to try again, or accept another setup command"
                continue
            if t["item_id"] in noted:  # built now, it would be built without the note
                row["reason"] = NOTE_WAITS
                continue
            held = plan.task_hold(c, pid, t)
            if held:
                row["reason"] = f"waits for {', '.join(held)}"
                continue
            if why := replan.answer_hold(c, pid, t["item_id"]):
                row["reason"] = why
                continue
            if t["id"] in gated:
                row["reason"] = "has an open gate"
                continue
            mine = json.loads(t["owns"] or "[]")
            clash = next(((a["id"], both) for a in active
                          if (both := plan.overlaps(mine, json.loads(a["owns"] or "[]")))), None)
            if clash:
                row["reason"] = _Later(f"owns overlap with {clash[0]} ({', '.join(clash[1])})")
                continue
            if running >= wip:
                row["reason"] = _Later(f"WIP limit {running} of {wip}")
                continue
            try:
                free = self._free_agents(c, pid, t["role_id"] or plan.DEFAULT_ROLE, taken)
            except GateError as e:
                row["reason"] = _Later(e.message) if e.code == "AGENT_BUSY" else e.message
                continue
            agent, blocks = None, []
            for cand in free:  # an agent that cannot start is skipped; the next free one of the role may
                why, local = self._model_block(c, pid, cand)
                why = why or (None if local else self._seat_block(c, mgr, pid, cand))  # a local run uses no seat
                if not why:
                    agent = cand
                    break
                blocks.append(why)
            if not agent:
                row["reason"] = blocks[0]
                continue
            row["agent_id"] = agent
            taken.add(agent)
            running += 1
            active.append({"id": t["id"], "owns": t["owns"]})
        return out

    def _model_block(self, c, pid: str, agent: str) -> tuple[str | None, bool]:
        """(reason, is local). A local agent waits when its endpoint is unknown, too small for its role, or down. No fallback to
        Claude."""
        a = c.execute("SELECT * FROM agent WHERE project_id = ? AND id = ?", (pid, agent)).fetchone()
        role = c.execute("SELECT * FROM role WHERE project_id = ? AND id = ?", (pid, a["role_id"])).fetchone() if a else None
        if not role:
            return None, False
        model = resolve_setup(dict(role), dict(a))["model"]
        try:
            target = local_target(model, pid, self.flow.get_mgr().data_dir, role["id"])
        except RunError as e:
            return e.message, False
        if target and not self._up(target[0]):
            return f"endpoint {target[0].name} down", True
        return None, bool(target)

    def _up(self, ep: models.Endpoint) -> bool:
        """Never blocks the event loop: there it reads the last result (run_pass refreshes it first in a thread).
        Off the loop (an HTTP worker thread) a stale result is checked again here."""
        seen = self._health_seen.get(ep.url)
        if seen is None or time.monotonic() - seen[0] >= self.health_ttl_s:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return self._check(ep.url)
        return bool(seen and seen[1])

    def _check(self, url: str) -> bool:
        ok = bool(self.health(url))
        self._health_seen[url] = (time.monotonic(), ok)
        return ok

    async def _refresh_health(self, pid: str) -> None:
        """Check the stale local endpoints of the project in a thread, before the pass reads them."""
        try:
            eps = models.endpoints(self.flow.get_mgr().data_dir, pid)
        except Exception:
            return
        now = time.monotonic()
        stale = [e.url for e in eps.values()
                 if (s := self._health_seen.get(e.url)) is None or now - s[0] >= self.health_ttl_s]
        await asyncio.gather(*(asyncio.to_thread(self._check, u) for u in stale))

    async def _refresh_readings(self, pid: str) -> None:
        """Poll the seats of the project's agents whose reading is old, so a stale one does not block the pass."""
        mgr = self.flow.get_mgr()
        with self.flow.conn() as c:
            keys = {seat.key(c, pid, r["seat_user_id"]) for r in c.execute(
                "SELECT seat_user_id FROM agent WHERE project_id = ? AND def_status = 'active'", (pid,))}
        for key in sorted(keys):
            await mgr.refresh_reading(key)

    @staticmethod
    def _seat_block(c, mgr, pid: str, agent: str) -> str | None:
        """The seat the agent would run on: paused, or at the project's queue point, starts nothing new. The run
        manager would only queue the run; waiting here shows the reason on the panel."""
        a = c.execute("SELECT seat_user_id FROM agent WHERE project_id = ? AND id = ?", (pid, agent)).fetchone()
        p = c.execute("SELECT queue_at FROM project WHERE id = ?", (pid,)).fetchone()
        wrong = seat.waits(c, pid, agent) or seat.mismatch(c, pid, agent)
        if wrong:
            return wrong
        key = seat.key(c, pid, a["seat_user_id"] if a else None)
        limit = p["queue_at"] if p and p["queue_at"] is not None else mgr.pause_at
        if mgr.seat_paused(key):
            return _Later(f"seat {key} is paused")
        stale = mgr.stale_block(key)
        if stale:
            return stale
        u = mgr.utilization(key)
        if u >= limit:
            return _Later(f"seat {key} at its queue point ({limit:.0%})")
        return None

    def _free_agents(self, c, pid: str, role: str, taken: set[str]) -> list[str]:
        if role in ("planner", "advisor", "lead", "product-owner"):
            raise GateError(409, "NOT_DISPATCHED", f"role '{role}' is never dispatched")
        mgr = self.flow.get_mgr()
        ids = [r["id"] for r in c.execute(
            "SELECT id FROM agent WHERE project_id = ? AND role_id = ? AND def_status = 'active' ORDER BY id", (pid, role))]
        if not ids:
            raise GateError(409, "NO_AGENT", f"no active {role} agent")
        busy = ({v.agent_id for (p, _), v in mgr.live.items() if p == pid}
                | {e.agent_id for e in mgr.queue if e.project_id == pid} | taken)
        free = [i for i in ids if i not in busy]
        if not free:
            raise GateError(409, "AGENT_BUSY", f"no free {role} agent")
        return free

    # pass --------------------------------------------------------------------------------------

    async def run_pass(self, pid: str) -> dict:
        """Start every ready task that passes the rules. One pass per project at a time."""
        st = self.state(pid)
        async with st.lock:
            with stops.as_own():  # the ticker has no mark; a person's still wins
                return await self._pass(pid, st)

    async def _pass(self, pid: str, st) -> dict:
        kills = self.flow.get_mgr().kills  # what this pass starts is decided here
        try:
            await self.flow.acceptance_step(pid)  # scenarios for items whose spec was just approved
        except Exception:
            log.exception("dispatcher: acceptance step for %s failed", pid)
        await self._refresh_health(pid)
        await self._refresh_readings(pid)
        with self.flow.conn() as c:
            plan_ = self.evaluate(c, pid)
            for row in plan_:
                if row["reason"] and st.reasons.get(row["task_id"]) != row["reason"]:
                    st.reasons[row["task_id"]] = row["reason"]
                    audit.record(c, pid, "dispatch waits", "task", row["task_id"], {"reason": row["reason"]},
                                 actor_type="moshpit", actor_id=ACTOR)
            c.commit()
        started, waiting = [], [r for r in plan_ if r["reason"]]
        with self.flow.conn() as c:  # once per pass: the state covers every item
            replanning = self.flow.replan_state(c, pid)
        for row in waiting:  # a replan holds its items too, and says more than the note it was started with
            if replanning and row["item_id"] in replanning["items"] and row["reason"] == NOTE_WAITS:
                row["reason"] = f"its item is being replanned for {replanning['proposal']}"
        mgr = self.flow.get_mgr()
        decided, waits = {r["task_id"]: r for r in plan_}, mgr.folder_waits
        for row in plan_:
            if not row["agent_id"]:
                continue
            if waits != mgr.folder_waits:  # a start waited for its setup command, maybe for minutes: decide again
                waits = mgr.folder_waits
                with self.flow.conn() as c:
                    decided = {r["task_id"]: r for r in self.evaluate(c, pid)}
                    replanning = self.flow.replan_state(c, pid)
            now = decided.get(row["task_id"])
            if now and not now["agent_id"]:
                row["reason"] = now["reason"]
                waiting.append(row)
                continue
            with self.flow.conn() as c:  # a manual start since evaluate() may have taken the task
                still = c.execute("SELECT status, item_id FROM task WHERE project_id = ? AND id = ?",
                                  (pid, row["task_id"])).fetchone()
            if not now or not still or still["status"] != "ready":
                continue
            if replanning and still["item_id"] in replanning["items"]:  # the planner is about to rewrite it
                row["reason"] = f"its item is being replanned for {replanning['proposal']}"
                waiting.append(row)
                continue
            try:
                with stops.decision(kills):
                    run = await self.flow.get_mgr().start_run(pid, now["agent_id"], row["task_id"], actor_id=ACTOR)
            except Exception as e:  # a refused start waits for the next pass
                row["reason"] = f"start refused: {getattr(e, 'message', e)}"
                st.refused.add(row["task_id"])
                waiting.append(row)
                continue
            st.reasons.pop(row["task_id"], None)
            st.refused.discard(row["task_id"])
            entry = {"at": db.now(), "task_id": row["task_id"], "agent_id": now["agent_id"], "run_id": run["id"]}
            st.history = [entry, *st.history][:HISTORY]
            with self.flow.conn() as c:
                audit.record(c, pid, "dispatched", "task", row["task_id"],
                             {"agent": now["agent_id"], "run": run["id"],
                              "checks": ["ready", "no plan hold", "no open gate", "no owns overlap", "under WIP",
                                         "free agent of the role"]},
                             actor_type="moshpit", actor_id=ACTOR)
                c.commit()
            started.append(entry)
        return {"started": started, "waiting": [{"task_id": r["task_id"], "reason": r["reason"]} for r in waiting]}

    # human control -----------------------------------------------------------------------------

    @staticmethod
    def _paused(c, pid: str) -> dict | None:
        r = c.execute("SELECT * FROM dispatch_state WHERE project_id = ? AND paused_at IS NOT NULL", (pid,)).fetchone()
        return {"by": r["paused_by"], "reason": r["paused_reason"], "at": r["paused_at"]} if r else None

    @staticmethod
    def _holds(c, pid: str) -> dict[str, dict]:
        return {r["task_id"]: {"by": r["held_by"], "reason": r["reason"], "at": r["held_at"]}
                for r in c.execute("SELECT * FROM dispatch_hold WHERE project_id = ? ORDER BY held_at", (pid,))}

    def _change(self, pid: str, sql: str, args: tuple, action: str, target: str, data: dict, by: str) -> dict:
        with self.flow.conn() as c:
            c.execute(sql, args)
            audit.record(c, pid, action, "dispatch", target, data, actor_type="human", actor_id=by)
            c.commit()
        return self.status(pid)

    @staticmethod
    def _reason(reason: str, what: str) -> str:
        if not (reason or "").strip():
            raise GateError(422, "REASON_REQUIRED", f"a {what} needs a reason")
        return reason.strip()

    def pause(self, pid: str, by: str, reason: str) -> dict:
        r = self._reason(reason, "pause")
        return self._change(pid, "INSERT INTO dispatch_state (project_id, paused_by, paused_reason, paused_at) VALUES (?,?,?,?)"
                            " ON CONFLICT(project_id) DO UPDATE SET paused_by = excluded.paused_by,"
                            " paused_reason = excluded.paused_reason, paused_at = excluded.paused_at",
                            (pid, by, r, db.now()), "paused dispatch", pid, {"reason": r}, by)

    def resume(self, pid: str, by: str, reason: str) -> dict:
        r = self._reason(reason, "resume")
        out = self._change(pid, "DELETE FROM dispatch_state WHERE project_id = ?", (pid,), "resumed dispatch", pid,
                           {"reason": r}, by)
        self.flow.dispatch_resumed()
        return out

    def hold(self, pid: str, tid: str, by: str, reason: str) -> dict:
        r = self._reason(reason, "hold")
        return self._change(pid, "INSERT INTO dispatch_hold (project_id, task_id, held_by, reason, held_at) VALUES (?,?,?,?,?)"
                            " ON CONFLICT(project_id, task_id) DO UPDATE SET held_by = excluded.held_by,"
                            " reason = excluded.reason, held_at = excluded.held_at",
                            (pid, tid, by, r, db.now()), "held task from dispatch", tid, {"reason": r}, by)

    def release(self, pid: str, tid: str, by: str, reason: str) -> dict:
        r = self._reason(reason, "release")
        return self._change(pid, "DELETE FROM dispatch_hold WHERE project_id = ? AND task_id = ?", (pid, tid),
                            "released task to dispatch", tid, {"reason": r}, by)

    def status(self, pid: str) -> dict:
        with self.flow.conn() as c:
            rows = self.evaluate(c, pid)
            paused, holds = self._paused(c, pid), self._holds(c, pid)
        nxt = next((r for r in rows if r["agent_id"]), None)
        return {"state": "paused" if paused else ("idle" if not rows else "on"), "paused": paused,
                "next": nxt, "waiting": [r for r in rows if r["reason"]], "holds": holds,
                "history": self.state(pid).history}
