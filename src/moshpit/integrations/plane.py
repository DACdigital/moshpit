"""One-way sync from moshpit to Plane, through the user's own "plane" MCP server.

moshpit's sync process (never an agent) starts the stdio server named in ~/.claude.json at sync time and
calls its tools with the mcp client library. The server's env values (the Plane token) are read at launch
and handed to the child process only. They are never copied, logged or audited.

Every call goes through PlaneApi.call: an allow list of tool and action pairs, and a project_id that must
equal the configured one. Anything else raises PlaneScopeError and is audited "plane write refused".
Text that comes back from Plane is data. It is never used as an instruction."""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
from pathlib import Path

from moshpit import audit, db, neutral, unsigned
from moshpit.flow import plan
from moshpit.integrations import config
from moshpit.safe_read import read_text_safe

log = logging.getLogger("moshpit.plane")

DEFAULT_MCP_CONFIG = "~/.claude.json"
EXTERNAL_SOURCE = "moshpit"
MILESTONE_RE = re.compile(r"^M\d+$")
ADOPT_RE = re.compile(r"^\s*(M\d+|R-\d+|T-\d+)\b")
ALLOWED = {
    "state": {"list"},
    "module": {"list", "create", "update", "manage_workitems"},
    "workitem": {"list", "create", "update", "manage_label"},
}
READ_ONLY = {"list"}

# moshpit status -> Plane state name, and the Plane groups to fall back on when the name is missing
TASK_STATE = {"backlog": "Todo", "spec": "Todo", "ready": "Todo", "building": "In Progress", "review": "In Review",
              "done": "Done", "cancelled": "Cancelled", "stuck": "In Progress"}
ITEM_STATE = {"backlog": "Todo", "spec": "Todo", "building": "In Progress", "done": "Done"}
GROUPS = {"Todo": ("unstarted", "backlog"), "In Progress": ("started",), "In Review": ("started",),
          "Done": ("completed",), "Cancelled": ("cancelled",)}
MILESTONE_STATE = {"done": "Done", "active": "In Progress", "planned": "Todo"}
MODULE_STATUS = {"done": "completed", "active": "in-progress", "planned": "planned"}


class PlaneScopeError(Exception):
    """A call outside the allow list or outside the configured project."""


class PlaneError(Exception):
    pass


class NoPlaneServer(Exception):
    """No "plane" server in the MCP config, or it cannot be launched. `shown` is what the status and the audit say."""

    def __init__(self, message: str, shown: str = "no plane MCP server"):
        super().__init__(message)
        self.shown = shown


def check_call(project_id: str, tool: str, args: dict) -> None:
    """The one gate for every call: allowed tool and action, and project_id equal to the configured one."""
    action = args.get("action")
    if action not in ALLOWED.get(tool, ()):
        raise PlaneScopeError(f"{tool}.{action} is not allowed")
    if not args.get("project_id"):
        raise PlaneScopeError(f"{tool}.{action} has no project_id")
    if args["project_id"] != project_id:
        raise PlaneScopeError(f"{tool}.{action} is for another project")


class PlaneApi:
    def __init__(self, session, project_id: str, record):
        """session: has `async call_tool(name, args)` that returns the parsed result. record(action, detail)
        writes one audit entry."""
        self.session, self.project_id, self.record = session, project_id, record

    async def call(self, tool: str, args: dict, local_id: str | None = None):
        try:
            check_call(self.project_id, tool, args)
        except PlaneScopeError as e:
            self.record("plane write refused", {"tool": tool, "action": args.get("action"), "local_id": local_id,
                                                "reason": str(e)})
            raise
        data = await self.session.call_tool(tool, args)
        if args["action"] not in READ_ONLY:
            pid = data.get("id") if isinstance(data, dict) else None
            plane_id = pid if isinstance(pid, str) else args.get("workitem_id") or args.get("module_id")
            self.record("plane write", {"tool": tool, "action": args["action"], "plane_id": plane_id,
                                        "local_id": local_id})
        return data


def _items(data) -> list[dict]:
    while isinstance(data, dict) and "result" in data:  # the plane MCP server wraps lists in {"result": {...}}
        data = data["result"]
    if isinstance(data, dict):
        data = data.get("results") or data.get("items") or data.get("data") or []
    return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []


