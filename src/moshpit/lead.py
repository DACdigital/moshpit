"""Lead agent driver: starts the lead run, tells it about approvals set to `lead`, hands it over daily.

The lead settles approvals through the moshpit_decide, moshpit_answer and moshpit_escalate tools of its own
session (runs/manager.py). This module only starts it, nudges it and schedules the handoff. It also gives a question the
lead never answered to the human once the project's `lead.answer_timeout_min` has passed, or when the lead run ends.
"""

import asyncio
import contextlib
import json
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable

from moshpit import audit, db, handoff, stops
from moshpit.digest import approval_message, build_digest
from moshpit.events import EventBus
from moshpit.flow import autopilot
from moshpit.gates import approvals
from moshpit.loader import DEFAULT_ANSWER_TIMEOUT_MIN, load_definition
from moshpit.privacy import agent_error
from moshpit.runs.manager import RunError, RunManager
from moshpit.safe_read import read_text_safe
from moshpit.servergap import server_gap

DAY_S = 24 * 3600
RETRY_CODES = ("TURN_RUNNING", "SEAT_PAUSED", "RUN_NOT_ACTIVE")
RUN_ENDED_REASON = "the lead run ended"


@dataclass
class _Session:
    """What a lead session looked like when moshpit first saw it: the milestones count from here."""
    run_id: str
    phase: str | None
    t0: float
    merged: int = 0
    ctx_mark: int | None = None  # context size of a consumed context trigger: only a larger one is a new event
STOPPING_WAIT_S = 10.0  # longer than a stop waits for the turn to end
REMINDERS = 2  # times an idle lead is told again of an open approval before it goes to the human
LONGEST_WAIT = 3  # times the timeout: then the person gets it, however busy the lead is
REMIND_AFTER_S = 300  # idle time before a reminder; a sixth of the project's timeout when that is shorter
STILL_OPEN = "Still open, you have not decided it. "


SILENT_GAVE_UP = ("The lead stopped: it showed no sign of life again and again, so moshpit did not start it again. "
                  "Press Start the lead on the project page.")
CRASHED_GAVE_UP = ("The lead stopped: its run failed again and again, so moshpit did not start it again. "
                   "Press Start the lead on the project page.")


def silent_give_up_line(conn: sqlite3.Connection, project_id: str, mgr: RunManager | None = None) -> str | None:
    """`give_up_line` for a silent lead only: nothing starts such a lead again but a person."""
    line = give_up_line(conn, project_id, mgr)
    return line if line == SILENT_GAVE_UP else None


