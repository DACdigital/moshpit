"""Load and validate a project's .moshpit/ folder. Pure file reading, no database."""

import hashlib
import math
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, field_validator

from moshpit import userconfig
from moshpit.gates.engine import STRICTNESS
from moshpit import safe_yaml
from moshpit.safe_read import ReadError, read_text_safe
from moshpit.worktree import check_worktree_dir

SLUG = r"^[a-z0-9][a-z0-9-]*$"
Status = Literal["proposed", "active", "retired"]
GateName = Literal["phase", "spec", "risky", "merge", "budget", "stuck", "role", "question", "proposal", "dependency"]
GateMode = Literal["human", "lead", "reviewer", "auto", "deny"]


class LoadError(Exception):
    """One or more definition files are invalid. `problems` is a list of 'file: message'."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Tools(Strict):
    allow: list[str] = []
    deny: list[str] = []


class Context(Strict):
    warn_at: float = 0.6
    handoff_at: float = 0.75
    max_sessions_per_task: int = 3


class Budget(Strict):
    usd_per_task: float | None = None
    gpu_hours_per_task: float | None = None
    max_turns: int | None = None


class Phase(Strict):
    id: str = Field(pattern=SLUG)
    name: str
    roles: list[str] = []
    outputs: list[str] = []
    exit_gate: Literal["phase", "none"] = "none"


# Agents running at once in one project. Each agent is a Claude Code process with its own worktree, tests and
# dev servers, so memory and CPU of one machine run out long before 30 do. The wizard and the template use this too.
DEFAULT_MAX_AGENTS = 6


class Limits(Strict):
    max_parallel_agents: int = Field(default=DEFAULT_MAX_AGENTS, ge=1)
    queue_at: float = Field(default=0.85, gt=0, le=1)
    share: float = Field(default=1.0, gt=0, le=100)  # weight in the fair share across projects


# A question routed to the lead that the lead has not answered for this long goes to the human (lead.py).
# At most a day: a longer wait would hide a question the crew is blocked on.
DEFAULT_ANSWER_TIMEOUT_MIN = 30


class LeadSettings(Strict):
    avg_context_max: int = Field(default=150_000, gt=0)  # done-check for the lead's average context per call
    answer_timeout_min: int = Field(default=DEFAULT_ANSWER_TIMEOUT_MIN, gt=0, le=1440)  # minutes a question may wait


ProjectType = Literal["generic", "ai", "llm", "integration", "mobile", "small"]


class Overhead(Strict):
    """Overhead on top of the task hours, as a fraction of them. pm and risk may reach 0.30 with big unknowns."""
    pm: float = Field(default=0.20, ge=0, le=0.30)
    qa: float = Field(default=0.15, ge=0, le=0.50)
    risk: float = Field(default=0.15, ge=0, le=0.30)


def _generic() -> list[ProjectType]:
    return ["generic"]


class Discovery(Strict):
    type: list[ProjectType] = Field(default_factory=_generic, min_length=1)  # one id is read as a list of one

    @field_validator("type", mode="before")
    @classmethod
    def _type_list(cls, v):
        return [v] if isinstance(v, str) else v

    @field_validator("type")
    @classmethod
    def _type_once(cls, v):
        return list(dict.fromkeys(v))
    overhead: Overhead = Overhead()
    max_task_hours: float = Field(default=40, gt=0, le=200)


class HygieneSettings(Strict):
    no_ai_attribution: bool | None = None  # None: follow the user config. A merge with such a line is blocked
    ai_attribution: StrictBool | None = None  # None or false: the workers are told to add no such line to their commits


class BranchSettings(Strict):
    """Merged task branches are deleted. `delete_merged: false` counts only with a live decision named in `decision`."""
    delete_merged: bool = True
    decision: str | None = None


class MobileCheck(Strict):
    """The automatic mobile check of frontend tasks (flow/mobilecheck.py)."""
    start_command: str | None = None
    url: str | None = None
    paths: list[str] | None = None
    viewports: list[str] | None = None


class MobileSettings(Strict):
    """The opt-out of the mobile check: it counts only with a decision that says so."""
    required: bool = True
    decision: str | None = None


class ProjectDef(Strict):
    id: str = Field(pattern=SLUG)
    name: str
    main_branch: str = "main"
    worktree_dir: str = ".worktrees"
    setup_command: str | None = None
    test_command: str | None = None
    # outcome review. On by default; TODO: switching it off should need a PO decision (not enforced yet).
    acceptance: bool = True
    acceptance_command: str | None = None
    acceptance_viewports: list[str] | None = None
    task_evidence: bool | None = None  # builders report what they ran; only false switches it off
    agent_browser: bool | None = None  # builders of UI tasks use a browser
    mobile_check: MobileCheck | None = None
    mobile: MobileSettings | None = None
    # Hosts that sandboxed agent Bash may reach. None: moshpit default (package registries and GitHub).
    # [] means no network; approved dependencies are then installed by moshpit (D-29).
    # This and seat_owner are only offers: a person accepts them on the project home (see commands.py).
    sandbox_hosts: list[str] | None = None
    template: str = "default"
    seat_owner: str | None = None  # user id whose Claude seat every agent of the project runs on (see seat.py)
    phases: list[Phase] = Field(min_length=1)
    current_phase: str | None = None
    limits: Limits = Limits()
    discovery: Discovery | None = None
    hygiene: HygieneSettings | None = None
    branches: BranchSettings | None = None
    lead: LeadSettings = LeadSettings()


class AvatarFamily(Strict):
    base: str
    color: str
    glyph: str
    prop: str | None = None  # optional hand-held prop of the avatar (mic, setsquare)


class GateOverride(Strict):
    mode: GateMode
    reviewer_role: str | None = None


class RoleDef(Strict):
    id: str = Field(pattern=SLUG)
    name: str
    label: str
    band_name: str | None = None
    status: Status = "active"
    created_by: str = "moshpit"
    avatar_family: AvatarFamily
    worker: Literal["claude", "local"] = "claude"
    model: str
    purpose: str
    mode: Literal["plan", "build"] = "build"
    tools: Tools = Tools()
    mcp_servers: list[str] = []
    eval_command: str | None = None  # must pass before review (agentic engineer)
    budget: Budget = Budget()
    rule_sets: list[str] = []
    context: Context = Context()
    gates: dict[str, GateOverride] = {}
    prompt: str = ""


class AgentSetup(Strict):
    worker: Literal["claude", "local"] | None = None
    model: str | None = None
    mode: Literal["plan", "build"] | None = None
    tools: Tools | None = None
    mcp_servers: list[str] | None = None
    rule_sets: list[str] | None = None
    budget: Budget | None = None
    context: Context | None = None


class AgentDef(Strict):
    id: str = Field(pattern=r"^A-\d{2,}$")
    stage_name: str
    role: str
    status: Status = "active"
    created_by: str = "moshpit"
    setup: AgentSetup = AgentSetup()
    avatar: dict = {}
    prompt_additions: str = ""


class GateDef(Strict):
    mode: GateMode | None = None
    reviewer_role: str | None = None
    cap: dict[str, float] | None = None
    default: GateMode | None = None  # risky only
    actions: dict[str, GateMode] = {}  # risky only


class GatesFile(Strict):
    autonomy: Literal["supervised", "autonomous"] = "supervised"
    lead_role: str = "lead"
    default: Literal["human", "reviewer", "auto"] = "human"
    gates: dict[GateName, GateDef] = {}
    roles: dict[str, dict[GateName, GateDef]] = {}


GATES_MAX_BYTES = 64 * 1024  # an uncommitted gates.yaml bigger than this is ignored; a real one is a few KiB
_APPLIED_SHOWN = 20  # the note lists at most this many applied groups, the same ceiling as hygiene.display_keys
_APPLIED_LENGTH = 80

# What the note says about an applied rule. Only the gate, the field and a count: no text from the file.
_PHRASE = {
    "mode": lambda n: "mode",
    "default": lambda n: "default",
    "autonomy": lambda n: "autonomy",
    "cap": lambda n: f"{n} cap{'s' if n != 1 else ''}",
    "deny": lambda n: f"{n} deny pattern{'s' if n != 1 else ''}",
    "action": lambda n: f"{n} action rule{'s' if n != 1 else ''}",
}
Applied = tuple[str, str, str]  # (role id or "", gate name or "project", kind): one tightened field


def _rank(mode: GateMode) -> int:
    return STRICTNESS[mode]


def _tighter_mode(base_mode: GateMode, over_mode: GateMode | None, *, risky: bool,
                  over_role: str | None, base_role: str | None) -> GateMode | None:
    """The stricter of two modes, or None when the uncommitted one is not strictly stricter. deny outside the
    risky gate and reviewer without a reviewer_role never pass validation, so they are never taken."""
    if over_mode is None or _rank(over_mode) <= _rank(base_mode):
        return None
    if over_mode == "deny" and not risky:
        return None
    if over_mode == "reviewer" and not (over_role or base_role):
        return None
    return over_mode


def _merge_gate(name: GateName, bd: GateDef | None, od: GateDef, baseline: GateMode,
                applied: list[Applied], scope: str) -> GateDef | None:
    """The tightened rule for one gate position: the base rule with only the strictly stricter fields of the
    uncommitted one added. `baseline` is the mode that applies at this position without the uncommitted rule.
    None when nothing stricter was taken and the base has no rule for this position."""
    risky = name == "risky"
    out = bd.model_copy(deep=True) if bd is not None else GateDef()
    over_mode = (od.default or od.mode) if risky else od.mode
    base_eff = ((bd.default or bd.mode) if risky else bd.mode) if bd is not None else None
    eff = base_eff or baseline
    new_mode = _tighter_mode(eff, over_mode, risky=risky,
                             over_role=od.reviewer_role, base_role=bd.reviewer_role if bd else None)
    if new_mode:
        if risky:
            out.default, out.mode = new_mode, None
        else:
            out.mode = new_mode
        role = od.reviewer_role or (bd.reviewer_role if bd else None)
        out.reviewer_role = role if new_mode == "reviewer" else None
        applied.append((scope, name, "default" if risky and od.default else "mode"))
    caps = dict(out.cap or {})
    for k, v in (od.cap or {}).items():
        if not math.isfinite(v):
            continue  # nan compares false to everything and inf never binds: neither is a cap
        if k not in caps or v < caps[k]:  # a cap the base does not have, or a lower one, is stricter
            caps[k] = v
            applied.append((scope, name, "cap"))
    out.cap = caps or None
    if risky and od.actions:
        eff_default = out.default or out.mode or eff
        actions = dict(out.actions or {})
        for pat, mode in od.actions.items():
            if mode == "reviewer":
                continue  # an action rule carries no reviewer role: that combination never passes validation
            existing = actions.get(pat)
            if _rank(mode) > _rank(eff_default) and (existing is None or _rank(mode) > _rank(existing)):
                actions[pat] = mode  # stricter than the default and than anything the base already has
                applied.append((scope, name, "deny" if mode == "deny" else "action"))
        out.actions = actions
    if bd is None and not (out.mode or out.default or out.cap or out.actions):
        return None
    return out


def _project_baseline(g: GatesFile, name: GateName) -> GateMode:
    d = g.gates.get(name)
    if d is None:
        return g.default
    eff = (d.default or d.mode) if name == "risky" else d.mode
    return eff or g.default  # a gate without an effective mode falls back to the project default, as elsewhere


def _summarise(applied: list[Applied]) -> list[str]:
    """One display line per gate: its name and what was tightened, in counts. Nothing from the file text."""
    groups: dict[tuple[str, str], dict[str, int]] = {}
    for scope, gate, kind in applied:
        kinds = groups.setdefault((scope, gate), {})
        kinds[kind] = kinds.get(kind, 0) + 1
    lines = [f"{f'role {scope} ' if scope else ''}{gate}: {', '.join(_PHRASE[k](n) for k, n in kinds.items())}"
             for (scope, gate), kinds in groups.items()]
    if len(lines) > _APPLIED_SHOWN:
        lines = lines[:_APPLIED_SHOWN] + [f"+{len(lines) - _APPLIED_SHOWN} more"]
    return [line[:_APPLIED_LENGTH] for line in lines]


def merge_tighter(base: GatesFile, over: GatesFile, role_ids: set[str]) -> tuple[GatesFile, list[str]]:
    """The tightened of two gates.yaml models: per field only the strictly stricter value of `over` (the
    uncommitted working-tree copy) is taken; a tie, a looser value or a field without a clear order keeps `base`
    (the defaults). Field order: modes deny > human > lead > reviewer > auto (gates.engine.STRICTNESS), caps
    lower is stricter, an action pattern against the mode that applies to it without the uncommitted rule, a
    role override against the rule that applies without it. autonomy tightens supervised over autonomous;
    lead_role is not a strictness field and keeps the base. A cap that is not a finite number is never taken.
    Returns the merged model and the applied rules as display lines (see _summarise): the gate and the field
    with counts, never text from `over`; at most _APPLIED_SHOWN lines plus a "+N more" entry."""
    applied: list[Applied] = []
    out = base.model_copy(deep=True)
    # The two branches below cannot fire with the production base (GatesFile(): supervised, default human, the
    # strictest of the allowed values). They keep merge_tighter correct for any other base.
    if out.autonomy == "autonomous" and over.autonomy == "supervised":
        out.autonomy = "supervised"
        applied.append(("", "project", "autonomy"))
    if _rank(over.default) > _rank(out.default):
        out.default = over.default
        applied.append(("", "project", "default"))
    for name, od in over.gates.items():
        merged = _merge_gate(name, base.gates.get(name), od, _project_baseline(base, name), applied, "")
        if merged is not None:
            out.gates[name] = merged
    for role, rgates in over.roles.items():
        if role not in role_ids:
            continue  # an unknown role in the untrusted file cannot be validated: never taken
        for name, od in rgates.items():
            bd = (base.roles.get(role) or {}).get(name)
            own = ((bd.default or bd.mode) if name == "risky" else bd.mode) if bd else None
            merged = _merge_gate(name, bd, od, own or _project_baseline(base, name), applied, role)
            if merged is not None:
                out.roles.setdefault(role, {})[name] = merged
    return out, _summarise(applied)


def _lenient_gates(path: Path) -> tuple[GatesFile | None, str]:
    """The working-tree gates.yaml as a model, and the sha256 of the text it came from ("absent" when no text was
    read). The model is None when the file is absent, not a regular file, too big (GATES_MAX_BYTES), unreadable, not
    a mapping, invalid YAML or invalid against the schema. The uncommitted copy is untrusted and optional: any
    failure at all while reading, parsing or building it (a TypeError from a non-string key, a RecursionError from
    deep nesting, ...) means the file is ignored and the defaults stand, so sync never fails because of it."""
    try:
        if not path.is_file():
            return None, "absent"
        text = read_text_safe(path, max_bytes=GATES_MAX_BYTES)
    except Exception:  # untrusted file: nothing may escape
        return None, "absent"
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    try:
        data = yaml.safe_load(text)
        return (GatesFile(**data) if isinstance(data, dict) else None), digest
    except Exception:  # untrusted file: nothing may escape
        return None, digest


class Definition(BaseModel):
    project: ProjectDef
    roles: dict[str, RoleDef]
    agents: dict[str, AgentDef]
    rule_sets: dict[str, str]
    gates: GatesFile
    gate_rules: list[dict] = []
    applied_uncommitted: list[str] = []  # the stricter rules taken from the uncommitted working-tree gates.yaml, as counts
    uncommitted_sha256: str | None = None  # of the text those rules came from; "absent" when none was read
    source_texts: dict[str, str] = {}  # what project.yaml and the role files were parsed from, by path in the repo


def _parse_yaml_text(name: str, text: str) -> dict:
    try:
        data = safe_yaml.read(text)
    except safe_yaml.Unreadable as e:
        raise LoadError([f"{name}: invalid YAML: {e.message}"]) from None
    if not isinstance(data, dict):
        raise LoadError([f"{name}: expected a mapping at the top level"])
    return data


def _read_yaml(path: Path, texts: dict[str, str] | None = None) -> dict:
    try:
        text = read_text_safe(path)
    except ReadError as e:
        raise LoadError([str(e)]) from None
    if texts is not None:
        texts[f".moshpit/{path.name}"] = text
    return _parse_yaml_text(path.name, text)


def _read_front_matter(path: Path, texts: dict[str, str] | None = None) -> tuple[dict, str]:
    try:
        text = read_text_safe(path)
    except ReadError as e:
        raise LoadError([f"{path.parent.name}/{e}"]) from None
    if texts is not None:
        texts[f".moshpit/{path.parent.name}/{path.name}"] = text
    return _front_matter(f"{path.parent.name}/{path.name}", text)


def _front_matter(name: str, text: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        raise LoadError([f"{name}: missing YAML front matter (file must start with ---)"])
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise LoadError([f"{name}: front matter is not closed with ---"])
    try:
        meta = safe_yaml.read(parts[1]) or {}
    except safe_yaml.Unreadable as e:
        raise LoadError([f"{name}: invalid YAML in front matter: {e.message}"]) from None
    if not isinstance(meta, dict):
        raise LoadError([f"{name}: front matter must be a mapping"])
    return meta, parts[2].strip()


def project_from_text(text: str) -> ProjectDef:
    """project.yaml from a text, such as the one a commit holds. Raises LoadError."""
    problems: list[str] = []
    project = _parse(ProjectDef, "project.yaml", _parse_yaml_text("project.yaml", text), problems)
    if problems or project is None:
        raise LoadError(problems)
    return project


def role_from_text(name: str, text: str) -> RoleDef:
    """A role file from a text, checked as `load_definition` checks it. Raises LoadError."""
    meta, prompt = _front_matter(name, text)
    problems: list[str] = []
    role = _parse(RoleDef, name, {**meta, "prompt": prompt}, problems)
    if role and role.id != Path(name).stem:
        problems.append(f"{name}: id '{role.id}' must match the file name")
    if problems or role is None:
        raise LoadError(problems)
    return role


def agent_from_text(name: str, text: str) -> AgentDef:
    """An agent file from a text, checked as `load_definition` checks it. Raises LoadError."""
    meta, prompt = _front_matter(name, text)
    problems: list[str] = []
    agent = _parse(AgentDef, name, {**meta, "prompt_additions": prompt}, problems)
    if agent and agent.id != Path(name).stem:
        problems.append(f"{name}: id '{agent.id}' must match the file name")
    if problems or agent is None:
        raise LoadError(problems)
    return agent


def _fmt(name: str, e: ValidationError) -> list[str]:
    return [f"{name}: {'.'.join(str(p) for p in err['loc']) or '(root)'}: {err['msg']}" for err in e.errors()]


def _parse(model, name: str, data: dict, problems: list[str]):
    try:
        return model(**data)
    except ValidationError as e:
        problems.extend(_fmt(name, e))
    return None


def _gate_rules(g: GatesFile, problems: list[str]) -> list[dict]:
    """Flatten gates.yaml into gate_rule rows. Level follows the resolution order in data-model.md."""
    rules: list[dict] = []

    def add(gate, role, pattern, mode, reviewer, level):
        if mode == "deny" and gate != "risky":
            problems.append(f"gates.yaml: mode deny is only allowed for the risky gate (got {gate})")
        if mode == "reviewer" and not reviewer:
            problems.append(f"gates.yaml: {gate} has mode reviewer but no reviewer_role")
        rules.append({"gate": gate, "role_id": role, "action_pattern": pattern, "mode": mode,
                      "reviewer_role": reviewer, "level": level})

    def walk(gates: dict, role: str | None):
        for gate, d in gates.items():
            if gate == "risky":
                if d.default or d.mode:
                    add(gate, role, None, d.default or d.mode, d.reviewer_role, 3 if role else 4)
                for pattern, mode in d.actions.items():
                    add(gate, role, pattern, mode, None, 1 if role else 2)
            elif d.mode:
                add(gate, role, None, d.mode, d.reviewer_role, 3 if role else 4)

    walk(g.gates, None)
    for role, gates in g.roles.items():
        walk(gates, role)
    return rules


def _attribution_conflict(hygiene: HygieneSettings | None) -> str | None:
    """The two settings have nearly opposite names: both true is said, not settled quietly."""
    if not hygiene or not hygiene.ai_attribution:
        return None
    rule = hygiene.no_ai_attribution
    if rule is False or (rule is None and not userconfig.no_ai_attribution()):
        return None
    where = "this file" if rule else "the user config"
    return ("hygiene.ai_attribution is true (workers add AI attribution to their commits) and hygiene.no_ai_attribution "
            f"is true in {where} (a merge with such a line is blocked): set one of the two to false")


def load_definition(repo: Path | str, gates_source: Callable[[str], str | None] | None = None) -> Definition:
    """`gates_source(main_branch)` gives the text of gates.yaml as committed on main, or None when main has never
    had the file: then the default rules apply and only the stricter rules of the uncommitted working-tree copy
    are taken, listed in `applied_uncommitted`. It raises LoadError when main cannot be read. Without a
    `gates_source` the working tree is read (tools that have no database)."""
    root = Path(repo) / ".moshpit"
    if not root.is_dir():
        raise LoadError([f".moshpit: folder not found in {repo}"])
    problems: list[str] = []

    def guarded(fn, *a):
        try:
            return fn(*a)
        except LoadError as e:
            problems.extend(e.problems)
        return None

    project = gates = None
    texts: dict[str, str] = {}
    if not (root / "project.yaml").is_file():
        problems.append("project.yaml: file not found")
    else:
        data = guarded(_read_yaml, root / "project.yaml", texts)
        if data is not None:
            project = _parse(ProjectDef, "project.yaml", data, problems)
            if project and (why := check_worktree_dir(repo, project.worktree_dir)):
                problems.append(f"project.yaml: worktree_dir: {why}")
            if project and (why := _attribution_conflict(project.hygiene)):
                problems.append(f"project.yaml: {why}")
    committed = None
    unreadable = False
    uncommitted_gates: GatesFile | None = None
    uncommitted_sha256: str | None = None
    try:
        committed = gates_source(project.main_branch) if gates_source and project else None
    except LoadError as e:  # main cannot be read: never fall back to the working tree
        problems.extend(e.problems)
        unreadable = True
    if unreadable:
        pass
    elif gates_source and committed is None and project:
        # Main has never committed the file. The working-tree copy can be written by an agent, so it is read
        # only for its stricter rules: merge_tighter below, once the roles are known, takes per field what
        # makes gates stricter and leaves the defaults for everything else.
        gates = GatesFile()
        uncommitted_gates, uncommitted_sha256 = _lenient_gates(root / "gates.yaml")
    elif committed is None and not (root / "gates.yaml").is_file():
        problems.append("gates.yaml: file not found")
    else:
        data = guarded(_parse_yaml_text, "gates.yaml", committed) if committed is not None \
            else guarded(_read_yaml, root / "gates.yaml")
        if data is not None:
            gates = _parse(GatesFile, "gates.yaml", data, problems)

    roles: dict[str, RoleDef] = {}
    for f in sorted((root / "roles").glob("*.md")):
        fm = guarded(_read_front_matter, f, texts)
        if fm:
            r = _parse(RoleDef, f"roles/{f.name}", {**fm[0], "prompt": fm[1]}, problems)
            if r:
                if r.id != f.stem:
                    problems.append(f"roles/{f.name}: id '{r.id}' must match the file name")
                roles[r.id] = r

    applied: list[str] = []
    if uncommitted_gates is not None:
        assert gates is not None  # the never-committed branch above always builds the default model
        gates, applied = merge_tighter(gates, uncommitted_gates, set(roles))

    agents: dict[str, AgentDef] = {}
    for f in sorted((root / "agents").glob("*.md")):
        fm = guarded(_read_front_matter, f)
        if fm:
            a = _parse(AgentDef, f"agents/{f.name}", {**fm[0], "prompt_additions": fm[1]}, problems)
            if a:
                if a.id != f.stem:
                    problems.append(f"agents/{f.name}: id '{a.id}' must match the file name")
                agents[a.id] = a

    rule_sets: dict[str, str] = {}
    for f in sorted((root / "rules").glob("*.md")):
        try:
            rule_sets[f.stem] = read_text_safe(f).strip()
        except ReadError as e:
            problems.append(f"rules/{e}")

    if problems:
        raise LoadError(problems)
    assert project and gates
    _check_refs(project, roles, agents, rule_sets, gates, problems)
    rules = _gate_rules(gates, problems)
    if problems:
        raise LoadError(problems)
    return Definition(project=project, roles=roles, agents=agents, rule_sets=rule_sets,
                      gates=gates, gate_rules=rules, applied_uncommitted=applied,
                      uncommitted_sha256=uncommitted_sha256, source_texts=texts)


def _check_refs(project, roles, agents, rule_sets, gates, problems):
    ids = [p.id for p in project.phases]
    if len(set(ids)) != len(ids):
        problems.append("project.yaml: phase ids must be unique")
    if project.current_phase and project.current_phase not in ids:
        problems.append(f"project.yaml: current_phase '{project.current_phase}' is not a phase")
    for p in project.phases:
        for r in p.roles:
            if r not in roles:
                problems.append(f"project.yaml: phase '{p.id}' uses unknown role '{r}'")
    for r in roles.values():
        for rs in r.rule_sets:
            if rs not in rule_sets:
                problems.append(f"roles/{r.id}.md: unknown rule set '{rs}'")
    names: dict[str, str] = {}
    for a in agents.values():
        if a.role not in roles:
            problems.append(f"agents/{a.id}.md: unknown role '{a.role}'")
        for rs in a.setup.rule_sets or []:
            if rs not in rule_sets:
                problems.append(f"agents/{a.id}.md: unknown rule set '{rs}'")
        if a.stage_name in names:
            problems.append(f"agents/{a.id}.md: stage_name '{a.stage_name}' already used by {names[a.stage_name]}")
        names[a.stage_name] = a.id
    if gates.lead_role not in roles:
        problems.append(f"gates.yaml: lead_role '{gates.lead_role}' is not a role")
    for role in gates.roles:
        if role not in roles:
            problems.append(f"gates.yaml: roles.{role} is not a role")