def _id(data) -> str:
    v = data.get("id") if isinstance(data, dict) else None
    if not isinstance(v, str) or not v:
        raise PlaneError("Plane gave no id for the new object")
    return v


class States:
    def __init__(self, rows: list[dict]):
        self.rows = rows

    def resolve(self, name: str) -> str:
        """State id by name (any case); else by group; In Review falls back to In Progress."""
        for r in self.rows:
            if str(r.get("name", "")).lower() == name.lower() and r.get("id"):
                return r["id"]
        for g in GROUPS.get(name, ()):
            for r in self.rows:
                if r.get("group") == g and r.get("id"):
                    return r["id"]
        raise PlaneError(f"no Plane state for '{name}'")


class DryApi(PlaneApi):
    """Reads go to Plane; writes are only recorded (show the plan before the first real sync)."""

    def __init__(self, session, project_id: str, record):
        super().__init__(session, project_id, record)
        self.planned: list[dict] = []

    async def call(self, tool: str, args: dict, local_id: str | None = None):
        if args.get("action") in READ_ONLY:
            return await super().call(tool, args, local_id)
        check_call(self.project_id, tool, args)
        self.planned.append({"tool": tool, "local_id": local_id,
                             **{k: v for k, v in args.items() if k not in ("project_id", "description_stripped")}})
        return {"id": f"dry:{local_id}"}


# the real session ---------------------------------------------------------------------------------

def load_server(config_path: str | Path, name: str) -> dict:
    try:
        doc = json.loads(read_text_safe(Path(config_path).expanduser(), follow_symlinks=True))  # the operator's own file
    except (OSError, ValueError):
        raise NoPlaneServer("MCP config not readable") from None
    servers = doc.get("mcpServers") if isinstance(doc, dict) else None
    srv = servers.get(name) if isinstance(servers, dict) else None
    if not isinstance(srv, dict) or not isinstance(srv.get("command"), str) or not srv["command"]:
        raise NoPlaneServer(f"no '{name}' server in the MCP config")
    return srv


class _McpSession:
    def __init__(self, session, secrets: list[str]):
        self._s, self._secrets = session, secrets

    def _clean(self, text: str) -> str:
        for s in self._secrets:
            text = text.replace(s, "***")
        return text[:200]

    async def call_tool(self, name: str, args: dict):
        res = await self._s.call_tool(name, args)
        text = " ".join(getattr(b, "text", "") or "" for b in res.content)
        if getattr(res, "is_error", False):
            raise PlaneError(self._clean(text))
        if getattr(res, "structured_content", None) is not None:
            return res.structured_content
        try:
            return json.loads(text)
        except ValueError:
            return text


@contextlib.asynccontextmanager
async def stdio_session(cfg: dict):
    """Launch the configured stdio MCP server and give a session. Raises NoPlaneServer if that fails."""
    from mcp.client import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    srv = load_server(cfg.get("mcp_config") or DEFAULT_MCP_CONFIG, cfg.get("server") or "plane")
    env = {str(k): str(v) for k, v in (srv.get("env") or {}).items()}
    try:
        here = neutral.folder()
    except neutral.Refused as e:
        raise NoPlaneServer(e.reason, shown=e.reason) from None
    params = StdioServerParameters(command=srv["command"], args=[str(a) for a in srv.get("args") or []],
                                   env=env or None, cwd=here)
    secrets = [v for v in env.values() if len(v) >= 4]
    with open(os.devnull, "w") as errlog:
        async with contextlib.AsyncExitStack() as stack:
            try:
                read, write = await stack.enter_async_context(stdio_client(params, errlog=errlog))
                sess = await stack.enter_async_context(ClientSession(read, write))
                await asyncio.wait_for(sess.initialize(), 60)
            except Exception as e:  # the type only: a message could carry env values
                raise NoPlaneServer(type(e).__name__) from None
            yield _McpSession(sess, secrets)


def _has(e: BaseException, cls) -> bool:
    if isinstance(e, cls):
        return True
    return isinstance(e, BaseExceptionGroup) and any(_has(x, cls) for x in e.exceptions)