def give_up_line(conn: sqlite3.Connection, project_id: str, mgr: RunManager | None = None) -> str | None:
    """What to tell the person while moshpit has given up restarting the lead and no lead run came after, else None.
    With `mgr`, a lead start that still waits ends the give-up too."""
    if mgr is not None and mgr.lead_coming(project_id):
        return None
    r = conn.execute("SELECT object_id, detail FROM audit_event WHERE project_id = ? AND action = 'gave up restarting lead'"
                     " ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()
    if not r:
        return None
    later = conn.execute("SELECT 1 FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                         " JOIN project p ON p.id = r.project_id WHERE r.project_id = ? AND a.role_id = p.lead_role"
                         " AND r.rowid > (SELECT rowid FROM run WHERE project_id = r.project_id AND id = ?)",
                         (project_id, r["object_id"])).fetchone()
    if later:
        return None
    return SILENT_GAVE_UP if json.loads(r["detail"]).get("reason") == "silent" else CRASHED_GAVE_UP


class LeadAgent:
    def __init__(self, get_mgr: Callable[[], RunManager], db_path: Path | str, bus: EventBus, *,
                 auto_start: bool = False, daily_s: float = DAY_S, tick_s: float = 60.0,
                 poll_s: float = 0.5, clock: Callable[[], float] = time.time, max_tries: int = 600,
                 sleep: Callable[[float], Awaitable] = asyncio.sleep):
        """auto_start: start the lead run on demand when an approval goes to the lead. Off in tests."""
        self.get_mgr, self.db_path, self.bus = get_mgr, Path(db_path), bus
        self.auto_start, self.daily_s, self.tick_s, self.poll_s = auto_start, daily_s, tick_s, poll_s
        self.clock, self.max_tries, self._sleep = clock, max_tries, sleep
        self._pending: dict[str, list[str]] = defaultdict(list)
        self._senders: dict[str, asyncio.Task] = {}
        self._tasks: list[asyncio.Task] = []
        self._queue: asyncio.Queue | None = None
        self._restarts: dict[str, list[float]] = defaultdict(list)
        self._sessions: dict[str, _Session] = {}
        self._config_error: dict[str, str] = {}
        self._noted: dict[str, set[str]] = defaultdict(set)  # skips already audited per project: each is audited once
        self._backoff: dict[str, float] = {}  # no handoff before this time after a failed start
        self._handoffs: dict[str, list[float]] = defaultdict(list)
        self._timeout_audited: dict[str, set[str]] = defaultdict(set)  # answer-timeout fallbacks audited per project
        self._last_tick: float | None = None  # when the ticker last went round
        self._awake_since = 0.0  # the end of the last gap: the lead's waits count from here, not from before it
        self._told_all: dict[str, float] = {}  # per project: when the lead was last told of all that waits
        self._quiet_since: dict[str, float] = {}  # the lead's idle time counts from here
        self._held: set[str] = set()  # projects a stop or pause held at the last look
        self.restart_base_s, self.restart_window_s, self.max_restarts = 10.0, 1800.0, 3
        self._silent_restarts: dict[str, list[float]] = defaultdict(list)
        self.silent_window_s = 4 * 3600.0  # a silent lead takes 30 minutes to be stopped: a window of its own

    # crash restart ---------------------------------------------------------------------------

    def lead_worked(self, project_id: str) -> None:
        """A lead that did something in between is not stuck in a silent loop: the silent count starts new."""
        self._silent_restarts.pop(project_id, None)

    async def on_lead_exit(self, project_id: str, run_id: str, reason: str) -> bool:
        """The lead run failed (crash, error). Start a fresh lead with a new digest, after a backoff.
        At most `max_restarts` in `restart_window_s` (`silent_window_s` for a silent lead, which is counted apart);
        after that the human must start it."""
        if not self.auto_start:
            return False
        now = self.clock()
        restarts, window = (self._silent_restarts, self.silent_window_s) if reason == "silent" \
            else (self._restarts, self.restart_window_s)
        recent = [t for t in restarts[project_id] if now - t < window]
        conn = db.connect(self.db_path)
        try:
            if len(recent) >= self.max_restarts:
                audit.record(conn, project_id, "gave up restarting lead", "run", run_id,
                             {"reason": reason, "restarts": len(recent)}, actor_type="moshpit", actor_id="moshpit")
                conn.commit()
                return False
        finally:
            conn.close()
        restarts[project_id] = [*recent, now]
        await asyncio.sleep(self.restart_base_s * 2 ** len(recent))
        ensured = await self._ensure_unasked(project_id)
        if ensured is None:  # stopped during the backoff, or before it
            conn = db.connect(self.db_path)
            try:
                audit.record(conn, project_id, "did not restart lead", "run", run_id, {"why": "stopped"},
                             actor_type="moshpit", actor_id="moshpit")
                if not stops.stopped_at(conn, project_id):  # only a pause holds it: made on resume
                    stops.keep(conn, project_id, "_ask_lead",
                               [project_id, "The lead run before you failed while dispatch was paused. Carry on."])
                conn.commit()
            finally:
                conn.close()
            return False
        new_id, started = ensured
        conn = db.connect(self.db_path)
        try:
            audit.record(conn, project_id, "restarted lead", "run", new_id,
                         {"after": run_id, "reason": reason, "started": started},
                         actor_type="moshpit", actor_id="moshpit")
            conn.commit()
        finally:
            conn.close()
        return started

    # digest and start ------------------------------------------------------------------------

    def digest(self, project_id: str) -> str:
        conn = db.connect(self.db_path)
        try:
            return build_digest(conn, project_id, self.get_mgr().data_dir)
        finally:
            conn.close()

    async def ensure(self, project_id: str, manual: bool = False) -> tuple[str, bool]:
        """Return (run id, started) of the lead run, starting one with a fresh digest if none is live. `manual`: a
        person asked, which also lifts a stop."""
        mgr = self.get_mgr()
        if manual:  # a lead a stop is ending is not a lead: wait for its end, then start a fresh one
            self.lead_worked(project_id)  # a person's start gets the full count again
            loop = asyncio.get_running_loop()
            end = loop.time() + STOPPING_WAIT_S
            while mgr.lead_stopping(project_id):
                if loop.time() > end:
                    raise RunError(409, "LEAD_STOPPING", "the lead is still stopping, try again")
                await asyncio.sleep(self.poll_s)
        live = mgr.lead_runs(project_id)
        if live:
            if manual:
                mgr.lift_for_live_lead(project_id)
            return live[0][1], False
        if waiting := [e["run_id"] for e in mgr.queued(project_id) if e["agent_id"] in mgr.lead_agents(project_id)]:
            return waiting[0], False
        with contextlib.nullcontext() if manual or stops.asked() else stops.by_moshpit():
            run = await mgr.start_lead(project_id, manual=manual)
        return run["id"], True

    async def _ensure_unasked(self, project_id: str) -> tuple[str, bool] | None:
        """`ensure` for a start nobody asked for: None when a stop refuses it."""
        try:
            return await self.ensure(project_id)
        except RunError as e:
            if e.code not in stops.CODES:
                raise
            self.escalate_run_ended(project_id, dropped=True)  # no lead will come: the person has its questions
            return None

    def _held_by_silence(self, project_id: str) -> bool:
        """With no live lead: moshpit gave up on a silent one, so only a person's act starts the next. The questions go
        to the person now, as after any give-up; other approvals stay the lead's until the answer timeout."""
        conn = db.connect(self.db_path)
        try:
            held = not stops.asked() and silent_give_up_line(conn, project_id, self.get_mgr()) is not None
        finally:
            conn.close()
        if held:
            self.escalate_run_ended(project_id, dropped=True)
        return held

    # approvals -------------------------------------------------------------------------------

    async def start(self) -> None:
        """Listen for approvals, give the questions the lead never answered to the human and run the daily check.
        Call from the app's event loop. The start-up scan is what a restart needs: no timer survives it."""
        with contextlib.suppress(Exception):  # a database that cannot be read must not keep the app from starting
            self.escalate_run_ended()  # first: it names the cause better than the timeout does
        with contextlib.suppress(Exception):  # apart: a failure above must not cost the overdue questions their scan
            self.escalate_unanswered(gates=not self.auto_start)  # a lead that can start is told of its gates first
        q = self.bus.subscribe()
        self._tasks = [asyncio.create_task(self._listen(q)), asyncio.create_task(self._ticker())]
        self._queue = q
        if self.auto_start:  # a restart: no lead knows what waits
            self._tasks.append(asyncio.create_task(self.wake()))

    async def stop(self) -> None:
        for t in [*self._tasks, *self._senders.values()]:
            t.cancel()
        for t in [*self._tasks, *self._senders.values()]:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks, self._senders = [], {}
        if self._queue:
            self.bus.unsubscribe(self._queue)

    async def _listen(self, q: asyncio.Queue) -> None:
        while True:
            ev = await q.get()
            if ev.get("kind") == "merge" and ev.get("outcome") == "merged" and ev.get("project_id"):
                with contextlib.suppress(Exception):
                    await self._on_event(ev)
                continue
            if ev.get("kind") == "approval" and ev.get("event") in ("created", "moved") and ev.get("mode") == "lead" \
                    and ev.get("status") == "open":
                with contextlib.suppress(Exception):  # one bad event must not stop the listener
                    await self.on_lead_approval(ev["project_id"], ev["approval_id"])

    async def on_lead_approval(self, project_id: str, approval_id: str, again: bool = False) -> None:
        """An approval now waits for the lead. Message the running lead, or start one (its digest lists it)."""
        mgr = self.get_mgr()
        if not mgr.lead_runs(project_id):
            if not self.auto_start or self._held_by_silence(project_id):
                return
            await self._ensure_unasked(project_id)
            return
        conn = db.connect(self.db_path)
        try:
            text = approval_message(conn, project_id, approval_id)
        finally:
            conn.close()
        self._pending[project_id].append(STILL_OPEN + text if again else text)
        t = self._senders.get(project_id)
        if not t or t.done():
            self._senders[project_id] = asyncio.create_task(self._deliver(project_id))

    async def _deliver(self, project_id: str) -> None:
        """Send the waiting messages as one message. The lead may be mid-turn: try again shortly."""
        for _ in range(self.max_tries):
            if not self._pending[project_id]:
                return
            mgr = self.get_mgr()
            runs = mgr.lead_runs(project_id)
            if not runs:  # the lead ended: a fresh one gets the digest, which lists what is open
                self._pending[project_id].clear()
                if self.auto_start and not self._held_by_silence(project_id):
                    await self._ensure_unasked(project_id)
                return
            text = "\n\n".join(self._pending[project_id])
            try:
                await mgr.send_message(project_id, runs[0][1], text, person=None)  # moshpit's own text
            except RunError as e:
                if e.code not in RETRY_CODES:
                    raise
                await asyncio.sleep(self.poll_s)
                continue
            self._pending[project_id].clear()
            return

    # handoff at a milestone ------------------------------------------------------------------

    async def _on_event(self, ev: dict) -> None:
        """A task was merged: count it for the live lead session and check the milestones."""
        pid = ev["project_id"]
        if sess := self._session(pid):
            sess.merged += 1
            await self.check_handoff(pid)

    def _session(self, project_id: str) -> _Session | None:
        """The milestone baseline of the live lead session; a new run id starts a new baseline."""
        runs = self.get_mgr().lead_runs(project_id)
        if not runs:
            self._sessions.pop(project_id, None)
            return None
        run_id = runs[0][1]
        sess = self._sessions.get(project_id)
        if not sess or sess.run_id != run_id:
            conn = db.connect(self.db_path)
            try:
                row = conn.execute("SELECT current_phase FROM project WHERE id = ?", (project_id,)).fetchone()
                run = conn.execute("SELECT started_at FROM run WHERE project_id = ? AND id = ?",
                                   (project_id, run_id)).fetchone()
            finally:
                conn.close()
            t0 = datetime.fromisoformat(run["started_at"]).timestamp() if run else self.clock()
            sess = self._sessions[project_id] = _Session(run_id, row[0] if row else None, t0)
        return sess

    def _config(self, conn, project_id: str, mgr: RunManager) -> handoff.HandoffConfig | None:
        """The lead_handoff setting, or None when it cannot be read: audited once per distinct error."""
        try:
            cfg = handoff.read_config(mgr.data_dir, project_id)
            self._config_error.pop(project_id, None)
            return cfg
        except Exception as e:
            msg = f"{type(e).__name__}: {agent_error(e)}"[:300]
            if self._config_error.get(project_id) != msg:
                self._config_error[project_id] = msg
                audit.record(conn, project_id, "lead handoff skipped", "project", project_id,
                             {"outcome": "invalid_config", "error": msg}, actor_type="moshpit", actor_id="moshpit")
                conn.commit()
            return None

    async def check_handoff(self, project_id: str) -> str | None:
        """Check the milestones of the live lead session; hand it over when one is reached. Returns the reason."""
        mgr = self.get_mgr()
        sess = self._session(project_id)
        if not sess:
            return None
        conn = db.connect(self.db_path)
        try:
            cfg = self._config(conn, project_id, mgr)
            row = conn.execute("SELECT current_phase FROM project WHERE id = ?", (project_id,)).fetchone()
        finally:
            conn.close()
        if not cfg:
            return None
        tokens = mgr.lead_context_tokens(project_id, sess.run_id)
        if sess.ctx_mark is not None:  # a failed switch used this trigger up: only a larger context is a new event
            if tokens is not None and tokens > sess.ctx_mark:
                sess.ctx_mark = None
            else:
                tokens = None
        reason = handoff.check_trigger(
            cfg, merged=sess.merged, phase_start=sess.phase, phase_now=row[0] if row else None,
            context_tokens=tokens, age_s=self.clock() - sess.t0)
        if reason and await self.handoff(project_id, reason):
            return reason
        return None

    def _note(self, project_id: str, text: str, **detail) -> None:
        """One audit row for a handoff that was skipped or failed."""
        conn = db.connect(self.db_path)
        try:
            audit.record(conn, project_id, text, "project", project_id, detail, actor_type="moshpit", actor_id="moshpit")
            conn.commit()
        finally:
            conn.close()

    def _consume(self, conn, project_id: str, run_id: str, reason: str) -> None:
        """A failed switch uses up the trigger that started it, so only a new trigger event (more merges, a new phase,
        a larger context) or a human starts the next one. The back-off is a second guard, not the first."""
        sess = self._sessions.get(project_id)
        if not sess or sess.run_id != run_id:
            return
        if reason == "merged_tasks":
            sess.merged = 0
        elif reason == "phase_change":
            row = conn.execute("SELECT current_phase FROM project WHERE id = ?", (project_id,)).fetchone()
            sess.phase = row[0] if row else None
        elif reason == "context_size":
            sess.ctx_mark = self.get_mgr().lead_context_tokens(project_id, run_id)

    def _once(self, project_id: str, key: str) -> bool:
        """True the first time for this project and key: a skipped handoff is audited once, not on every tick."""
        seen = self._noted[project_id]
        if key in seen:
            return False
        seen.add(key)
        return True

    async def handoff(self, project_id: str, reason: str, force: bool = False) -> bool:
        """Start a fresh lead from a file built from the database, then end the live one. The model is the lead's
        own when it has one; the setting `model` only when the lead has none. A switched off setting is respected,
        also for a coordinator's 'requested', unless `force`. At most MAX_PER_HOUR per project, and after a failed
        start nothing is tried for FAIL_BACKOFF_S. Returns True when a handoff started or is pending."""
        mgr = self.get_mgr()
        runs = mgr.lead_runs(project_id)
        if not runs:
            return False
        run_id, now = runs[0][1], self.clock()
        conn = db.connect(self.db_path)
        try:
            cfg = self._config(conn, project_id, mgr)
            agent = conn.execute(
                "SELECT a.id, a.role_id, a.model, json_extract(a.setup, '$.model') AS chosen FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                " WHERE r.project_id = ? AND r.id = ?", (project_id, run_id)).fetchone()
        finally:
            conn.close()
        if not cfg or not agent:
            return False
        if cfg.min_age_set is not None and self._once(project_id, f"clamp:{cfg.min_age_set}"):
            self._note(project_id, "lead handoff config", outcome="min_age_raised", configured=cfg.min_age_set,
                       used=cfg.min_age_s)
        if not cfg.enabled and not force:
            if reason == "requested" and self._once(project_id, "disabled"):
                self._note(project_id, "lead handoff skipped", outcome="disabled", reason=reason)
            return False
        if now < self._backoff.get(project_id, 0.0):
            return False
        recent = [t for t in self._handoffs[project_id] if now - t < 3600.0]
        self._handoffs[project_id] = recent
        if len(recent) >= handoff.MAX_PER_HOUR and not force:
            if self._once(project_id, f"cap:{recent[0]}"):
                self._note(project_id, "lead handoff skipped", outcome="cap", handoffs=len(recent), per_hour=handoff.MAX_PER_HOUR)
            return False
        own = agent["model"] or agent["chosen"]  # `chosen`: the model the agent file names, a person's choice
        explicit = own not in (None, "", "default")
        model = own if explicit else cfg.model
        if err := handoff.model_error(model, agent["role_id"], mgr.data_dir, project_id, chosen=explicit):
            if self._once(project_id, f"model:{err}"):
                self._note(project_id, "lead handoff skipped", outcome="invalid_model", model=model, error=err[:300])
            return False
        tokens = mgr.lead_context_tokens(project_id, run_id)

        def build() -> str:  # at the switch (turn end), so the file shows what the last turn did
            c = db.connect(self.db_path)
            try:
                note = mgr.data_dir / "handoff" / f"lead-{project_id}" / f"{run_id}.md"  # saved by moshpit_handoff
                # a missing note is normal; a damaged one raises ReadError, so the switch fails and the old lead stays
                text = handoff.build_handoff(c, project_id, reason=reason, notes=read_text_safe(note, default=None))
                if not explicit:  # the fresh run reads the model from the agent row; only now is the switch certain
                    c.execute("UPDATE agent SET model = ? WHERE project_id = ? AND id = ? AND json_extract(setup, '$.model') IS NULL",
                              (model, project_id, agent["id"]))  # not over a choice made meanwhile
                    c.commit()
                return text
            finally:
                c.close()

        async def switched(new_id: str | None, error: str | None) -> None:
            conn = db.connect(self.db_path)
            try:
                if new_id:
                    self._handoffs[project_id].append(self.clock())
                    self._backoff.pop(project_id, None)
                    used = conn.execute("SELECT model FROM run WHERE project_id = ? AND id = ?",
                                        (project_id, new_id)).fetchone()[0]  # a person may have chosen since build()
                    audit.record(conn, project_id, "lead handoff", "run", new_id,
                                 {"reason": reason, "model": used, "from": run_id, "context_tokens": tokens},
                                 actor_type="moshpit", actor_id="moshpit")
                else:
                    if not explicit:  # the lead keeps what it had, unless someone changed the model since build()
                        conn.execute("UPDATE agent SET model = ? WHERE project_id = ? AND id = ? AND model = ?",
                                     (agent["model"], project_id, agent["id"], model))
                    self._backoff[project_id] = self.clock() + handoff.FAIL_BACKOFF_S
                    self._consume(conn, project_id, run_id, reason)
                    audit.record(conn, project_id, "lead handoff failed", "run", run_id,
                                 {"reason": reason, "error": error, "retry_after_s": handoff.FAIL_BACKOFF_S},
                                 actor_type="moshpit", actor_id="moshpit")
                conn.commit()
            finally:
                conn.close()

        async def abandoned(new_id: str, why: str) -> None:  # the fresh lead died after it went live: the old one stays
            self._backoff[project_id] = self.clock() + handoff.FAIL_BACKOFF_S
            conn = db.connect(self.db_path)
            try:
                self._consume(conn, project_id, run_id, reason)
            finally:
                conn.close()
            self._note(project_id, "lead handoff failed", reason=reason, error=why, run=new_id,
                       retry_after_s=handoff.FAIL_BACKOFF_S)

        return await mgr.handoff_now(project_id, run_id, build, switched, abandoned)

    # questions the lead never answered ----------------------------------------------------------

    async def wake(self, project_id: str | None = None) -> None:
        """Tell the lead of everything that waits for it: the running one in one message, else a new one by its
        digest. Nothing while a stop or pause holds the project. Autonomous projects only."""
        for pid, waiting in self._unanswered(flow_gates=True).items():
            if project_id in (None, pid) and self._autonomous(pid) and not self._holds(pid):
                self._quiet_since[pid] = self._told_all[pid] = self.clock()
                if not self.get_mgr().lead_runs(pid):
                    waiting = waiting[:1]  # one start: the new lead's digest lists the rest
                for approval_id, _ in waiting:
                    with contextlib.suppress(Exception):  # one bad row must not cost the others their message
                        await self.on_lead_approval(pid, approval_id)

    def _row(self, sql: str, *args):
        conn = db.connect(self.db_path)
        try:
            return conn.execute(sql, args).fetchone()
        finally:
            conn.close()

    def _autonomous(self, project_id: str) -> bool:
        return self._row("SELECT autonomy FROM project WHERE id = ?", project_id)[0] == "autonomous"

    def _holds(self, project_id: str) -> bool:
        """A stop or a dispatch pause holds the project."""
        return bool(self._row("SELECT 1 FROM start_stop WHERE project_id = ? UNION ALL SELECT 1 FROM dispatch_state"
                              " WHERE project_id = ? AND paused_at IS NOT NULL", project_id, project_id))

    def _idle(self, project_id: str) -> bool:
        runs = self.get_mgr().lead_runs(project_id)
        return bool(runs) and self.get_mgr().lead_idle(project_id, runs[0][1])

    @staticmethod
    def _step(approval_id: str, raised_at: float) -> str:
        """The autopilot step the reminders of one wait are counted under, in the audit log: a restart keeps them."""
        return f"lead:{approval_id}:{int(raised_at)}"

    def _reminders(self, project_id: str, approval_id: str, raised_at: float) -> int:
        conn = db.connect(self.db_path)
        try:
            return autopilot.tries(conn, project_id, self._step(approval_id, raised_at))
        finally:
            conn.close()

    def _quiet_long_enough(self, project_id: str) -> bool:
        step = min(REMIND_AFTER_S, self._answer_timeout_min(project_id) * 10)
        return self.clock() - max(self._quiet_since.get(project_id, 0), self._awake_since) >= step

    async def remind(self) -> list[str]:
        """Tell an idle lead again, in one message, of what it has not decided: at most REMINDERS times each. A project
        that a stop or pause no longer holds is told of all of it at once. Returns the ids reminded of."""
        done: list[str] = []
        for pid, waiting in self._unanswered(flow_gates=True).items():
            if not self._autonomous(pid):
                continue
            if self._holds(pid):
                self._held.add(pid)
                continue
            if pid in self._held or not self._idle(pid):
                self._quiet_since[pid] = self.clock()
                if pid in self._held:
                    self._held.discard(pid)
                    await self.wake(pid)
                continue
            if not self._quiet_long_enough(pid):
                continue
            step = min(REMIND_AFTER_S, self._answer_timeout_min(pid) * 10)
            due = [(a, at, n) for a, at in waiting
                   if self.clock() - at >= step and (n := self._reminders(pid, a, at)) < REMINDERS]
            for approval_id, at, n in due:
                conn = db.connect(self.db_path)
                try:
                    autopilot.try_failed(conn, pid, self._step(approval_id, at), f"{self._step(approval_id, at)}:{n}",
                                         "the lead did not decide it")
                    conn.commit()
                finally:
                    conn.close()
                with contextlib.suppress(Exception):  # one bad row must not cost the others their reminder
                    await self.on_lead_approval(pid, approval_id, again=True)
                done.append(approval_id)
            if due:
                self._quiet_since[pid] = self.clock()
        return done

    def _may_give_up(self, project_id: str, approval_id: str, raised_at: float) -> bool:
        """In an autonomous project an approval goes to the human only after the lead was reminded of it and stayed
        idle again. With no live lead (it may still wait for a place) it gets one timeout. Never while a stop or pause holds. A lead that is never idle
        keeps it LONGEST_WAIT times the timeout, counted from the last time it was told of all that waits."""
        if not self._autonomous(project_id) or not self.get_mgr():
            return True
        if self._holds(project_id):
            return False
        since = max(raised_at, self._told_all.get(project_id, 0), self._awake_since)
        waited = (self.clock() - since) / 60 / self._answer_timeout_min(project_id)
        if waited >= (LONGEST_WAIT if self.get_mgr().lead_runs(project_id) else 1):
            return True  # with no lead: one timeout from the last time a start was asked for
        return (self._reminders(project_id, approval_id, raised_at) >= REMINDERS
                and self._idle(project_id) and self._quiet_long_enough(project_id))

    def _tell_lead_gone(self, project_id: str, approval_id: str) -> None:
        """Once, at the limit: the running lead learns that the approval is the person's now."""
        if self.get_mgr() and self.get_mgr().lead_runs(project_id) and self._autonomous(project_id):
            self._pending[project_id].append(f"{approval_id} waits for the person now: you did not decide it in time. "
                                             "Go on with the rest.")
            t = self._senders.get(project_id)
            if not t or t.done():
                self._senders[project_id] = asyncio.create_task(self._deliver(project_id))

    def escalate_unanswered(self, gates: bool = True) -> list[str]:
        """Give every approval the lead has not decided within its project's timeout to the human, once it was
        reminded. Returns the ids. `gates=False`: questions only.

        The question keeps its number and its text and stays `open`: only the mode changes, so the crew is not asked
        twice and a late lead answer is refused with the reason. Called at start-up and once per tick."""
        done: list[str] = []
        for project_id, waiting in self._unanswered(flow_gates=gates).items():
            minutes = self._answer_timeout_min(project_id)
            reason = f"the lead did not answer in {minutes} min"
            for approval_id, raised_at in waiting:
                if self.clock() - max(raised_at, self._awake_since) < minutes * 60 or not self._may_give_up(project_id, approval_id, raised_at):
                    continue  # the lead may still answer
                if self._escalate_one(project_id, approval_id, reason):
                    done.append(approval_id)
                    with contextlib.suppress(RuntimeError):  # no event loop: called outside the server
                        self._tell_lead_gone(project_id, approval_id)
        return done

    def escalate_run_ended(self, project_id: str | None = None, *, stopped: bool = False,
                           dropped: bool = False) -> list[str]:
        """Give the human every question the lead held when its last run ended. Returns the ids.

        Call only when the project has no lead run. A question that became the lead's after that run ended, or in a
        project that never had one, stays: the timeout covers it. `dropped`: the queued lead is gone (Kill the amps or
        a server restart), so every question it would have answered goes, whenever it came. `stopped`: a human ended
        the lead, so the messages still waiting for it are dropped and start no other one."""
        if stopped and project_id:
            self._pending.pop(project_id, None)
        done: list[str] = []
        for pid, waiting in self._unanswered().items():
            if project_id not in (None, pid):
                continue
            ended = float("inf") if dropped else self._lead_ended_at(pid)
            if ended is None:
                continue
            for approval_id, raised_at in waiting:
                if raised_at <= ended and self._escalate_one(pid, approval_id, RUN_ENDED_REASON):
                    done.append(approval_id)
        return done

    def _lead_ended_at(self, project_id: str) -> float | None:
        conn = db.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT MAX(r.ended_at) FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                " JOIN project p ON p.id = r.project_id WHERE r.project_id = ? AND a.role_id = p.lead_role",
                (project_id,)).fetchone()
        finally:
            conn.close()
        try:
            return datetime.fromisoformat(row[0]).timestamp()
        except (TypeError, ValueError):  # never ran, or a time that cannot be read: the timeout covers the project
            return None

    def _unanswered(self, flow_gates: bool = False) -> dict[str, list[tuple[str, float]]]:
        """The open questions that wait for the lead, per project: (id, when its wait started). Rows are read again on
        every scan, never cached: an answer or an autonomy flip changes them between two scans. The wait starts when the
        question became the lead's, not when it was asked: a question that waited in the human inbox gets the project's
        whole timeout from the flip. A row whose time cannot be read is left alone: moshpit does not guess how long a
        question has waited. `flow_gates` adds every other approval the lead of an autonomous project holds: only the
        timeout takes those from it, so a restart wakes it instead. Phase gates are among them only with the autonomous
        flow switched on."""
        conn = db.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT a.project_id, a.id, a.lead_at, a.created_at FROM approval a JOIN project p ON p.id ="
                " a.project_id WHERE a.status = 'open' AND a.mode = 'lead' AND (a.gate IN ('stuck', 'question', 'proposal') OR"
                " (? AND p.autonomy = 'autonomous' AND (a.gate != 'phase' OR ?)"
                " AND NOT (a.gate = 'risky' AND EXISTS (SELECT 1 FROM run r WHERE r.project_id = a.project_id AND"
                " r.id = a.run_id AND r.ended_at IS NOT NULL))))",
                (flow_gates, autopilot.AUTOPILOT)).fetchall()
        finally:
            conn.close()
        waiting: dict[str, list[tuple[str, float]]] = {}
        for r in rows:
            try:  # the stamp of the flip, or the day it was raised for the lead
                raised = datetime.fromisoformat(r["lead_at"] or r["created_at"]).timestamp()
            except (TypeError, ValueError):
                continue
            waiting.setdefault(r["project_id"], []).append((r["id"], raised))
        return waiting

    def _escalate_one(self, project_id: str, approval_id: str, reason: str) -> bool:
        conn = db.connect(self.db_path)
        try:
            with contextlib.suppress(Exception):  # one bad row must not stop the scan
                return bool(approvals.escalate_unanswered(conn, self.bus, project_id, approval_id, reason))
        finally:
            conn.close()
        return False

    def _answer_timeout_min(self, project_id: str) -> int:
        """How long the lead may leave a question before it goes to the human: the project's `lead.answer_timeout_min`
        in .moshpit/project.yaml, or the default when the definition cannot be read or does not validate."""
        conn = db.connect(self.db_path)
        try:
            row = conn.execute("SELECT repo_path FROM project WHERE id = ?", (project_id,)).fetchone()
        finally:
            conn.close()
        try:
            minutes = load_definition(row["repo_path"]).project.lead.answer_timeout_min
        except Exception as e:  # no such project, no readable definition, or a value that does not validate
            return self._timeout_default(project_id, e)
        self._timeout_audited.pop(project_id, None)
        return minutes

    def _timeout_default(self, project_id: str, exc: Exception) -> int:
        """The default timeout, audited once per project and per error type. The error type only: the message of a
        load error carries the file path and its content, and neither belongs in the audit."""
        kind = type(exc).__name__
        if kind in self._timeout_audited.setdefault(project_id, set()):
            return DEFAULT_ANSWER_TIMEOUT_MIN
        self._timeout_audited[project_id].add(kind)
        conn = db.connect(self.db_path)
        try:
            audit.record(conn, project_id, "defaulted lead answer timeout", "project", project_id,
                         {"outcome": "invalid_config", "error": kind, "minutes": DEFAULT_ANSWER_TIMEOUT_MIN},
                         actor_type="moshpit", actor_id="moshpit")
            conn.commit()
        finally:
            conn.close()
        return DEFAULT_ANSWER_TIMEOUT_MIN

    # daily handoff ---------------------------------------------------------------------------

    def ticked(self) -> None:
        """One round of the ticker. When clearly more than a tick has passed since the last one, the server did not run
        (the computer slept): the lead had no time to decide, so its time starts again now."""
        now = self.clock()
        if self._last_tick is not None and server_gap(self._last_tick, now, self.tick_s):
            self._awake_since = now
        self._last_tick = now

    async def _ticker(self) -> None:
        while True:
            self._last_tick = self.clock()  # only the sleep is measured: a slow round is not a gap
            await self._sleep(self.tick_s)
            self.ticked()  # first: nothing below judges a wait by time the server did not run
            with contextlib.suppress(Exception):
                await self.remind()
            with contextlib.suppress(Exception):
                self.escalate_unanswered()
            with contextlib.suppress(Exception):
                await self.tick()

    async def tick(self) -> list[str]:
        """Start a handoff for every live lead session that is older than a day. Returns their run ids."""
        mgr = self.get_mgr()
        for pid, _ in mgr.lead_runs():
            with contextlib.suppress(Exception):
                await self.check_handoff(pid)
        due = []
        conn = db.connect(self.db_path)
        try:
            for pid, run_id in mgr.lead_runs():
                row = conn.execute("SELECT started_at FROM run WHERE project_id = ? AND id = ?",
                                   (pid, run_id)).fetchone()
                if row and self.clock() - datetime.fromisoformat(row["started_at"]).timestamp() >= self.daily_s:
                    due.append((pid, run_id))
        finally:
            conn.close()
        for pid, run_id in due:
            with contextlib.suppress(RunError):
                await mgr.request_handoff(pid, run_id)
        return [r for _, r in due]
