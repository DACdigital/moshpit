"""REST API (FastAPI). Every state change writes an audit event in the same transaction."""

import json
import logging
import os
import secrets
import sqlite3
import subprocess
from pathlib import Path
from typing import Annotated, Iterator, Literal

import yaml
from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from pydantic import BaseModel, Field

import moshpit
from moshpit import agent_counts, agent_view, audit, commands, db, gitsafe, models, neutral, no_ui, seat, seats, startup, stops, unsigned
from moshpit import sandbox as project_sandbox
from moshpit.command_routes import router as command_router
from moshpit.appraisals import install as install_appraisal_routes
from moshpit.attach_routes import close as close_attach, router as attach_router
from moshpit.built_routes import install as install_built_routes
from moshpit.rule_routes import router as rule_router
from moshpit.reading_routes import router as reading_router
from moshpit.red_accept_routes import router as red_accept_router
from moshpit.compare import install as install_compare_routes
from moshpit.events import EventBus, event_stream
from moshpit.flow import discovery, next_action
from moshpit.finding_routes import router as finding_router
from moshpit.note_routes import router as note_router
from moshpit.fs_routes import install as install_fs_routes
from moshpit.host_guard import HostOriginGuard
from moshpit.pathguard import FsError, check_dir
from moshpit.phone_gate import PhoneGate
from moshpit.phone_routes import install as install_phone_routes
from moshpit.safe_read import ReadError, unlink_under, write_new_under
from moshpit.flow import sources as sources_mod
from moshpit.flow.gitio import clean_error, commit_paths, restore_file, snapshot
from moshpit.flow.roadmap_view import router as roadmap_view_router
from moshpit.flow.routes import install as install_flow_routes
from moshpit.privacy import neutral_actor, scrub_paths
from moshpit.model_edit import router as model_router
from moshpit.prompt_edit import router as prompt_router
from moshpit.gates import approvals, tasks
from moshpit.gates.errors import GateError
from moshpit.gates.client import EngineGate
from moshpit.gates.routes import install as install_gate_routes
from moshpit.loader import LoadError
from moshpit.runs.manager import RunError, RunManager
from moshpit.runs.routes import install as install_run_routes
from moshpit.sync import ProjectExists, gates_note, sync_project
from moshpit.integrations import config as integrations_config
from moshpit.lead import give_up_line
from moshpit.integrations import push as push_mod
from moshpit.integrations.config import ConfigError
from moshpit.integrations import review_post
from moshpit.integrations.plane import PlaneSync
from moshpit.project_types import PROJECT_TYPE_IDS, PROJECT_TYPES, as_list
from moshpit.template import (CommitFailed, TemplateError, check_committed, check_not_removed, ensure_identity,
                              git_init, give_identity, not_committed, register_branch, slugify, write_template)
from moshpit.time_api import install as install_time_routes
from moshpit.worktree import WorktreeError, WorktreeManager
from moshpit.workers import readonly
from moshpit.workers.claude import sandbox_status, stage_wrapper

log = logging.getLogger(__name__)


class SpaFiles(StaticFiles):
    """Static files with a single-page-app fallback: unknown paths (not /v1) get index.html."""

    async def get_response(self, path, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as e:
            if e.status_code == 404 and not path.startswith("v1") and "." not in path.rsplit("/", 1)[-1]:
                return await super().get_response("index.html", scope)
            raise


def default_ui_dist() -> Path:
    """`MOSHPIT_UI_DIST`, else ui/dist of the code repo (src/moshpit/api.py is two levels below it)."""
    env = os.environ.get("MOSHPIT_UI_DIST")
    return Path(env) if env else Path(__file__).resolve().parents[2] / "ui" / "dist"


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: list | None = None):
        self.status, self.code, self.message, self.details = status, code, message, details or []


class CreateProject(BaseModel):
    name: str = Field(min_length=1)
    repo_path: str = Field(min_length=1)
    id: str | None = None
    create_repo: bool = False
    project_type: str | list[str] | None = None  # one id or a list of ids; always handled as a list
    max_parallel_agents: int | None = Field(default=None, ge=1, le=200, strict=True)
    share: float | None = Field(default=None, gt=0, le=100)
    first_message: str | None = None
    sources: list["WizardSource"] = Field(default_factory=list, max_length=50)


class WizardSource(BaseModel):
    kind: str = Field(min_length=1, max_length=40)
    ref: str = Field(default="", max_length=2000)
    note: str = Field(default="", max_length=500)
    text: str | None = Field(default=None, max_length=200_000)


CreateProject.model_rebuild()


