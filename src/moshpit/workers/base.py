"""Worker adapter interface and normalized events (docs/spec/worker-adapter.md)."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, AsyncIterator, Literal, Protocol

from moshpit.workers.readonly import DEFAULT_PROGRAMS

Mode = Literal["plan", "build"]


class UnknownRequest(Exception):
    """answer() got a request id that is unknown or already answered."""


@dataclass
class Seat:
    user_id: str
    config_dir: str | None
    auth: Literal["seat", "api_key", "none"] = "seat"


@dataclass
class Budget:
    max_usd: float | None = None
    max_gpu_seconds: int | None = None
    max_tokens: int | None = None


@dataclass
class RunSpec:
    run_id: str
    agent_id: str
    workdir: str
    prompt: str
    system_append: str
    model: str
    mode: Mode
    allowed_tools: list[str] = field(default_factory=list)
    disallowed_tools: list[str] = field(default_factory=list)
    max_turns: int | None = None
    budget: Budget = field(default_factory=Budget)
    env: dict[str, str] = field(default_factory=dict)
    resume_session_id: str | None = None
    seat: Seat | None = None
    timeout_s: int | None = None
    # The in-process moshpit MCP server for this run, and the extra servers the role may use.
    moshpit_server: Any = None
    mcp_servers: dict[str, Any] = field(default_factory=dict)
    # Cumulative cost already counted for this session (the CLI total is per session).
    cost_baseline_usd: float = 0.0
    # The source fetcher only: the read rules of the project's source kinds (workers/connectors.Rule).
    # When set, the seat's claude.ai connectors load; the adapter allows only these read tools and
    # denies every other connector tool and every other MCP server. None: full MCP isolation.
    connectors: tuple | None = None
    # The only tools the run has: built-in tools are not loaded and every other call is denied. None: no such limit.
    only_tools: tuple[str, ...] | None = None
    # Paths the run must not read: moshpit itself, its data, other projects (runs/manager.deny_read).
    # The read tools are held to the workdir and `scratch` anyway; this also covers Bash through the CLI sandbox.
    deny_read: tuple[str, ...] = ()
    # Hosts sandboxed Bash may reach; None: the moshpit default (D-29).
    sandbox_hosts: tuple[str, ...] | None = None
    # The run works in the project's main checkout (no task worktree): phase, planning and lead runs. They change
    # files only through moshpit tools; Bash that writes and the edit tools are refused.
    main_checkout: bool = False
    # Read-only roles: the programs a rejected command may use and still reach the human gate (workers/readonly
    # `listed_only`); the run manager loads them from its data dir.
    read_programs: frozenset[str] = DEFAULT_PROGRAMS
    # The run's own TMPDIR (runs/scratch.py). Its parent holds the other runs' folders, which the run cannot read.
    scratch: str | None = None
    # UV_CACHE_DIR of the run (runs/uvcache.py): its task's cache, or one inside `scratch`. `closed_roots` holds the
    # other folders of moshpit the run cannot read; its own `scratch` and `uv_cache` stay open inside them.
    uv_cache: str | None = None
    closed_roots: tuple[str, ...] = ()
    read_paths: tuple[str, ...] = ()  # what the operator opens to Bash besides: `sandbox.read_paths` of the user config
    repo: str | None = None  # the project's main checkout: no tool inside it is opened to Bash
    main_branch: str = "main"  # the project's, for texts that name it
    task_root: str = ".worktrees"  # the top folder of the project that holds the task folders
    ai_attribution: bool = False  # the CLI adds its Co-Authored-By and session lines to commits and PR texts


@dataclass
class RunHandle:
    run_id: str
    session_id: str | None
    pid: int | None = None


@dataclass
class SessionRef:
    session_id: str
    workdir: str


@dataclass
class AuthStatus:
    ok: bool
    method: str | None = None
    detail: str = ""
    sign_in: str = ""  # the shell command that signs this seat in: for the server's terminal, it names paths


@dataclass
class Decision:
    allow: bool
    message: str | None = None
    updated_input: dict | None = None
    remember: bool = False


@dataclass
class WorkerEvent:
    """kind: started, assistant_text, tool_call, tool_result, permission_request, question,
    usage, call_usage, rate_limit, turn_end, finished, error. `data` holds the kind-specific fields."""
    run_id: str
    seq: int
    ts: str
    kind: str
    data: dict = field(default_factory=dict)


class WorkerAdapter(Protocol):
    name: str

    async def check(self, seat: Seat | None) -> AuthStatus: ...
    async def start(self, spec: RunSpec) -> RunHandle: ...
    async def resume(self, ref: SessionRef, spec: RunSpec) -> RunHandle: ...
    async def send(self, handle: RunHandle, text: str) -> None: ...
    async def answer(self, handle: RunHandle, request_id: str, decision: Decision) -> None: ...
    async def interrupt(self, handle: RunHandle) -> None: ...
    async def stop(self, handle: RunHandle, reason: str = "stopped") -> None: ...
    def events(self, handle: RunHandle) -> AsyncIterator[WorkerEvent]: ...
    async def held(self, *folders: str) -> bool: ...


class GateClient(Protocol):
    """The wiring point to the gate engine (src/moshpit/gates/).

    gate_point: "spec" (ExitPlanMode), "risky" (tool call), "stuck" (question or stuck task),
    "role" (propose role).
    action: what is asked, for example {"tool": "Bash", "input": {...}} or {"question": ...}.
    context: {"project_id", "run_id", "agent_id", "task_id", "request_id"}.
    request_decision waits until the gate has decided (it may create an approval and wait for
    the decision). For a question the answer text is in decision.updated_input["answer"].
    """

    async def request_decision(self, gate_point: str, role: str, action: dict,
                               context: dict) -> Decision: ...

    async def decide(self, approval_id: str, decision: str, reason: str, decided_by: str, *,
                     project_id: str, inside_scope: bool | None = None,
                     to_person: bool = False, seen: dict[str, str] | None = None,
                     until: str | None = None) -> dict:
        """Lead agent decision on an open approval (moshpit_decide). `decided_by` is the lead agent id.
        Only the lead's own run calls this; the public HTTP API cannot decide as the lead. `seen`: the fingerprint of
        the documents the lead read, to approve the Discovery gate."""
        ...

    async def escalate(self, approval_id: str, reason: str, decided_by: str, *, project_id: str,
                       plain: dict | None = None) -> dict:
        """Lead agent hands an open approval to the human (moshpit_escalate). `plain`: the question, why, options and
        what each option does, written again for the person who reads it."""
        ...

    async def answer(self, approval_id: str, answer: str, reason: str, decided_by: str, *,
                     project_id: str) -> dict:
        """Lead agent answers an open question approval (moshpit_answer)."""
        ...


class UnwiredGate:
    """Default until the gate engine is wired: refuses everything, so nothing runs unchecked."""

    async def request_decision(self, gate_point: str, role: str, action: dict,
                               context: dict) -> Decision:
        return Decision(False, "The gate engine is not wired yet; refused.")

    async def decide(self, approval_id: str, decision: str, reason: str, decided_by: str, *,
                     project_id: str, inside_scope: bool | None = None,
                     to_person: bool = False, seen: dict[str, str] | None = None,
                     until: str | None = None) -> dict:
        raise RuntimeError("The gate engine is not wired yet.")

    async def escalate(self, approval_id: str, reason: str, decided_by: str, *, project_id: str,
                       plain: dict | None = None) -> dict:
        raise RuntimeError("The gate engine is not wired yet.")

    async def answer(self, approval_id: str, answer: str, reason: str, decided_by: str, *,
                     project_id: str) -> dict:
        raise RuntimeError("The gate engine is not wired yet.")


if TYPE_CHECKING:
    # The test fake is held to this protocol: one typed assignment that mypy checks, so `mypy src` - the
    # run CI and prepush do - fails when FakeGate differs from GateClient. They type-check src only and
    # the workflows stay as they are, so the assignment lives in a file they check. When it fails, add
    # the missing method to the fake in tests/run_env.py.
    from tests.run_env import FakeGate

    _fake_gate_satisfies_protocol: GateClient = FakeGate()
