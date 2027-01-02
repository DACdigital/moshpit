"""The control MCP server: other agents (Claude Code sessions, an orchestrator) drive moshpit through it.

It is separate from the worker MCP in workers/mcp.py, which a run gets inside its own session.

- Streamable HTTP at `/mcp` on the moshpit app. Local only, because the server binds 127.0.0.1.
- A bearer token is needed on every request: `MOSHPIT_MCP_TOKEN`, else the file `mcp.token` next to the
  database (32 random bytes as hex, mode 600, made on first start).
- The caller names itself with the `X-Moshpit-Caller` header (free text, 80 characters at most, default `mcp`).
  Audit events of its changes have actor_type `mcp` and that name as actor_id.
- Tools call the same functions as the REST routes. A tool that changes something writes one extra audit event
  (`mcp <tool>`, with the arguments, long text cut). Read tools write nothing.
- Deciding approvals is off by default. A human turns on `mcp_can_decide` for a project through REST or the UI;
  there is no tool for that. `draft_answer` always works: it only leaves a suggestion on the approval.
"""

import contextlib
import functools
import logging
import os
import re
import secrets
import stat
from pathlib import Path
from typing import Any

import anyio
from fastapi import FastAPI
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from starlette.responses import JSONResponse
from starlette.routing import Route

from moshpit import audit, db, unsigned
from moshpit.api import (ApiError, CreateProject, WizardSource, create_project_from, list_project_rows,
                         overview_data, project_detail)
from moshpit.digest import signing_print
from moshpit.flow import discovery, next_action, plan, po
from moshpit.gates import approvals
from moshpit.gates.routes import check_covers
from moshpit.gates.errors import GateError, StepFailed
from moshpit.privacy import agent_text
from moshpit.runs.manager import RunError
from moshpit.runs.routes import list_runs_data
from moshpit.safe_read import ReadError, read_text_safe

log = logging.getLogger(__name__)

DEFAULT_CALLER = "mcp"
MAX_CALLER = 80
MAX_AUDIT_TEXT = 300
TOKEN_ENV = "MOSHPIT_MCP_TOKEN"
# the tools that also act on a project that nobody signed: they read, or end a run; any other tool is refused there
OPEN_UNSIGNED = frozenset({"get_project", "discovery_chat", "brief", "roadmap", "inbox", "decisions", "proposals",
                           "list_approvals", "get_approval", "status", "queue", "list_runs", "run_log", "stop_run"})


# token -----------------------------------------------------------------------------------------

def load_token(data_dir: Path) -> str:
    """`MOSHPIT_MCP_TOKEN`, else the content of <data dir>/mcp.token (made with mode 600 if missing)."""
    env = os.environ.get(TOKEN_ENV, "").strip()
    if env:
        return env
    f = Path(data_dir) / "mcp.token"
    try:  # ONE try around every OS call below: none can leak a host path or errno text
        if f.is_file():
            token = read_text_safe(f, follow_symlinks=True).strip()  # the operator's own file, may be a link to a secret store
            if token:
                return token
        token = secrets.token_hex(32)
        f.parent.mkdir(parents=True, exist_ok=True)
        try:
            st = os.lstat(f)
        except FileNotFoundError:
            pass  # missing: the create below makes it
        else:
            if not stat.S_ISREG(st.st_mode):
                # a link, FIFO, socket, device or directory: a write through it would land somewhere else,
                # and opening a FIFO would block forever. Refuse; lstat, not is_file, so a dangling link is caught.
                raise RuntimeError(f"mcp.token is not a regular file; remove it or set {TOKEN_ENV}") from None
            with contextlib.suppress(FileNotFoundError):  # a second server may unlink it first: carry on
                os.unlink(f)  # the empty regular file: replace it; the create below never follows or truncates anything
        return _create_token_file(f, token)
    except (OSError, ReadError) as e:  # a RuntimeError (the refusals) is neither and passes through
        log.warning("mcp.token could not be used: %s", e)  # the detail (errno, host path) stays in the log
        raise RuntimeError(f"mcp.token could not be read or written; check the data directory or set {TOKEN_ENV}") from None