class CreateTask(BaseModel):
    title: str = Field(min_length=1)
    description: str = ""
    phase_id: str | None = None
    item_id: str | None = None
    role: str | None = Field(default=None, min_length=1)
    owns: list[Annotated[str, Field(min_length=1)]] | None = None


class CreateAgent(BaseModel):
    role: str = Field(min_length=1)
    stage_name: str = Field(min_length=1, max_length=40)
    model: Literal["haiku", "sonnet", "opus"] | str | None = Field(None, pattern=r"^(haiku|sonnet|opus|local:[^/\s]+/\S+)$")
    seed: int | None = Field(None, ge=0, le=2**31 - 1)
    prompt_additions: str = Field(default="", max_length=4000)


def _load(value):
    return json.loads(value) if isinstance(value, str) else value


def _row(row: sqlite3.Row, json_cols: tuple[str, ...] = ()) -> dict:
    d = {k: v for k, v in dict(row).items() if k not in db.OLD_COMMAND_COLUMNS}
    for c in json_cols:
        if c in d and d[c] is not None:
            d[c] = _load(d[c])
    return d


def _project(conn: sqlite3.Connection, pid: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM project WHERE id = ?", (pid,)).fetchone()
    if not row:
        raise ApiError(404, "PROJECT_NOT_FOUND", f"project '{pid}' not found")
    return row


def _with_model(agent: dict, roles: list[dict]) -> dict:
    """The model the agent runs on: its own setting, else its role's. `runs_on` is "seat" or "local:<endpoint>"."""
    role = next((r for r in roles if r["id"] == agent["role_id"]), {})
    agent.pop("prompt_additions", None)  # prompt text leaves only through agent_view, which cleans it
    agent["model"] = agent.get("model") or (agent.get("setup") or {}).get("model") or role.get("model")
    loc = models.parse(agent["model"])
    agent["runs_on"] = f"local:{loc[0]}" if loc else "seat"
    return agent


def _push_note(project: dict, data_dir: Path | str | None, pid: str) -> str | None:
    """A note (not an error) for a project with a push config while no moshpit mirror exists: no push runs. An
    unreadable integrations.yaml is shown as `config_error` elsewhere, so it adds no note here."""
    try:
        has_push = bool(integrations_config.section(data_dir, pid, "push"))
    except ConfigError:
        return None
    return push_mod.PUSH_NOTE if has_push and push_mod.mirror_source(project) is None else None


def _model_note(data_dir: Path | str | None, pid: str) -> str | None:
    """The local model endpoints with a wrong setting, for the project page. None for a broken integrations.yaml:
    `config_error` shows that."""
    try:
        problems = [e.problem for e in models.endpoints(data_dir, pid).values() if e.problem]
    except ConfigError:
        return None
    if not problems:
        return None
    text = "; ".join(problems)
    return f"{text[0].upper()}{text[1:]}. Fix integrations.yaml; other endpoints work."


LFS_NOTE = "This project uses git-lfs, and moshpit does not push such a project: push it yourself."


def _lfs_note(project: dict) -> str | None:
    """The note of a project that moshpit does not push for its git-lfs; none when it cannot be told (a push that did
    not happen has its own reason on the page)."""
    try:
        return LFS_NOTE if gitsafe.uses_lfs(project["repo_path"], project["main_branch"]) else None
    except (OSError, ValueError, subprocess.CalledProcessError, GateError):
        return None


def project_detail(conn: sqlite3.Connection, pid: str, data_dir: Path | str | None,
                   runs: RunManager | None = None) -> dict:
    """`data_dir` is the run manager's data dir: the one folder integrations.yaml is read from. With `runs`, an agent
    whose run has no process behind it shows as stale."""
    p = _row(_project(conn, pid), ("budget_cap",))
    q = lambda t, order: conn.execute(  # noqa: E731
        f"SELECT * FROM {t} WHERE project_id = ? ORDER BY {order}", (pid,)).fetchall()
    p["phases"] = [_row(r, ("roles", "outputs")) for r in q("phase", "position")]
    p["roles"] = [_row(r, ("avatar_family", "tools", "mcp_servers", "budget", "rule_sets",
                           "context", "gates")) for r in q("role", "id")]
    for r in p["roles"]:
        del r["prompt"]
    p["seat_owner"] = seat.owner(conn, pid)
    p["seat_waiting"] = seat.waiting(conn, pid)
    p["review_note"] = review_post.review_note(conn, pid, data_dir)  # read only: last audit row, and no note without a forge section
    p["gates_uncommitted"] = gates_note(conn, pid, p.pop("gates_uncommitted", 0) or 0)
    p["push_note"] = _push_note(p, data_dir, pid)
    p["lfs_note"] = _lfs_note(p)
    p["model_note"] = _model_note(data_dir, pid)
    p["seats"] = seats.view(conn, data_dir, pid)  # the four project seats, always present
    p["agents"] = [_with_model(_row(r, ("setup", "avatar")), p["roles"]) for r in q("agent", "id")]
    for a in p["agents"]:  # the card shows the step: it leaves through the same cleaner as the dialog's
        a["step"] = agent_view._clean(a["step"]) if a["step"] else None
    if runs is not None:
        stale = runs.stale_agents(conn, pid)
        for a in p["agents"]:
            if a["id"] in stale and a["status"] in ("starting", "running", "waiting"):
                a["status"] = "stale"
        silent = dict(runs.silent_runs(pid).values())
        for a in p["agents"]:
            if a["id"] in silent:
                a["silent"] = silent[a["id"]]
    p["rule_sets"] = [{k: r[k] for k in r.keys() if k != "body"} for r in q("rule_set", "id")]  # prompt text
    p["gate_rules"] = [dict(r) for r in q("gate_rule", "level, gate")]
    p["unsigned"] = unsigned.waiting_row(conn, pid)  # the attached folder whose page is the way back, or None
    p["stopped"] = stops.line(conn, pid, say_start=not p["unsigned"]) or give_up_line(conn, pid, runs)
    return p


async def create_project_from(app: FastAPI, conn: sqlite3.Connection, body: CreateProject,
                              person: bool = False) -> dict:
    """The wizard: register (and maybe create) the repo, add the sources, start Discovery. Shared by REST and MCP."""
    try:
        typed = str(Path(body.repo_path).expanduser())
    except RuntimeError:  # ~user that does not exist
        typed = body.repo_path
    try:  # the same check as a path from the folder dialog
        repo = check_dir(typed, app.state.runs.data_dir, db_path=app.state.db_path, must_exist=False)
    except FsError as e:
        raise ApiError(e.status, e.code, e.message)
    types = None
    if body.project_type is not None:
        try:
            types = as_list(body.project_type)
        except ValueError:
            raise ApiError(422, "VALIDATION_ERROR", "invalid request",
                           [f"project_type: choose at least one type, each one of {', '.join(PROJECT_TYPE_IDS)}"])
    if why := unsigned.folder_waits(conn, str(repo)):  # under another name too: its project is still not signed
        raise ApiError(409, unsigned.CODE, why)
    is_repo = repo.is_dir() and (repo / ".git").exists()
    if not is_repo and not body.create_repo:
        raise ApiError(400, "REPO_NOT_FOUND", f"{body.repo_path} is not a git repository")
    if is_repo and ((repo / ".git").is_symlink() or not (repo / ".git").is_dir()):
        raise ApiError(400, "REPO_GIT_NOT_A_DIRECTORY",
                       f"{body.repo_path}: its .git is not a real directory (a linked worktree, a submodule checkout, "
                       "a --separate-git-dir clone or a symlink). Register the main clone instead.")
    try:
        pid = body.id or slugify(body.name)
    except TemplateError as e:
        raise ApiError(422, "VALIDATION_ERROR", str(e))
    if conn.execute("SELECT 1 FROM project WHERE id = ?", (pid,)).fetchone():
        raise ApiError(409, "PROJECT_EXISTS", f"project '{pid}' already exists")
    if (repo / ".moshpit").is_symlink() and not (repo / ".moshpit").exists():  # first: the attachment cannot help here
        raise ApiError(409, "PROJECT_CONFLICT", ".moshpit is a link that leads nowhere; remove it, then try again")
    # an attached folder is not written to before the person's yes; one that holds .moshpit is added as usual
    if not (repo / ".moshpit").exists() and conn.execute(
            "SELECT 1 FROM attach WHERE (id = ? OR repo_path = ?) AND state != 'skipped'", (pid, str(repo))).fetchone():
        raise ApiError(409, "PROJECT_ATTACHED", "this folder or name is attached and waits for your answer: skip the "
                       "reading there instead of adding it as a project")
    if not is_repo:
        if repo.exists() and (not repo.is_dir() or any(repo.iterdir())):
            raise ApiError(409, "REPO_NOT_EMPTY",
                           f"{body.repo_path} exists, is not empty and is not a git repository")
        try:
            git_init(repo, pid)
        except (OSError, subprocess.CalledProcessError) as e:
            raise ApiError(409, "REPO_INIT_FAILED", f"cannot create the repository: {e}")
    try:
        # a refused registration leaves the repository's git config as it was: the checks come before the identity
        if not (repo / ".moshpit").exists():
            branch = register_branch(repo)
            check_not_removed(repo)
            ensure_identity(repo, pid)
            owner = discovery.decision_owner(app.state.runs.data_dir, pid, app.state.actor)
            write_template(repo, body.name, pid, project_type=types, share=body.share,
                           max_agents=body.max_parallel_agents, main_branch=branch,
                           brief=discovery.brief_with_owner(owner))
            pid = sync_project(conn, repo, actor_id=app.state.actor)
        else:
            # the definition's own id, which the typed name need not give
            looked = conn.execute("SELECT id FROM attach WHERE repo_path = ? AND state = 'looking'",
                                  (str(repo),)).fetchone()

            def closing(c: sqlite3.Connection, added: str) -> None:  # as a skip, when the definition starts in Build
                phase = c.execute("SELECT current_phase FROM project WHERE id = ?", (added,)).fetchone()[0]
                if looked and phase == "build":
                    close_attach(c, added, looked["id"], app.state.actor)

            pid = sync_project(conn, repo, actor_id=app.state.actor, check=check_committed, then=closing)
            give_identity(repo, pid)  # the project is saved: a locked config is logged, each run start sets it again
        discovery.note_decision_owner(conn, pid, repo)
    except LoadError as e:
        raise ApiError(422, "INVALID_DEFINITION", "the .moshpit files are invalid", e.problems)
    except CommitFailed as e:
        raise ApiError(409, "COMMIT_FAILED", not_committed(e.gitignore))
    except (TemplateError, ProjectExists) as e:
        raise ApiError(409, "PROJECT_CONFLICT", str(e))
    added, failed = [], []
    for src in body.sources:  # links are fetched with the first message, or on the Discovery page
        try:
            added.append(app.state.flow.add_source(pid, src.kind, src.ref, src.note,
                                                   src.text if src.kind == "text" else None)["id"])
        except GateError as e:
            failed.append({"ref": src.ref[:200], "code": e.code, "message": clean_error(e, repo)})
    detail = project_detail(conn, pid, app.state.runs.data_dir, app.state.runs)
    if body.sources:
        detail["sources"] = {"added": added, "failed": failed}
    if body.first_message and body.first_message.strip():
        # The wizard's "what do you want to build?" starts Discovery right away.
        try:
            detail["discovery"] = await app.state.flow.start_discovery(pid, body.first_message.strip(), person)
        except (GateError, RunError) as e:
            detail["first_message_error"] = {"code": e.code, "message": clean_error(e, repo)}
    return detail


def overview_data(app: FastAPI, conn: sqlite3.Connection) -> dict:
    """All projects: phase, progress, waiting approvals, agents and the next action of each, and the folders
    that were looked at and have not started yet."""
    mgr = app.state.runs
    out = []
    for p in conn.execute("SELECT id, name, autonomy FROM project ORDER BY id").fetchall():
        on_github = app.state.flow.merge_on_github
        nxt = next_action.compute(conn, p["id"], mgr, merge_on_github=on_github)
        pending = conn.execute("SELECT COUNT(*) FROM approval WHERE project_id = ? AND status = 'open'"
                               " AND mode = 'human'", (p["id"],)).fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM agent WHERE project_id = ? AND def_status = 'active'",
                             (p["id"],)).fetchone()[0]
        agents = agent_counts.count(conn, p["id"], mgr.stale_agents(conn, p["id"]))
        out.append({"id": p["id"], "name": p["name"], "autonomy": p["autonomy"], "phase": nxt["phase"],
                    "phases": nxt["phases"], "progress": nxt["progress"], "pending_approvals": pending,
                    **{f"waiting_{kind}": n for kind, n in approvals.waiting_for_person(conn, p["id"], merge_on_github=on_github).items()},
                    **{f"agents_{kind}": n for kind, n in agents.items()},
                    "agents_total": total, "next": nxt["action"], "waiting_on": nxt.get("waiting_on"),
                    "stopped": mgr.stopped_line(p["id"]) or give_up_line(conn, p["id"], mgr),
                    "unsigned": unsigned.waiting_row(conn, p["id"])})
    # Folders that were looked at and have not started, and are not a project yet: the All projects screen lists
    # them with their state. A folder that became a project keeps its row (a definition starting in Discovery, a
    # CLI add): it is left out, by id and by repo_path, so it is not listed beside its own project card.
    not_started = [{"id": r["id"], "name": r["name"]}
                   for r in conn.execute("SELECT id, name FROM attach WHERE state = 'looking'"
                                         " AND NOT EXISTS (SELECT 1 FROM project WHERE project.id = attach.id"
                                         " OR project.repo_path = attach.repo_path) ORDER BY id")]
    q = mgr.overview_queue()
    return {"projects": out, "not_started": not_started, "settings_problem": mgr.keys_problem(), "meter": mgr.meter(),
            "queue": {"cap": q["cap"], "running": q["running"], "queued": len(q["queued"]), "split": q["split"]},
            "sandbox": sandbox_status(), "disk": mgr.disk_status(), "version": moshpit.__version__}