def _first(e: BaseException, cls):
    """The first exception of a class inside nested exception groups (the MCP client wraps errors in them)."""
    if isinstance(e, cls):
        return e
    if isinstance(e, BaseExceptionGroup):
        for x in e.exceptions:
            if (f := _first(x, cls)) is not None:
                return f
    return None


def _fp(*parts) -> str:
    return hashlib.sha1(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]


# the sync ---------------------------------------------------------------------------------------

class PlaneSync:
    def __init__(self, db_path: Path | str, bus, *, session_factory=None, sleep=asyncio.sleep,
                 backoff: tuple[float, ...] = (1, 4, 16), debounce_s: float = 1.0):
        self.db_path, self.bus = Path(db_path), bus
        self.factory = session_factory or stdio_session
        self.sleep, self.backoff, self.debounce_s = sleep, backoff, debounce_s
        self.rate_limit_s = 65.0
        self.status: dict[str, str] = {}  # project -> "ok", "off", "disabled: ...", "failed"
        self._disabled: set[str] = set()
        self._config_audited: dict[str, str] = {}  # project -> the config error last audited
        self._states: dict[str, States] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._dirty: dict[str, set[str]] = {}
        self._timers: dict[tuple[str, str], asyncio.Task] = {}
        self._q = None
        self._task: asyncio.Task | None = None
        self._data_dir: Path | None = None  # a dry-run twin points this at the live data dir

    @property
    def data_dir(self) -> Path:
        return self._data_dir or self.db_path.parent

    def _cfg(self, pid: str) -> dict | None:
        cfg = config.section(self.data_dir, pid, "plane")
        return cfg if cfg and cfg.get("project_id") else None

    def _audit(self, pid: str, action: str, detail: dict, object_id: str = "-") -> None:
        conn = db.connect(self.db_path)
        try:
            audit.record(conn, pid, action, "plane", str(detail.get("local_id") or object_id), detail,
                         actor_type="moshpit", actor_id="moshpit")
            conn.commit()
        finally:
            conn.close()

    # bus listener -----------------------------------------------------------------------------

    async def start(self) -> None:
        self._q = self.bus.subscribe()
        self._task = asyncio.create_task(self._loop(self._q))

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        for t in self._timers.values():
            t.cancel()
        self._timers.clear()
        if self._q:
            self.bus.unsubscribe(self._q)
        self._task = self._q = None

    async def _loop(self, q) -> None:
        while True:
            ev = await q.get()
            pid, kind = ev.get("project_id"), ev.get("kind")
            if not pid or kind not in ("task", "plan"):
                continue
            with contextlib.suppress(Exception):
                try:
                    on = bool(self._cfg(pid))
                except config.ConfigError:
                    on = True  # the sync itself audits the unreadable file
                if on:
                    self.schedule(pid, ev.get("task_id") or "plan")

    def schedule(self, pid: str, key: str) -> None:
        """Run a sync after `debounce_s` of quiet for this task (or for the plan). Never blocks the caller."""
        self._dirty.setdefault(pid, set()).add(key)
        old = self._timers.get((pid, key))
        if old and not old.done():
            old.cancel()
        self._timers[(pid, key)] = asyncio.create_task(self._fire(pid, key))

    async def _fire(self, pid: str, key: str) -> None:
        await self.sleep(self.debounce_s)
        async with self._locks.setdefault(pid, asyncio.Lock()):
            if key not in self._dirty.get(pid, set()):
                return  # an earlier sync already covered it
            self._dirty[pid].clear()
            with contextlib.suppress(Exception):
                await self.sync_project(pid)

    # one sync with retries ---------------------------------------------------------------------

    def _disable(self, pid: str, why: str) -> None:
        self.status[pid] = f"disabled: {why}"
        if pid not in self._disabled:
            self._disabled.add(pid)
            log.warning("plane sync disabled: %s", why)
            self._audit(pid, "plane sync disabled", {"reason": why})

    def _config_failed(self, pid: str, e: Exception) -> dict:
        self.status[pid] = "failed"
        log.warning("plane sync failed: %s", e)
        if self._config_audited.get(pid) != str(e):  # once per distinct message, not once per event
            self._config_audited[pid] = str(e)
            self._audit(pid, "plane sync failed", {"error": str(e)[:200], "attempts": 0})
        return {"status": "failed", "error": str(e)[:200]}

    async def sync_project(self, pid: str) -> dict:
        """Create or update the Plane objects of the project. Idempotent. Failures are retried with backoff
        and end in an audit entry, never in an exception."""
        with contextlib.closing(db.connect(self.db_path)) as conn:
            if unsigned.waits(conn, pid):
                return {"status": "off"}
        try:
            cfg = self._cfg(pid)
        except config.ConfigError as e:
            return self._config_failed(pid, e)
        self._config_audited.pop(pid, None)  # the config reads again: the next outage is audited afresh
        if not cfg:
            self.status[pid] = "off"
            return {"status": "off"}
        last = "error"
        for attempt in range(len(self.backoff) + 1):
            try:
                async with self.factory(cfg) as session:
                    api = PlaneApi(session, str(cfg["project_id"]), lambda a, d: self._audit(pid, a, d))
                    writes = await self._sync(api, pid, cfg)
                self.status[pid] = "ok"
                return {"status": "ok", "writes": writes}
            except NoPlaneServer as e:
                self._disable(pid, e.shown)
                return {"status": "disabled"}
            except BaseException as e:
                if isinstance(e, (asyncio.CancelledError, KeyboardInterrupt)):
                    raise
                if _has(e, PlaneScopeError):
                    self.status[pid] = "refused"
                    return {"status": "refused"}
                pe = _first(e, PlaneError)
                last = str(pe)[:200] if pe is not None else type(e).__name__
                if attempt < len(self.backoff):
                    # Plane's rate limit lasts about a minute; the short backoff would only hit it again
                    wait = max(self.backoff[attempt], self.rate_limit_s) if "HTTP 429" in last else self.backoff[attempt]
                    await self.sleep(wait)
        self.status[pid] = "failed"
        self._audit(pid, "plane sync failed", {"error": last, "attempts": len(self.backoff) + 1})
        return {"status": "failed", "error": last}

    async def dry_run(self, pid: str, cfg: dict | None = None) -> dict:
        """What a sync would write, without writing: runs on a copy of the database with writes recorded."""
        import tempfile
        try:
            cfg = cfg or self._cfg(pid)  # a cfg can be given to plan a sync that is still off
        except config.ConfigError as e:
            return self._config_failed(pid, e)
        if not cfg:
            return {"status": "off"}
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "dry.db"
            src = db.connect(self.db_path)
            try:
                dst = sqlite3.connect(copy)
                src.backup(dst)
                dst.close()
            finally:
                src.close()
            pre = db.connect(copy)
            before = {r["local_id"] for r in pre.execute("SELECT local_id FROM plane_link WHERE project_id = ?", (pid,))}
            pre.close()
            twin = PlaneSync(copy, None, session_factory=self.factory)
            twin._data_dir = self.data_dir
            async with self.factory(cfg) as session:
                api = DryApi(session, str(cfg["project_id"]), lambda a, d: None)
                states = {r["id"]: r.get("name") for r in _items(await api.call("state", {"action": "list",
                                                                                         "project_id": api.project_id}))}
                await twin._sync(api, pid, dict(cfg))
            c = db.connect(copy)
            try:
                links = {r["plane_id"]: r["local_id"] for r in c.execute(
                    "SELECT plane_id, local_id FROM plane_link WHERE project_id = ?", (pid,))}
                adopted = [r["local_id"] for r in c.execute(
                    "SELECT local_id FROM plane_link WHERE project_id = ? AND plane_id NOT LIKE 'dry:%'", (pid,))]
            finally:
                c.close()
        out = []
        for w in api.planned:
            row = {"op": w["action"], "local_id": w["local_id"], "tool": w["tool"]}
            if w.get("name"):
                row["name"] = w["name"]
            if w.get("state"):
                row["state"] = states.get(w["state"], w["state"])
            if w.get("parent"):
                row["parent"] = links.get(w["parent"], w["parent"]).replace("dry:", "")
            out.append(row)
        return {"status": "dry-run", "adopted": [a for a in adopted if a not in before], "writes": out}

    async def _sync(self, api: PlaneApi, pid: str, cfg: dict) -> int:
        P = api.project_id
        states = self._states.get(pid)
        if states is None:
            rows = _items(await api.call("state", {"action": "list", "project_id": P}))
            if not rows:  # never guess a state from ids
                raise PlaneError("Plane returned no states for the project")
            states = self._states[pid] = States(rows)
        conn = db.connect(self.db_path)
        writes = 0
        try:
            road = plan.get_roadmap(conn, pid)
            specs = {r["item_id"]: r["body"] for r in conn.execute("SELECT item_id, body FROM spec WHERE project_id = ?", (pid,))}
            plane_item: dict[str, str] = {}
            mode = await self._adopt(conn, api, pid, cfg)
            for m in road["milestones"]:
                if "goal" in m and not m["items"]:  # kept for later by a person: not work yet, and it may be removed
                    continue
                module_id = None
                if mode == "parent_item":  # the milestone is a parent work item; its items sit under it
                    mid, mnew = await self._upsert(conn, api, pid, "item", m["id"], f"{m['id']} {m['name']}", "",
                                                   states.resolve(MILESTONE_STATE.get(m["status"], "Todo")), None)
                    writes += bool(mnew is not None)
                    for it in m["items"]:
                        iid, new = await self._upsert(conn, api, pid, "item", it["id"], f"{it['id']} {it['title']}",
                                                      (specs.get(it["id"]) or "")[:3000],
                                                      states.resolve(ITEM_STATE.get(it["status"], "Todo")), mid)
                        writes += bool(new is not None)
                        writes += await self._tasks(conn, api, pid, cfg, it, iid, states)
                    continue
                link = self._link(conn, pid, "module", m["id"])
                fp = _fp(m["name"], m["status"])
                args = {"project_id": P, "name": m["name"], "description": f"moshpit milestone {m['id']}",
                        "status": MODULE_STATUS.get(m["status"], "planned")}
                if not link:
                    module_id = _id(await api.call("module", {"action": "create", **args}, m["id"]))
                    self._set_link(conn, pid, "module", m["id"], module_id, fp)
                    writes += 1
                else:
                    module_id = link["plane_id"]
                    if link["fingerprint"] != fp:
                        await api.call("module", {"action": "update", "module_id": module_id, **args}, m["id"])
                        self._set_link(conn, pid, "module", m["id"], module_id, fp)
                        writes += 1
                for it in m["items"]:
                    iid, new = await self._upsert(conn, api, pid, "item", it["id"], it["title"],
                                                  (specs.get(it["id"]) or "")[:3000],
                                                  states.resolve(ITEM_STATE.get(it["status"], "Todo")), None)
                    plane_item[it["id"]] = iid
                    writes += bool(new is not None)
                    if new is True:  # first time: put the work item into its module
                        await api.call("module", {"action": "manage_workitems", "project_id": P, "module_id": module_id,
                                                  "add_ids": iid}, it["id"])
                    writes += await self._tasks(conn, api, pid, cfg, it, iid, states)
        finally:
            conn.close()
        return writes

    async def _tasks(self, conn, api, pid, cfg, it, iid, states) -> int:
        writes, P = 0, api.project_id
        for t in it["tasks"]:
            if t["status"] == "cancelled" and not self._link(conn, pid, "task", t["id"]):
                continue  # a task cancelled before it was ever in Plane is not created there
            name = TASK_STATE.get(t["status"], "Todo")
            title = f"{t['id']} {t['title']}" if cfg.get("milestones") == "parent_item" else t["title"]
            tid, tnew = await self._upsert(conn, api, pid, "task", t["id"], title, "",
                                           states.resolve(name), iid, extra=t["status"] == "stuck")
            writes += bool(tnew is not None)
            label = cfg.get("stuck_label_id")
            if tnew is not None and t["status"] == "stuck" and label:
                await api.call("workitem", {"action": "manage_label", "project_id": P, "workitem_id": tid,
                                            "add_label_id": str(label)}, t["id"])
        return writes

    async def _adopt(self, conn, api, pid: str, cfg: dict) -> str:
        """First sync into a Plane project that already has work items: link them instead of creating copies.
        Match by external_id (moshpit:<pid>:<id>), then by a leading M<n>, R-<n> or T-<n> in the name.
        The links get an empty fingerprint, so the sync then updates their name, state and parent. Returns the
        milestone mode: the configured one, else parent_item if the project already has M<n> parent items, else module."""
        mode = cfg.get("milestones")
        links = [r["local_id"] for r in conn.execute("SELECT local_id FROM plane_link WHERE project_id = ? AND kind = 'item'",
                                                      (pid,))]
        if links or conn.execute("SELECT 1 FROM plane_link WHERE project_id = ? LIMIT 1", (pid,)).fetchone():
            # already synced: a linked M<n> item means milestones are parent items (the mode is not stored)
            mode = mode or ("parent_item" if any(MILESTONE_RE.match(x) for x in links) else "module")
            cfg["milestones"] = mode
            return mode
        raw = await api.call("workitem", {"action": "list", "project_id": api.project_id})
        page = raw.get("result", raw) if isinstance(raw, dict) else {}
        if isinstance(page, dict) and page.get("next_page_results"):
            raise PlaneError("Plane has more work items than one page; adoption needs the full list")
        rows = _items(raw)
        if not rows:
            return mode or "module"
        kinds = {"M": "item", "R": "item", "T": "task"}  # a milestone parent item is an "item" row (M ids never clash with R ids)
        adopted = []
        for w in rows:
            ext = str(w.get("external_id") or "")
            local = ext.split(":", 1)[1] if w.get("external_source") == EXTERNAL_SOURCE and ext.startswith(pid + ":") else None
            if not local:
                m = ADOPT_RE.match(str(w.get("name") or ""))
                local = m.group(1) if m else None
            if not local or not w.get("id"):
                continue
            kind = kinds.get(local[0])
            if not kind:
                continue
            if not self._link(conn, pid, kind, local):
                self._set_link(conn, pid, kind, local, w["id"], "")
                adopted.append(local)
        if mode is None:
            mode = "parent_item" if any(a.startswith("M") for a in adopted) else "module"
        cfg["milestones"] = mode
        self._audit(pid, "plane adopted", {"items": adopted, "unmatched": len(rows) - len(adopted), "milestones": mode})
        return mode

    async def _upsert(self, conn, api, pid, kind, local_id, title, body, state_id, parent, extra=False):
        """Create or update one work item. Returns (plane id, True if created / False if updated / None if unchanged)."""
        P = api.project_id
        fp = _fp(title, body, state_id, parent, extra)
        link = self._link(conn, pid, kind, local_id)
        args = {"project_id": P, "name": title, "state": state_id}
        if body:
            args["description_stripped"] = body
        if link and link["fingerprint"] == fp:
            return link["plane_id"], None
        if parent:
            args["parent"] = parent
        if link:
            await api.call("workitem", {"action": "update", "workitem_id": link["plane_id"], **args}, local_id)
            self._set_link(conn, pid, kind, local_id, link["plane_id"], fp)
            return link["plane_id"], False
        create = {"action": "create", **args, "external_source": EXTERNAL_SOURCE, "external_id": f"{pid}:{local_id}"}
        plane_id = _id(await api.call("workitem", create, local_id))
        self._set_link(conn, pid, kind, local_id, plane_id, fp)
        return plane_id, True

    @staticmethod
    def _link(conn: sqlite3.Connection, pid: str, kind: str, local_id: str):
        return conn.execute("SELECT plane_id, fingerprint FROM plane_link WHERE project_id = ? AND kind = ? AND"
                            " local_id = ?", (pid, kind, local_id)).fetchone()

    @staticmethod
    def _set_link(conn, pid, kind, local_id, plane_id, fp) -> None:
        conn.execute("INSERT INTO plane_link (project_id, kind, local_id, plane_id, fingerprint, updated_at)"
                     " VALUES (?,?,?,?,?,?) ON CONFLICT(project_id, kind, local_id) DO UPDATE SET"
                     " plane_id = excluded.plane_id, fingerprint = excluded.fingerprint, updated_at = excluded.updated_at",
                     (pid, kind, local_id, plane_id, fp, db.now()))
        conn.commit()