def _create_token_file(f: Path, token: str) -> str:
    """Write the token to a private temp file, then os.link it to `f`: the name is taken atomically or not at all.

    If two servers start at once, one link wins and the other reads the winner's token, so both agree."""
    tmp = f.with_name(f".{f.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as out:  # first, so the descriptor is closed even if fchmod fails
            os.fchmod(out.fileno(), 0o600)  # the open mode is cut by the umask; the mode here is exact
            out.write(token + "\n")
        try:
            os.link(tmp, f)  # fails if the name exists, and never follows a link planted there
        except FileExistsError:
            existing = read_text_safe(f, follow_symlinks=False).strip()  # no-follow, regular file, capped; errors go to load_token
            if not existing:  # an empty or blank winner is never a token
                raise RuntimeError(f"mcp.token is empty; remove it or set {TOKEN_ENV}") from None
            return existing
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
    return token


def token_ok(header: str | None, token: str) -> bool:
    """`Authorization: Bearer <token>`, compared in constant time."""
    if not header or not token.strip():  # an empty expected token matches an empty bearer value: never valid
        return False
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return False
    return secrets.compare_digest(value.strip().encode(), token.encode())


class _BearerGuard:
    """ASGI wrapper: 401 unless the request has the token, then the MCP app. Everything a request does is marked as
    the caller's (`audit.outside`): no tool can forget it."""

    def __init__(self, inner, token: str):
        self.inner, self.token = inner, token

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            if not token_ok(headers.get("authorization"), self.token):
                res = JSONResponse({"error": {"code": "UNAUTHORIZED", "message": "a valid bearer token is required"}},
                                   status_code=401, headers={"WWW-Authenticate": "Bearer"})
                return await res(scope, receive, send)
            with audit.outside(caller_name(headers.get("x-moshpit-caller", ""))):
                return await self.inner(scope, receive, send)
        await self.inner(scope, receive, send)


# helpers ---------------------------------------------------------------------------------------

def caller_of(ctx: Context) -> str:
    return caller_name((ctx.headers or {}).get("x-moshpit-caller", ""))


def caller_name(raw: str) -> str:
    name = re.sub(r"[\x00-\x1f\x7f]", " ", raw).strip()[:MAX_CALLER]
    return name or DEFAULT_CALLER


def clip(value: Any, limit: int = MAX_AUDIT_TEXT) -> Any:
    """Arguments for the audit log: long text is cut, lists and dicts are walked."""
    if isinstance(value, str):
        return value if len(value) <= limit else f"{value[:limit]}... ({len(value)} chars)"
    if isinstance(value, dict):
        return {k: clip(v, limit) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clip(v, limit) for v in value]
    return value


def guarded(fn):
    """Show the errors of the services (ApiError, GateError, RunError) to the caller as tool errors."""
    @functools.wraps(fn)
    async def wrapper(*a, **kw):
        try:
            return await fn(*a, **kw)
        except (ApiError, GateError, RunError) as e:
            raise ToolError(f"{e.code}: {agent_text(e.message)}") from None
    return wrapper


def install(app: FastAPI) -> MCPServer:
    """Mount the control MCP at /mcp. Call it before the UI is mounted at /."""
    db_path = app.state.db_path
    token = app.state.mcp_token = load_token(Path(db_path).parent)
    mcp = MCPServer("moshpit-control", instructions=(
        "Control a local moshpit server: projects, Discovery, approvals, runs, audit. Deciding approvals is off "
        "unless a human turned on mcp_can_decide for the project; use draft_answer to leave a suggestion."))

    def conn():
        return contextlib.closing(db.connect(db_path))

    def flow():
        return app.state.flow

    def mgr():
        return app.state.runs

    def record(ctx: Context, tool: str, pid: str | None, **args) -> None:
        """One audit event for a tool call that changed something."""
        with conn() as c:
            audit.record(c, pid, f"mcp {tool}", "mcp_tool", tool, {"tool": tool, "args": clip(args)},
                         actor_type="mcp", actor_id=caller_of(ctx))
            c.commit()

    def need_project(c, pid: str) -> dict:
        return flow().project(c, pid)

    def signed_only(fn):
        if fn.__name__ in OPEN_UNSIGNED:
            return fn

        @functools.wraps(fn)
        async def wrapper(*a, **kw):
            if pid := kw.get("project_id"):
                with conn() as c:
                    unsigned.refuse(c, pid)
            return await fn(*a, **kw)
        return wrapper

    tool = lambda fn: mcp.tool()(guarded(signed_only(fn)))  # noqa: E731

    # projects ---

    @tool
    async def list_projects() -> dict:
        """All projects: id, name, repo path, current phase."""
        with conn() as c:
            return {"items": list_project_rows(c)}

    @tool
    async def get_project(project_id: str) -> dict:
        """One project with its phases, roles, agents, rule sets and gate rules."""
        with conn() as c:
            return project_detail(c, project_id, mgr().data_dir, mgr())

    @tool
    async def create_project(ctx: Context, name: str, repo_path: str, id: str | None = None,
                             create_repo: bool = False, project_type: str | list[str] | None = None,
                             first_message: str | None = None, sources: list[WizardSource] | None = None) -> dict:
        """Create a project like the wizard: register or create the repo, add Discovery sources, and start
        Discovery with `first_message` ("what do you want to build?")."""
        body = CreateProject(name=name, repo_path=repo_path, id=id, create_repo=create_repo,
                             project_type=project_type, first_message=first_message, sources=sources or [])
        with conn() as c:
            out = await create_project_from(app, c, body)
        record(ctx, "create_project", out["id"], **body.model_dump(exclude_none=True))
        return out

    # discovery ---

    @tool
    async def discovery_post(ctx: Context, project_id: str, text: str, to: str | None = None) -> dict:
        """Post a message to the Discovery chat. `to`: analyst, architect or both (default both)."""
        out = await flow().discovery_message(project_id, text, to, by=("mcp", caller_of(ctx)))
        record(ctx, "discovery_post", project_id, text=text, to=to)
        return out

    @tool
    async def add_sources(ctx: Context, project_id: str, links_text: str | None = None,
                          text_sources: list[str] | None = None, note: str = "", fetch: bool = True) -> dict:
        """Add Discovery sources. `links_text`: pasted links (one per line, a list, or prose). `text_sources`: pieces
        of text to keep as sources. Pasted links are fetched right away unless `fetch` is false."""
        if not (links_text or "").strip() and not text_sources:
            raise ToolError("EMPTY: give links_text or text_sources")
        out: dict = {"links": None, "texts": []}
        if (links_text or "").strip():
            out["links"] = flow().add_links(project_id, links_text, note)
            out["links"]["fetch"] = None
            if out["links"]["added"] and fetch:
                out["links"].update(await flow().fetch_saved(project_id))
        for text in text_sources or []:
            out["texts"].append(flow().add_source(project_id, "text", "", note, text))
        record(ctx, "add_sources", project_id, links_text=links_text, text_sources=text_sources, note=note)
        return out

    @tool
    async def discovery_chat(project_id: str) -> dict:
        """The Discovery chat: human messages and what the analyst and the architect said or asked."""
        with conn() as c:
            return flow().chat(c, project_id)

    @tool
    async def brief(project_id: str) -> dict:
        """The Discovery state: stage, brief, architecture, estimate, challenge, verdict, sources, live runs."""
        with conn() as c:
            return flow().discovery_view(c, project_id)

    @tool
    async def roadmap(project_id: str) -> dict:
        """The build plan: milestones, items, their specs and tasks."""
        with conn() as c:
            need_project(c, project_id)
            return plan.get_roadmap(c, project_id)

    @tool
    async def inbox(project_id: str) -> dict:
        """The PO inbox: business questions and advisor proposals (open first), and the decisions file."""
        with conn() as c:
            return flow().inbox(c, project_id)

    @tool
    async def decisions(project_id: str) -> dict:
        """The decisions file of the project (the recorded decisions, with replaced answers marked)."""
        with conn() as c:
            return {"items": po.for_agents(po.list_decisions(need_project(c, project_id)["repo_path"]))}

    @tool
    async def proposals(project_id: str) -> dict:
        """The advisor view: the live advisor run, the triggers that fired, the proposals and the spend."""
        with conn() as c:
            return flow().advisor_view(c, project_id)

    # approvals ---

    @tool
    async def list_approvals(project_id: str, status: str | None = None, inbox_only: bool | None = None) -> dict:
        """Approvals, newest first. `status`: open, approved, rejected, answered, expired, reversed or withdrawn.
        `inbox_only`: true gives only PO questions and proposals, false leaves them out."""
        with conn() as c:
            need_project(c, project_id)
            return {"items": approvals.list_approvals(c, project_id, status, inbox_only,
                                                      merge_on_github=app.state.flow.merge_on_github)}

    @tool
    async def get_approval(project_id: str, approval_id: str) -> dict:
        """One approval with its payload, answer and draft answer. The Discovery gate also gives the brief, the
        architecture and the estimate (`documents`) and their fingerprint (`seen`), which decide needs to approve it."""
        with conn() as c:
            a = approvals.get(c, project_id, approval_id, merge_on_github=app.state.flow.merge_on_github)
            seen = signing_print(c, project_id, approval_id)  # first: a write after it refuses the signature
            if seen is not None:
                p = dict(c.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone())
                a = {**a, "seen": seen, "documents": discovery.signed_text(c, p)}
            return a

    @tool
    async def draft_answer(ctx: Context, project_id: str, approval_id: str, text: str) -> dict:
        """Leave a suggested answer on an open approval. The human sees it in the UI and decides. This never
        decides anything, and it works even when mcp_can_decide is off."""
        if not text.strip():
            raise ToolError("EMPTY: the draft is empty")
        with conn() as c:
            a = approvals.draft_answer(c, project_id, approval_id, text.strip(), by=caller_of(ctx))
            c.commit()
        record(ctx, "draft_answer", project_id, approval_id=approval_id, text=text)
        return a

    @tool
    async def decide(ctx: Context, project_id: str, approval_id: str, outcome: str, reason: str,
                     note: str | None = None, answer: dict | str | list | None = None, covers: str | None = None,
                     seen: dict[str, str] | None = None, until: str | None = None) -> dict:
        """Decide an approval: outcome hold (a merge waits until the task `until` has merged), approve, reject, answer (questions and stuck gates) or withdraw (a gate raised by mistake: no replan, nothing sent to anyone). Refused unless a human
        turned on mcp_can_decide for the project. A reason is required; it goes to the audit log with your name.
        `covers` (approve only) records a PO decision that answers the same narrow gates from now on, e.g.
        "risky Bash(npm install*)" or "spec T-35": one command or one spec, no wider wildcards. To approve the
        Discovery gate, pass the `seen` of get_approval, after you read its `documents`."""
        def work() -> dict:
            with conn() as c:
                row = c.execute("SELECT mcp_can_decide FROM project WHERE id = ?", (project_id,)).fetchone()
                if not row:
                    raise GateError(404, "PROJECT_NOT_FOUND", f"project '{project_id}' not found")
                if not row["mcp_can_decide"]:
                    a = approvals.get(c, project_id, approval_id)
                    audit.record(c, project_id, "refused mcp decide", "approval", approval_id,
                                 {"tool": "decide", "outcome": outcome, "gate": a["gate"], "mode": a["mode"],
                                  "reason": clip(reason)}, actor_type="mcp", actor_id=caller_of(ctx))
                    c.commit()
                    raise GateError(403, "MCP_DECIDE_OFF", "deciding through MCP is off for this project; a human decides "
                                    "in the UI (or turns on mcp_can_decide). Use draft_answer to suggest an answer")
                cov = check_covers(outcome, covers)
                fx: dict = {}

                def effects(a: dict) -> None:
                    fx.update(flow().after_decision(c, a) or {})
                    if cov:
                        try:
                            fx["decision"] = flow().record_cover(c, a, cov, by=f"po agent {caller_of(ctx)}")
                        except StepFailed as e:  # the gate is decided; say the cover was not saved
                            fx["decision_error"] = e.message  # already cleaned up, short, no path

                a = approvals.decide(c, app.state.bus, project_id, approval_id, outcome, decider_kind="mcp",
                                     decider_id=caller_of(ctx), note=note, answer=answer, reason=reason, effects=effects,
                                     seen=seen, until=until)
            record(ctx, "decide", project_id, approval_id=approval_id, outcome=outcome, reason=reason, note=note,
                   answer=answer)
            return {**a, "effects": fx} if fx else a
        # A merge can wait for minutes. An anyio thread, as for the HTTP route: the flow reaches the loop from it.
        return await anyio.to_thread.run_sync(work)

    # status, runs ---

    @tool
    async def status(project_id: str | None = None) -> dict:
        """Overview of all projects (phase, progress, waiting approvals, agents, next step), the queue and the usage
        meter. With `project_id`, the next step of that project is added."""
        with conn() as c:
            out = overview_data(app, c)
            if project_id:
                need_project(c, project_id)
                out["next"] = next_action.compute(c, project_id, mgr(),
                                                  merge_on_github=app.state.flow.merge_on_github)
            return out

    @tool
    async def queue(project_id: str | None = None) -> dict:
        """The run queue: the whole server (cap, running, queued, per project) or the queued runs of one project."""
        return {"items": mgr().queued(project_id)} if project_id else mgr().overview_queue()

    @tool
    async def usage() -> dict:
        """Latest 5-hour and weekly plan usage per seat."""
        return {"seats": mgr().meter()}

    @tool
    async def list_runs(project_id: str, status: str | None = None, limit: int = 100) -> dict:
        """Runs of a project, newest first (queued first). `status`: running, done, queued, ..."""
        return list_runs_data(mgr(), project_id, status, limit)

    @tool
    async def run_log(project_id: str, run_id: str, after_seq: int = 0, limit: int = 200) -> dict:
        """The run and its events after `after_seq`, 0 to 2**63 - 1: sqlite binds it as an int64, so anything past that
        edge or below zero is refused, not searched. Use `next_after_seq` to read on."""
        if not 0 <= after_seq <= db.INT64_MAX:
            raise ApiError(422, "VALIDATION_ERROR", f"after_seq must be between 0 and {db.INT64_MAX}")
        out = mgr().get_run(project_id, run_id, after_seq)
        events = [e for e in out.get("events", [])  # the call records are numbers for the run page, not log
                  if not (e["kind"] == "system" and e["payload"].get("event") == "call_usage")]
        events = events[:max(1, min(limit, 1000))]
        out["events"] = events
        out["next_after_seq"] = events[-1]["seq"] if events else after_seq
        return out

    @tool
    async def stop_run(ctx: Context, project_id: str, run_id: str) -> dict:
        """Stop a live run. The work stays in its branch."""
        await mgr().stop(project_id, run_id)
        record(ctx, "stop_run", project_id, run_id=run_id)
        return {"run_id": run_id, "accepted": True}

    @tool
    async def resume_run(ctx: Context, project_id: str, run_id: str, prompt: str | None = None) -> dict:
        """Resume an ended or paused run, with an optional new prompt."""
        out = await mgr().resume_run(project_id, run_id, prompt)
        record(ctx, "resume_run", project_id, run_id=run_id, prompt=prompt)
        return out

    @tool
    async def kill_the_amps(ctx: Context) -> dict:
        """The global stop: stop every live run and drop every queued run, in every project."""
        out = await mgr().kill_all()
        affected = {x["project_id"] for x in out["stopped"] + out["dropped_from_queue"]}
        for pid in [None, *sorted(affected)]:  # one global event, and one in the audit log of each project hit
            record(ctx, "kill_the_amps", pid, stopped=len(out["stopped"]), dropped=len(out["dropped_from_queue"]))
        return out

    @mcp.tool(name="audit")
    @guarded
    async def audit_log(project_id: str, cursor: int | None = None, limit: int = 50) -> dict:
        """The audit log of a project, newest first. Use `nextCursor` to read on. `cursor` is an audit row id, 0 to
        2**63 - 1: sqlite binds it as an int64, so anything past that edge or below zero is refused, not searched."""
        if cursor is not None and not 0 <= cursor <= audit.CURSOR_MAX:
            raise ApiError(422, "VALIDATION_ERROR", f"cursor must be between 0 and {audit.CURSOR_MAX}")
        with conn() as c:
            need_project(c, project_id)
            items, nxt = audit.list_events(c, project_id, cursor, max(1, min(limit, 200)))
            return {"items": items, "nextCursor": nxt}

    # transport ---

    mcp.streamable_http_app(  # builds the session manager; the route below serves it, not this app
        streamable_http_path="/mcp", json_response=True, stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]))
    guard = _BearerGuard(StreamableHTTPASGIApp(mcp.session_manager), token)
    app.router.routes.append(Route("/mcp", endpoint=guard))
    runner: list = []

    async def start() -> None:
        cm = mcp.session_manager.run()
        await cm.__aenter__()
        runner.append(cm)

    async def stop() -> None:
        if runner:
            await runner.pop().__aexit__(None, None, None)

    app.router.on_startup.append(start)
    app.router.on_shutdown.append(stop)
    app.state.control_mcp = mcp
    return mcp