def list_project_rows(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT id, name, repo_path, current_phase, synced_commit FROM project ORDER BY id")
    return [dict(r) for r in rows]


# What a server with its own database kept in ~/.moshpit while run files did not follow the database.
RUN_FILES = ("integrations.yaml", "read-programs.json", "handoff", "evidence", "tests")


def _say_unread_files(data_dir: Path | None) -> None:
    """One line at start when ~/.moshpit holds run files this server does not read. They stay where they are."""
    old = Path.home() / ".moshpit"
    if data_dir and data_dir != old.resolve() and any((old / name).exists() for name in RUN_FILES):
        found = ", ".join(name for name in RUN_FILES if (old / name).exists())
        log.warning("%s in %s are no longer read by this server: it uses %s, the folder of its database. Copy them there"
                    " to keep using their settings (seats, endpoints, `auth`, added read programs), handoff notes, "
                    "evidence and test logs. This line stays while the old files are in place.", found, old, data_dir)


def create_app(db_path: Path | str | None = None, lead_auto: bool = False,
               meter_poll_s: float | None = None, ui_dist: Path | str | None = None,
               dispatch_auto: bool = False) -> FastAPI:
    startup.refuse_forge_env()  # also for a server not started by `moshpit serve`: uvicorn --factory, a script
    startup.warn_credential_env()
    path = Path(db_path) if db_path else db.default_db_path()
    db.init_db(path)
    neutral.use(path.parent)
    # A wrapper that cannot be staged or checked stops the server, not a run. The read-only shell goes beside
    # ~/.moshpit, like the run folders: the database's parent folder may be read-only.
    stage_wrapper(path.parent, Path.home() / ".moshpit")
    conn0 = db.connect(path)  # the first point where the projects are known, before any agent or project command
    try:
        startup.refuse_github_token_env(conn0)
        data_dir = integrations_config.data_dir_of(conn0)  # one folder for run files and settings, as for push
    finally:
        conn0.close()
    # every route of the app, also one added later: no write into a project that nobody signed (unsigned.py)
    app = FastAPI(title="moshpit", version=moshpit.__version__, dependencies=[Depends(unsigned.guard_write)])
    app.add_middleware(PhoneGate, db_path=str(path))  # behind the guard below: the last one added stands first
    app.add_middleware(HostOriginGuard)  # every route and mount, the ones added later too
    app.state.bus = EventBus()
    # the human actor's label in records and repo files: never the OS user name
    app.state.actor = neutral_actor(os.environ.get("MOSHPIT_ACTOR"))
    app.state.db_path = path
    project_sandbox.protect(path.parent, db_path=path)  # database, tokens and keys: no project command may see this dir
    project_sandbox.protect(Path.home() / ".moshpit")  # also with a database elsewhere
    _say_unread_files(data_dir)
    sandbox = sandbox_status()
    if not sandbox["ok"]:  # say it at start, not at the first run
        log.warning("%s", sandbox["message"])
    install_gate_routes(app)
    app.state.gate_client = EngineGate(path, app.state.bus)  # workers ask the real gate engine
    # Run scratch and uv caches stay under home: the database's parent folder may be read-only or its path too long.
    install_run_routes(app, data_dir=data_dir, run_dir=Path.home() / ".moshpit", lead_auto=lead_auto,
                       meter_poll_s=meter_poll_s)
    install_flow_routes(app, dispatch_auto=dispatch_auto)
    app.include_router(roadmap_view_router)
    app.include_router(command_router)
    app.include_router(prompt_router)
    app.include_router(model_router)
    app.include_router(finding_router)
    app.include_router(note_router)
    app.include_router(attach_router)
    install_built_routes(app)
    app.include_router(rule_router)
    app.include_router(reading_router)
    app.include_router(red_accept_router)
    # A person may have an attached folder read. Until the signature only the readers work on it (unsigned.py).
    app.state.reading_on = True
    app.state.updates_on = False  # the update of What's built after a merge: off until its page is there
    install_compare_routes(app)
    install_time_routes(app)
    install_appraisal_routes(app)
    install_fs_routes(app)
    install_phone_routes(app)
    app.state.plane = PlaneSync(path, app.state.bus)  # one-way Plane sync; off unless integrations.yaml asks
    app.router.on_startup.append(app.state.plane.start)
    app.router.on_shutdown.append(app.state.plane.stop)

    def get_conn() -> Iterator[sqlite3.Connection]:
        conn = db.connect(path)
        try:
            yield conn
        finally:
            conn.close()

    Conn = Depends(get_conn)

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, e: ApiError):
        return JSONResponse({"error": {"code": e.code, "message": e.message, "details": e.details}},
                            status_code=e.status)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, e: RequestValidationError):
        details = [f"{'.'.join(str(p) for p in x['loc'])}: {x['msg']}" for x in e.errors()]
        return JSONResponse({"error": {"code": "VALIDATION_ERROR", "message": "invalid request",
                                       "details": details}}, status_code=422)

    @app.get("/v1/health")
    def health():
        return {"status": "ok", "sandbox": sandbox_status()}

    def read_programs_view() -> dict:
        programs, problem = readonly.load_programs(app.state.runs.data_dir)
        return {"defaults": sorted(readonly.DEFAULT_PROGRAMS), "added": sorted(programs - readonly.DEFAULT_PROGRAMS),
                "programs": sorted(programs), "problem": problem}

    @app.get("/v1/read-programs")
    def get_read_programs():
        """The programs a read-only role may use in a command that goes to the human gate (workers/readonly)."""
        return read_programs_view()

    @app.post("/v1/read-programs", status_code=201)
    def add_read_program():
        """Refused until the API can tell a human session from a project command: an agent that runs code as the
        server user can reach this route. The list is changed by hand in the data dir until then."""
        raise ApiError(403, "NEEDS_HUMAN_SESSION", "needs a human session")

    @app.post("/v1/projects", status_code=201)
    async def create_project(body: CreateProject, conn: sqlite3.Connection = Conn):
        with stops.by_person():  # a first message starts the analyst
            return await create_project_from(app, conn, body, person=True)

    @app.get("/v1/source-kinds")
    def source_kinds():
        """The default source kinds (from the template), for the wizard. A project can edit its own list in
        .moshpit/discovery/sources.yaml; GET /v1/projects/{pid}/discovery/sources returns that one."""
        return list(sources_mod.kinds(None).values())

    @app.get("/v1/overview")
    def overview(conn: sqlite3.Connection = Conn):
        return overview_data(app, conn)

    @app.get("/v1/project-types")
    def project_types():
        return PROJECT_TYPES

    @app.get("/v1/projects")
    def list_projects(conn: sqlite3.Connection = Conn):
        return {"items": list_project_rows(conn)}

    @app.get("/v1/projects/{pid}")
    def get_project(pid: str, conn: sqlite3.Connection = Conn):
        p = project_detail(conn, pid, app.state.runs.data_dir, app.state.runs)
        p["config_error"] = app.state.runs.config_error(conn, pid)  # a standing problem with integrations.yaml, or None
        p["remote_token"] = gitsafe.remote_token(p["repo_path"])  # never the address itself
        return p

    @app.post("/v1/projects/{pid}/sync")
    def resync(pid: str, conn: sqlite3.Connection = Conn):
        p = _project(conn, pid)
        try:
            sync_project(conn, p["repo_path"], actor_id=app.state.actor)
        except LoadError as e:
            raise ApiError(422, "INVALID_DEFINITION", "the .moshpit files are invalid", e.problems)
        flow = getattr(app.state, "flow", None)
        if flow:  # a sync can add or activate agents, or drop an unaccepted seat owner: what waited can go now
            flow.dispatch_resumed()
            flow.release_command_waiting(pid)  # it may have dropped what merge requests waited for
        discovery.publish(app.state.bus, pid, "commands")  # a sync can offer a command; the open page shows it at once
        return project_detail(conn, pid, app.state.runs.data_dir, app.state.runs)

    @app.get("/v1/projects/{pid}/agents")
    def list_agents(pid: str, conn: sqlite3.Connection = Conn):
        _project(conn, pid)
        rows = conn.execute("SELECT * FROM agent WHERE project_id = ? ORDER BY id", (pid,)).fetchall()
        roles = [_row(r, ()) for r in conn.execute("SELECT id, model FROM role WHERE project_id = ?", (pid,))]
        return {"items": [_with_model(_row(r, ("setup", "avatar")), roles) for r in rows]}

    @app.get("/v1/projects/{pid}/agents/{aid}")
    def get_agent(pid: str, aid: str, conn: sqlite3.Connection = Conn):
        """Configuration and prompt of one agent, cleaned. REST only: no MCP tool returns it."""
        found = agent_view.detail(conn, app.state.runs.data_dir, _project(conn, pid), aid)
        if not found:
            raise ApiError(404, "AGENT_NOT_FOUND", f"agent '{aid}' not found")
        return found

    @app.post("/v1/projects/{pid}/agents", status_code=201)
    def create_agent(pid: str, body: CreateAgent, conn: sqlite3.Connection = Conn):
        p = _project(conn, pid)
        stage = body.stage_name.strip()
        if not stage:
            raise ApiError(422, "VALIDATION_ERROR", "invalid request", ["stage_name: must not be blank"])
        if not conn.execute("SELECT 1 FROM role WHERE project_id = ? AND id = ? AND status = 'active'",
                            (pid, body.role)).fetchone():
            raise ApiError(422, "UNKNOWN_ROLE", f"role '{body.role}' is not an active role of this project")
        if conn.execute("SELECT 1 FROM agent WHERE project_id = ? AND stage_name = ?", (pid, stage)).fetchone():
            raise ApiError(409, "STAGE_NAME_TAKEN", f"stage name '{stage}' is already used")
        if body.model:
            try:
                eps = models.endpoints(app.state.runs.data_dir, pid) if models.parse(body.model) else {}
                problem = models.check(body.model, body.role, eps)
            except ConfigError as e:
                problem = str(e)
            if problem:
                raise ApiError(422, "MODEL_REFUSED", problem)
        repo = Path(p["repo_path"])
        agents_dir = repo / ".moshpit" / "agents"
        numbers = [int(f.stem[2:]) for f in agents_dir.glob("A-*.md") if f.stem[2:].isdigit()]
        numbers += [int(r[0][2:]) for r in conn.execute("SELECT id FROM agent WHERE project_id = ?", (pid,))
                    if r[0][2:].isdigit()]
        number = max(numbers, default=0) + 1
        seed = body.seed if body.seed is not None else secrets.randbelow(10_000)
        while True:  # the create fails when another request holds the id: take the next one
            aid = f"A-{number:02d}"
            meta = {"id": aid, "stage_name": stage, "role": body.role, "status": "active", "created_by": "human",
                    "setup": {"model": body.model} if body.model else {}, "avatar": {"seed": seed}}
            text = "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True) + "---\n"
            if body.prompt_additions.strip():
                text += scrub_paths(body.prompt_additions.strip()) + "\n"
            try:
                write_new_under(repo, (".moshpit", "agents"), f"{aid}.md", text.encode())
                break
            except FileExistsError:
                number += 1
            except ReadError:  # a link or a file in place of a folder
                raise ApiError(422, "AGENT_NOT_SAVED", "agents is a link or cannot be written") from None
        rel = f".moshpit/agents/{aid}.md"
        try:
            sync_project(conn, repo, actor_id=app.state.actor)
            commit = commit_paths(repo, [rel], f"Add agent {aid} ({stage})")
        except LoadError as e:
            unlink_under(repo, (".moshpit", "agents"), f"{aid}.md")
            raise ApiError(422, "INVALID_DEFINITION", "the .moshpit files are invalid", e.problems)
        except Exception:  # no agent without its committed file: take the file away, then the row the sync made
            try:
                if conn.execute("SELECT 1 FROM task WHERE project_id = ? AND agent_id = ? UNION ALL "
                                "SELECT 1 FROM run WHERE project_id = ? AND agent_id = ?", (pid, aid) * 2).fetchone():
                    log.warning("agent %s was not committed but already has work: it is kept", aid)
                else:
                    if snapshot(repo, rel) == text.encode():  # what somebody else put there meanwhile stays
                        restore_file(repo, rel, None)
                    sync_project(conn, repo, actor_id=app.state.actor)
            except Exception:  # the first error is the one to tell
                log.exception("agent %s was not committed and could not be taken back", aid)
            raise
        audit.record(conn, pid, "created agent", "agent", aid,
                     {"stage_name": stage, "role": body.role, "commit": commit}, actor_id=app.state.actor)
        conn.commit()
        flow = getattr(app.state, "flow", None)
        if flow:  # a start that waited for an agent of this role, or for a seat owner this sync dropped, can go now
            flow.dispatch_resumed()
        row = conn.execute("SELECT * FROM agent WHERE project_id = ? AND id = ?", (pid, aid)).fetchone()
        return _row(row, ("setup", "avatar"))

    @app.get("/v1/projects/{pid}/tasks")
    def list_tasks(pid: str, status: str | None = None, conn: sqlite3.Connection = Conn):
        _project(conn, pid)
        sql, args = "SELECT * FROM task WHERE project_id = ?", [pid]
        if status:
            sql, args = sql + " AND status = ?", [*args, status]
        rows = conn.execute(sql + " ORDER BY rowid", args).fetchall()
        return {"items": [dict(r) for r in rows]}

    @app.post("/v1/projects/{pid}/tasks", status_code=201)
    def create_task(pid: str, body: CreateTask, conn: sqlite3.Connection = Conn):
        p = _project(conn, pid)
        phase = body.phase_id or p["current_phase"]
        if not conn.execute("SELECT 1 FROM phase WHERE project_id = ? AND id = ?", (pid, phase)).fetchone():
            raise ApiError(422, "UNKNOWN_PHASE", f"phase '{phase}' does not exist")
        if body.owns is not None:
            tasks.clean_owns(body.owns)  # size and shape limits first: nothing slow runs under the lock
        if body.item_id and getattr(app.state, "flow", None):
            app.state.flow.refuse_during_replan(conn, pid, "add a task", {body.item_id})
        db.begin_write(conn)  # check and insert are one step: a second caller waits here and then sees this task
        owns = tasks.check_new_task(conn, pid, body.role, body.owns)
        tid = f"T-{db.next_id(conn, pid, 'task')}"
        conn.execute(
            "INSERT INTO task (project_id, id, uid, item_id, phase_id, title, description, branch,"
            " created_by, created_at, role_id, owns) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, tid, db.new_uid(), body.item_id, phase, body.title, body.description,
             WorktreeManager.branch_for(tid), app.state.actor, db.now(), body.role,
             json.dumps(owns) if owns is not None else None),
        )
        audit.record(conn, pid, "created task", "task", tid,
                     {"title": body.title, "phase": phase, "role": body.role, "owns": owns},
                     actor_id=app.state.actor)
        conn.commit()
        return dict(conn.execute("SELECT * FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone())

    @app.post("/v1/projects/{pid}/tasks/{tid}/worktree", status_code=201)
    def create_worktree(pid: str, tid: str, conn: sqlite3.Connection = Conn):
        p = _project(conn, pid)
        if not conn.execute("SELECT 1 FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone():
            raise ApiError(404, "TASK_NOT_FOUND", f"task '{tid}' not found")
        try:
            setup = commands.runnable(conn, pid, "setup")
        except commands.CommandError as e:
            raise ApiError(409, e.code, e.message)
        mgr = WorktreeManager(p["repo_path"], p["worktree_dir"], p["main_branch"], setup)
        try:
            wt = mgr.create(tid)
        except WorktreeError as e:
            raise ApiError(409, "WORKTREE_FAILED", str(e))
        conn.execute("UPDATE task SET worktree_path = ?, base_commit = ? WHERE project_id = ? AND id = ?",
                     (str(wt.path), wt.head, pid, tid))
        audit.record(conn, pid, "created worktree", "task", tid,
                     {"path": str(wt.path), "branch": wt.branch}, actor_id=app.state.actor)
        conn.commit()
        return {"task_id": tid, "path": str(wt.path), "branch": wt.branch, "base_commit": wt.head}

    @app.get("/v1/projects/{pid}/approvals")
    def list_approvals(pid: str, status: str | None = None, inbox: bool | None = None, waiting: bool = False,
                       conn: sqlite3.Connection = Conn):
        """inbox=false leaves out PO questions and proposals (the PO inbox shows them), inbox=true gives only those.
        waiting=true gives only the open ones and the approved merges to retry."""
        _project(conn, pid)
        items = approvals.list_approvals(conn, pid, status, inbox, waiting,
                                         merge_on_github=app.state.flow.merge_on_github)
        return {"items": items,
                "crew_answered": approvals.crew_answered(conn, pid)}

    @app.get("/v1/projects/{pid}/audit")
    def list_audit(pid: str, cursor: int | None = Query(None, ge=0, le=audit.CURSOR_MAX),
                   limit: int = Query(50, ge=1, le=200), conn: sqlite3.Connection = Conn):
        """cursor is an audit row id: sqlite binds it as an int64, so a larger one raises OverflowError (a 500) and a
        negative one can never match. The Query bound turns both into the usual 422."""
        _project(conn, pid)
        items, nxt = audit.list_events(conn, pid, cursor, limit)
        return {"items": items, "nextCursor": nxt}

    @app.get("/v1/projects/{pid}/events")
    def run_events(pid: str, run_id: str | None = None, conn: sqlite3.Connection = Conn):
        """Server-sent events: live run events of the project, optionally one run."""
        _project(conn, pid)
        return StreamingResponse(event_stream(app.state.bus, pid, run_id), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    from moshpit import control_mcp  # imports this module, so it is imported here

    control_mcp.install(app)  # /mcp, before the UI catch-all below

    dist = Path(ui_dist) if ui_dist else default_ui_dist()
    def mount_ui() -> None:  # the built UI, mounted last so it never shadows /v1
        app.mount("/", SpaFiles(directory=dist, html=True), name="ui")

    if (dist / "index.html").is_file():
        mount_ui()
    else:
        no_ui.install(app, dist, mount_ui, own_folder=not ui_dist and bool(os.environ.get("MOSHPIT_UI_DIST")))

    return app
