"""Shared setup for run manager tests: project in a temp DB, fake SDK, fake gate."""

import asyncio

from moshpit import db
from moshpit.events import EventBus
from moshpit.runs import manager as manager_mod
from moshpit.runs.manager import RunManager
from moshpit.sync import sync_project
from moshpit.template import write_template
from moshpit.workers.base import AuthStatus, Decision
from moshpit.workers.claude import ClaudeAdapter
from tests.fakes import FakeSDK
from tests.task_helpers import create_task
from tests.waiting import until_async


class FakeGate:
    """Records gate requests. `decisions` maps gate point to a Decision or a callable."""

    def __init__(self, decisions=None):
        self.decisions = decisions or {}
        self.calls: list[tuple] = []
        self.hold: asyncio.Event | None = None
        self.decided: list[tuple] = []
        self.escalated: list[tuple] = []

    async def request_decision(self, gate_point, role, action, context) -> Decision:
        self.calls.append((gate_point, role, action, context))
        if self.hold:
            await self.hold.wait()
        d = self.decisions.get(gate_point, Decision(True))
        return d(action, context) if callable(d) else d

    async def decide(self, approval_id, decision, reason, decided_by, *, project_id, inside_scope=None,
                     to_person=False, seen=None, until=None) -> dict:
        self.decided.append((approval_id, decision, reason, decided_by))
        return {"id": approval_id, "status": "approved"}

    async def answer(self, approval_id, answer, reason, decided_by, *, project_id) -> dict:
        return {"id": approval_id, "status": "answered"}

    async def escalate(self, approval_id, reason, decided_by, *, project_id, plain=None) -> dict:
        self.escalated.append((approval_id, reason, decided_by, plain))
        return {"id": approval_id, "mode": "human"}


class OkAdapter(ClaudeAdapter):
    max_scratch_bytes = 4096  # pytest's temporary folders are long, and no real CLI runs here

    async def check(self, seat):
        return AuthStatus(True, "claude.ai")


class Env:
    def __init__(self, tmp_path, repo, monkeypatch, **mgr_kw):
        self.db_path = tmp_path / "db" / "run.db"
        db.init_db(self.db_path)
        write_template(repo, "Demo", "demo")
        self.conn = db.connect(self.db_path)
        sync_project(self.conn, repo)
        self.repo = repo
        self.bus = EventBus()
        self.sdk = FakeSDK()
        self.gate = FakeGate()
        self.tools: dict[str, object] = {}
        self.sleeps: list[float] = []
        self.now = 1_000_000.0

        async def fake_sleep(s):
            self.sleeps.append(s)
            await asyncio.sleep(0)

        def build_server(tools, lead=False, role_id=None):
            self.tools[tools.lv.run_id] = tools
            return {"type": "sdk", "name": "moshpit", "tools": tools, "lead": lead}

        monkeypatch.setattr(manager_mod, "build_server", build_server)
        self.mgr = RunManager(self.db_path, self.bus, OkAdapter(self.sdk), self.gate, tmp_path / "data",
                              sleep=fake_sleep, clock=lambda: self.now, jitter=lambda a, b: a, **{"idle_nudge": False, **mgr_kw})
        self.mgr.transcripts_root = tmp_path / "transcripts"

    def close(self):
        self.conn.close()

    def task(self, title="Add add()", status="ready", n=None):
        tid = create_task(self.conn, "demo", title, actor_id="t")
        self.conn.execute("UPDATE task SET status = ?, description = 'tiny' WHERE project_id='demo' AND id=?",
                          (status, tid))
        self.conn.commit()
        return tid

    def q(self, sql, *args):
        return [dict(r) for r in self.conn.execute(sql, args)]

    def run(self, rid):
        return self.q("SELECT * FROM run WHERE project_id='demo' AND id=?", rid)[0]

    def agent(self, aid):
        return self.q("SELECT * FROM agent WHERE project_id='demo' AND id=?", aid)[0]

    def events(self, rid, kind=None):
        rows = self.q("SELECT kind, payload FROM run_event WHERE project_id='demo' AND run_id=? ORDER BY seq", rid)
        import json
        return [{"kind": r["kind"], **json.loads(r["payload"])} for r in rows if kind in (None, r["kind"])]

    def client(self, i=-1):
        return self.sdk.clients[i]

    async def settle(self, n=30):
        for _ in range(n):
            await asyncio.sleep(0)

    async def until(self, cond, timeout=None, what="condition"):
        return await until_async(cond, what, timeout)
