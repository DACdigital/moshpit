// Typed client for the moshpit API (/v1). Shapes follow docs/m4/spec.md and the backend routes.
// A 404 on a spec endpoint that is not built yet shows up as ApiError with status 404 (see isMissing).

export class ApiError extends Error {
  status: number
  code: string
  details: string[]
  constructor(status: number, code: string, message: string, details: string[] = []) {
    super(message)
    this.status = status
    this.code = code
    this.details = details
  }
}

/** An approval was saved while the person's stop holds; the detail is the line to show. */
export const STOPPED_EVENT = 'moshpit:stopped'

/** False on a phone. On the computer itself moshpit is opened by a loopback address and needs no sign-in. */
export const ON_COMPUTER = ['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname)

/** The server does not know this phone (any more): the page asks for a new sign-in. */
export const SIGNED_OUT_EVENT = 'moshpit:signed-out'
const NOT_SIGNED_IN = 'PHONE_NOT_SIGNED_IN'

/** The second secret of a signed-in phone, sent with each write. Not a cookie: a browser sends cookies to every port
 *  of a computer, and this storage belongs to moshpit's port alone. Without storage it lasts as long as the page. */
const KEY = 'moshpit-phone-key'
let keyInPage: string | null = null
export const phoneKey = (): string | null => { try { return localStorage.getItem(KEY) } catch { return keyInPage } }
export function keepPhoneKey(key: string | null) {
  keyInPage = key
  try { if (key) localStorage.setItem(KEY, key); else localStorage.removeItem(KEY) } catch { /* kept in the page */ }
}

export const isMissing = (e: unknown): boolean =>
  e instanceof ApiError && (e.status === 404 || e.status === 405) && (e.code === 'HTTP_404' || e.code === 'HTTP_405')

async function req<T>(method: string, path: string, body?: unknown, raw?: BodyInit, headers?: Record<string, string>, signal?: AbortSignal): Promise<T> {
  const key = method === 'GET' ? null : phoneKey()
  const init: RequestInit = { method, headers: { ...(headers || {}), ...(key ? { 'X-Moshpit-Phone-Key': key } : {}) } }
  if (signal) init.signal = signal
  if (raw !== undefined) init.body = raw
  else if (body !== undefined) {
    init.body = JSON.stringify(body)
    ;(init.headers as Record<string, string>)['Content-Type'] = 'application/json'
  }
  let res: Response
  try {
    res = await fetch(path, init)
  } catch {
    throw new ApiError(0, 'NETWORK', 'Cannot reach the moshpit backend. Is `moshpit serve` running?')
  }
  const text = await res.text()
  let data: any = null
  try {
    data = text ? JSON.parse(text) : null
  } catch {
    data = null
  }
  if (!res.ok) {
    const err = data?.error
    if (err?.code === NOT_SIGNED_IN) window.dispatchEvent(new Event(SIGNED_OUT_EVENT))
    if (err) throw new ApiError(res.status, err.code || `HTTP_${res.status}`, err.message || res.statusText, err.details || [])
    throw new ApiError(res.status, `HTTP_${res.status}`, data?.detail ? String(data.detail) : res.statusText)
  }
  return data as T
}

const get = <T>(p: string, signal?: AbortSignal) => req<T>('GET', p, undefined, undefined, undefined, signal)
const post = <T>(p: string, b?: unknown, signal?: AbortSignal) => req<T>('POST', p, b ?? {}, undefined, undefined, signal)
const put = <T>(p: string, b?: unknown) => req<T>('PUT', p, b ?? {})
const patch = <T>(p: string, b?: unknown) => req<T>('PATCH', p, b ?? {})
const q = (o: Record<string, string | number | undefined | null>) => {
  const s = Object.entries(o).filter(([, v]) => v !== undefined && v !== null && v !== '').map(([k, v]) => `${k}=${encodeURIComponent(String(v))}`).join('&')
  return s ? `?${s}` : ''
}
const P = (pid: string) => `/v1/projects/${encodeURIComponent(pid)}`
const promptPath = (pid: string, kind: string, id: string) => `${P(pid)}/prompts/${kind}/${encodeURIComponent(id)}`

// ---- types ---------------------------------------------------------------------------------

export type Challenge = { verdict?: 'ok' | 'concerns' | string; text?: string }
export type Autonomy = 'supervised' | 'autonomous'

export interface PhaseInfo { id: string; name: string; fun?: string; status?: 'done' | 'active' | 'todo' | string }
export interface Progress { done: number; total: number; label?: string }
/** Scenarios of an earlier item that a refused merge check named. */
export type WaiveReason = 'broke' | 'red' | 'not_run'
export interface Waivable { item: string; reason: WaiveReason; scenarios: string[] }
/** Why the merge check did not pass a scenario, as a person reads it. */
export const WAIVE_REASON: Record<WaiveReason, string> = { broke: 'broken by this change', red: 'already failing on main', not_run: 'could not run' }

export interface Round {
  number: number; status: 'questions' | 'sign' | 'design' | 'plan' | 'closed'; mid: string; name: string; goal: string
  features: string[]; delivers: string | null; screens: boolean; built: string[]; sections: number
  changes: { section: string; title: string; doc: string; was: string; text: string }[]
  card: { id: string; mode: string } | null; working: string | null; stopped: string | null; why: string | null; meanwhile: string | null
}
export interface NextAction {
  kind: string; title: string; detail?: string; screen: string | null; count?: number; primary: string | null; item?: string; retry_task?: string; restart_task?: string; replan?: boolean; waivable?: Waivable[]; retry_item?: string; waive_item?: string
  do?: 'plan' | 'plan_more' | 'dispatch' | 'sync' | 'spec_gate' | 'start_milestone'  // what the card's button does itself
  on_break?: boolean  // a wait while nothing runs: the home page's small line says "On a break", not "The band is playing"
}
export interface StalledTask { id: string; title: string; status: string; minutes: number; hint: string }
export type Unchecked = { text: string; crew: boolean }

/** All tasks are done: what was built, what the lead decided, and the accepted start command to copy. */
export interface Done {
  tasks: { id: string; title: string; pr_number: number | null; pr_url: string | null }[]
  decisions: { id: string; question: string; answer: string }[]  // the lead's, newest first
  signed: string[]; try_it: TryIt | null
}

export interface TryIt { command: string; address: string | null; folder: string }

/** Why an approved task is not merged on GitHub; `try_again`: moshpit stopped and a person can ask once more. */
export interface MergeWait { text: string; try_again: boolean }

export interface Next {
  phase: string; phases: PhaseInfo[]; progress: Progress; action: NextAction; waiting_on?: string
  done?: Done | null
  stalled?: StalledTask[]
  not_pushed?: { id: string; title: string; text: string }[]  // the last push of the task branch did not happen
  merge_waits?: ({ id: string; title: string } & MergeWait)[]  // approved tasks that are not merged on GitHub yet
  pr_note?: string | null  // supervised, and autonomous mode would open pull requests
  unchecked?: Unchecked[]  // merges without an acceptance check
  github_main?: { ahead: number | null; looked?: boolean } | null  // null: the project is not on GitHub
}
export interface OverviewProject {
  /** The line to show while the person's stop holds. */
  stopped?: string | null
  id: string; name: string; phase: string; phases: PhaseInfo[]; progress: Progress
  waiting_on?: string | null
  pending_approvals: number; waiting_approvals?: number; waiting_questions?: number; waiting_proposals?: number
  agents_running: number; agents_waiting?: number; agents_paused?: number
  agents_idle?: number; agents_queued?: number; agents_total: number; autonomy: Autonomy; next: NextAction
}
export interface MeterWindow { utilization?: number; resets_at?: number | string | null; [k: string]: unknown }
export interface MeterSeat { seat: string; five_hour?: MeterWindow | number | null; seven_day?: MeterWindow | number | null; paused_until?: number | null; updated_at?: number | string | null; source?: string; age_s?: number | null; stale?: boolean; restored?: boolean; metering?: boolean; polled_at?: number | null; poll_error?: string | null; stale_after_s?: number }
export interface SandboxStatus { ok: boolean; missing: string[]; notes?: string[]; message: string | null }
export interface Overview {
  projects: OverviewProject[]; meter?: MeterSeat[]; queue?: { cap: number | null; running: number; split?: { project_id: string; running: number; of: number; share: number }[] }; sandbox?: SandboxStatus; version?: string; settings_problem?: string | null
  not_started?: { id: string; name: string }[]  // folders that were looked at and have not started yet
}
export interface ProjectRow { id: string; name: string; repo_path: string; current_phase: string; synced_commit?: string }

export interface AvatarParts { base?: string; color?: string; glyph?: string; prop?: string; family?: string; seed?: number }
export interface Role {
  id: string; name: string; label: string; band_name?: string | null; status: string; avatar_family: AvatarParts | string
  worker: string; model: string; purpose: string; mode: string; gates?: Record<string, unknown>
}
export interface Agent {
  id: string; role_id: string; stage_name: string; def_status: string; avatar: { seed?: number } & AvatarParts
  status: string; silent?: string | null; step?: string | null; task_id?: string | null; started_at?: string | null; ended_at?: string | null; model?: string | null; runs_on?: string; worker?: string | null
}
export interface AgentDetail {
  id: string; stage_name: string; status: string; step: string | null; role: { id: string; name: string; purpose: string; model: string }
  model: string; seat: string; mode: string; tools: { allow: string[]; deny: string[]; added: string[] }
  mcp_servers: string[]; limits: Record<string, number>
  worktree: { task_id: string; branch: string; path: string | null } | null
  session: { run_id: string; id: string | null; status: string; started_at: string; ended_at: string | null } | null
  prompt: { role: string; additions: string; rules: { id: string; body: string }[]; system: string }
}
export type PromptKind = 'role' | 'agent'
export type ReviewPeriod = '7d' | '30d' | 'since' | 'all'
export type Mvp = { agent: string; reasons: { text: string; evidence: string[] }[] } | { none: string }
export interface ReviewHead {
  id: string; subject: string; period: ReviewPeriod; state: 'running' | 'done' | 'too_few' | 'failed'
  run_id: string | null; created_at: string
}
export type ReviewListed = ReviewHead & { summary: string | null; mvp: Mvp | null; open: number; accepted: number; rejected: number }
export interface ReviewSuggestion { agent: string; count: number; since_last: boolean }
export interface ReviewProposal {
  agent: string; kind: 'role_text' | 'agent_text' | 'model' | 'task_mix' | 'none'; text: string | null; reason: string
  state: 'open' | 'accepted' | 'rejected'; approval_id: string | null; gate: 'waiting' | 'applied' | 'refused' | 'undone' | null
}
/** The last applied change of one agent and its number over the tasks done since: `early` when too few tasks
 *  were done since the change for a number; a `before` or `after` of null says the figure was not there. */
export interface ReviewChange {
  agent: string; kind: 'role_text' | 'agent_text' | 'model' | 'task_mix'; target: 'first_pass' | 'review_rounds' | 'test_fail_rate' | 'stuck'
  before: number | null; after: number | null; early: boolean
}
export type ReviewSection = 'great' | 'problems'
export interface ReviewItem { agent: string; title: string; text?: string; why?: string; evidence: string[]; proposal: ReviewProposal | null }
export interface ReviewFigures {
  tasks_done: number; first_pass: number | null; review_rounds: number | null; test_fail_rate: number | null; stuck: number; merge_fails?: number; stopped?: number  // not in older reviews
}
export type Review = ReviewHead & {
  numbers: { now: { agents: Record<string, ReviewFigures>; questions?: { to_person: number; waited_seconds: number } }; before: { agents: Record<string, ReviewFigures> } | null }
  report: { summary: string; mvp: Mvp | null; great: ReviewItem[]; problems: ReviewItem[] } | null
  evidence: { id: string; text: string; link: string }[]
  last_change: ReviewChange[] | null
}
/** A text a person can edit. `text` and `base` are null when it cannot be edited here; `problem` says why. A `problem`
 *  beside a text: the agents still run an older one. */
export interface PromptView {
  kind: PromptKind; id: string; name: string; text: string | null; base: string | null; problem: string | null
  agents: { id: string; stage_name: string }[]; template: string | null
  history: { commit: string; at: string; who: string | null; proposed_by: string | null; reason: string | null; text: string | null }[]
}
export interface CreateAgentBody { role: string; stage_name: string; model?: string; seed?: number; prompt_additions?: string }
export interface GateRule { level: string; gate: string; [k: string]: unknown }
export type SeatName = 'label' | 'po' | 'tech_lead' | 'delivery'
export interface SeatHolder { kind: 'human' | 'agent' | 'external' | 'moshpit' | null; name: string | null; role: string | null; source: 'configured' | 'default' }
export interface ProjectDetail {
  stopped?: string | null
  id: string; name: string; repo_path: string; current_phase: string; autonomy: Autonomy; share?: number
  max_parallel_agents: number; phases: { id: string; name: string; position: number; roles: string[]; outputs: string[]; exit_gate?: string }[]
  seat_owner?: { id: string; name: string }; seat_waiting?: string | null; seats?: Record<SeatName, SeatHolder>; config_error?: string | null; remote_token?: boolean; gates_uncommitted?: string | null; push_note?: string | null; model_note?: string | null; lfs_note?: string | null; review_note?: string | null
  roles: Role[]; agents: Agent[]; gate_rules: GateRule[]; rule_sets: { id: string }[]; lead_role?: string; default_gate_mode?: string
}
export interface CompareRow {
  agent: { id: string; stage_name: string; avatar: { seed?: number } }
  runs: number; tasks_done: number; tasks_open: number; first_pass: number | null; test_fail_rate: number | null
  stuck: number; cost_usd: number; cost_per_done_usd: number | null; median_run_min: number | null
}
export interface Compare { role: string; roles: string[]; agents: CompareRow[] }
export type TimePeriod = '24h' | '7d' | '30d' | 'all'
export interface TimeFigures {
  kinds: Record<string, number>; by_work: Record<string, number>; run_seconds: number; agent_seconds: number
  tasks_done: number; median_task_seconds: number | null
}
export interface TimeStats {
  running: number; roles: string[]; crew: TimeFigures
  agents: (TimeFigures & {
    agent_id: string; name: string | null; role_id: string | null; reviewed_tasks: number
    review_rounds: number | null; first_pass: number | null; tokens_in: number | null; tokens_out: number | null
  })[]
  previous: { crew: TimeFigures } | null
}
export interface TaskTimes { state: 'merged' | 'open' | 'end_unknown' | 'no_data'; started: string | null; merged: string | null; parts: Record<string, number> | null }

export interface Approval {
  id: string; gate: string; title: string; task_id?: string | null; agent_id?: string | null; run_id?: string | null
  payload: Record<string, any>; configured_mode: string; mode: string; status: string; decided_by?: string | null
  decider_kind?: string | null; decision_note?: string | null; escalated: number; answer?: unknown; created_at: string; decided_at?: string | null
  effects?: Record<string, unknown>  // only in the reply to a decision
  decision_warning?: string | null  // a step after the decision failed (note, cover entry, accepted file) or its merge did not happen; no path
  merge_retry?: boolean  // the approved merge did not happen and can be tried again
  merge_wait?: MergeWait  // the merge on GitHub waits or stopped
  asker_gone?: boolean  // an open question whose asking run has ended
  card?: ChatCardView  // a proposal that is a card of the chat, in the PO inbox
}
export interface Decision {
  id: string; question: string; answer: string; kind?: string; asked_by?: string; by?: string; approval_id?: string | null
  context?: string; replaced_by?: string | null; replaces?: string | null; note?: string; lead?: boolean; covers?: string; replan?: string; followup?: string
}
export interface ScenarioView {
  id: string; title: string; covers: number[]; given: string; when: string; then: string
  status: 'pass' | 'fail' | 'not-run'; run?: string | null; ran_at?: string | null; message?: string | null; task_id?: string | null
  evidence: { screenshot: string[]; video: string[]; trace: string[] }
  by_viewport?: Record<string, { screenshot: string[]; video: string[]; trace: string[] }>
}
export type RoadmapBlocker = { kind: 'item' | 'human' | 'stuck' | 'question'; ref: string; text: string }
export type RoadmapItem = {
  id: string; title: string; priority: number; status: string; after: string[]; human_step: boolean
  blocked_by: RoadmapBlocker[]; tasks_done: number; tasks_total: number; scenarios: { pass: number; fail: number; not_run: number }
  in_loop: boolean; criteria: RoadmapCriterion[]; tasks: RoadmapTask[]
}
export type RoadmapCriterion = { n: number; name: string | null; text: string; scenarios: { pass: number; fail: number; not_run: number } }
export type RoadmapTask = {
  id: string; title: string; status: string; covers: number[] | null; waits_for: string[]; started_at: string | null; ended_at: string | null
}
export type RoadmapPhase = {
  id: string; name: string; position: number; lane: 'now' | 'next' | 'later' | 'done'; after: string[]; blocked_by: RoadmapBlocker[]
  progress: { tasks_done: number; tasks_total: number; scenarios_pass: number; scenarios_total: number; pct: number }
  items: RoadmapItem[]
  /** Kept for later: no items and no tasks yet. */
  future: boolean; goal?: string | null; features?: string[]
  /** A person's go-ahead for the lead to start it holds. */
  go_ahead?: boolean
}
export type ReorderBody = { kind: 'milestone' | 'item'; id: string; position: number; reason: string }
export type FutureBody = { name: string; goal: string; features: string[] }
/** The architect's draft from discovery, as plain-text blocks. Only present while the planner has no roadmap. */
export type RoadmapDraft = { blocks: { kind: 'heading' | 'bullet' | 'paragraph'; text: string }[] }
/** The architect's structured draft (agent text: show it as text only). Preferred over `draft` when present. */
export type RoadmapDraftItem = {
  id: string; title: string; size: 'S' | 'M' | 'L'; exit_check: string; after: string[]; epics: string[]
}
export type RoadmapDraftPhase = {
  id: string; name: string; goal: string; exit_check: string; after: string[]; items: RoadmapDraftItem[]
}
export type RoadmapDraftStructured = { phases: RoadmapDraftPhase[] }
export type RoadmapView = {
  acceptance_on?: boolean; came_with_code?: boolean; phases: RoadmapPhase[]; draft?: RoadmapDraft | null; draft_structured?: RoadmapDraftStructured | null
}
/** One line of the "What's built" page a direction was read from. */
export type DirectionsSource = { id: string; text: string; by: string }
/** One direction the lead proposed, or one milestone split out of a person's wish. */
export type DirectionItem = { name: string; goal: string; features: string[]; sources: DirectionsSource[] }
/** The "Where next?" question and answer: the request open or answered, the person's wish if any, what the lead
 * proposed, and `failed` with its `reason` when the lead could not answer. A project that was never asked has a null
 * request, an empty wish and no directions. */
export type DirectionsView = { request: string | null; wish: string; answered: boolean; failed: boolean; reason: string; directions: DirectionItem[] }

export interface OrderRow {
  id: string; title: string; place: number; functionality: string; milestone: string
  lane: RoadmapPhase['lane'] | ''; state: 'being built' | 'review' | 'stuck' | 'ready' | 'waiting'; why: string; running: boolean
}
export interface OrderList { version: number; tasks: OrderRow[] }
export type TaskMove = { task: string; before: string | null; version: number; both: boolean; reason: string }

/** What the builder of a task said it ran, checked against the run log. */
export interface BrowserStep { action?: string; path?: string; target?: string; size?: string; call: 'worked' | 'failed' | 'no result' }
export interface TaskEvidence {
  browser?: BrowserStep[]
  browser_left_out?: number
  browser_mark?: string
  error?: string
  summary?: string
  no_pictures?: boolean
  no_runtime_change?: string
  scenarios?: { title: string; command: string; result: string; note: string; output: string; marks: string[] }[]
}
/** moshpit's own pictures of a task: the record of the latest result, null when there is none. */
export interface TaskPictures {
  kind: string; commit: string; at: string; reason?: string | null; old_packages?: boolean
  shots: { file: string; page: string; reached: string; size: string }[]
}
export interface AcceptanceItem {
  item_id: string; status: string; path?: string | null; uncovered: number[]; no_criteria: boolean; note?: string | null
  approval_id?: string | null; test_task_id?: string | null; test_task_status?: string | null; warning?: string | null; merge_waits?: boolean
  totals: { pass: number; fail: number; not_run: number }; scenarios?: ScenarioView[]
}
export interface SpecReviewItem {
  approval_id: string; title: string; task_id?: string | null; item_id?: string | null; changed: boolean; held_tasks: string[]; kind?: string | null
  plain?: Record<string, unknown> | null; mode: string; configured_mode: string
  spec_path?: string | null; created_at: string; diff: string
}
export interface Inbox { questions: Approval[]; proposals: Approval[]; decisions: Decision[]; open: number; blocking: number }
export interface AdvisorTrigger { key: string; kind: string; reason: string; run_id?: string | null; fired_at: string }
export interface AdvisorState {
  run_id: string | null; triggers: AdvisorTrigger[]; proposals: (Approval & { applied?: boolean })[]
  spend: { used_usd: number; budget_usd: number; ratio: number }
  report?: AdvisorReport | null
}
export interface AdvisorReport { read: Record<string, string>; checklist: Record<string, string>; summary: string; proposals: number; at: string; agent_id: string }
export interface AuditEvent { id: number; ts: string; actor_type: string; actor_id: string; action: string; object_type: string; object_id: string; detail: Record<string, any> }

export interface RunSummary { task_id?: string | null; id: string; agent_id: string; status: string; state?: string; silent?: string | null; mode?: string; context_used?: number | null; context_tokens?: number | null; context_window?: number | null; context_label?: string | null; context_age_s?: number | null; started_at?: string; ended_at?: string | null; position?: number; exit_reason?: string | null; calls?: number; tokens_in?: number; tokens_out?: number; avg_context?: number; max_context?: number; tokens_per_s?: number | null }
export interface RunEvent { seq: number; ts: string; kind: string; payload: Record<string, any>; run_id?: string; project_id?: string }
export interface RunDetail extends RunSummary { events: RunEvent[]; cost_estimate_usd_micro?: number; context_peak?: number | null; context_peak_tokens?: number | null; context_peak_label?: string | null }

export interface Section { section: string; title: string; text: string; complete: boolean; required: boolean; updated_at?: string | null; doc?: string }
export interface DocBlock { sections: Section[]; required_total: number; required_complete: number }
export interface EstimateTask { id: string; title: string; role: string; hours: number; priority: string; input?: string; output?: string; refs?: string[]; blocker?: string | null; assumption?: string | null }
export interface EstimateEpic { id: string; title: string; conditional?: boolean; tasks: EstimateTask[] }
export interface Estimate { epics: EstimateEpic[]; totals?: Record<string, any>; problems?: string[] }
export interface SessionInfo { id: string; title: string | null; started: string | null; ended: string | null; branch: string | null; bytes: number; live: boolean }
export interface ImportItem { id: string; state: 'waiting' | 'running' | 'done' | 'failed'; reason: string | null; source: string | null }
export type SourceKind = string
export interface SourceKindInfo { id: string; name: string; hint: string; hosts?: string[]; host_words?: string[]; via?: string; server?: string; builtin?: boolean; auto?: boolean }
export interface SourceDraft { kind: SourceKind; ref: string; note?: string; text?: string }
export interface SourceInfo {
  id: string; kind: string; ref?: string | null; note?: string | null; title?: string | null; status: 'pending' | 'fetched' | 'failed'
  added_by?: string; added_at?: string; fetched_at?: string | null; fetched_by?: string | null; sha256?: string | null; error?: string | null
  chars?: number; path?: string
}
export interface Discovery {
  fingerprint?: Record<string, string>  // of the brief, the architecture and the estimate as this answer shows them
  stage: string; next: { actor: string; text: string; can_act: boolean }; signed?: { by?: string | null; kind?: string | null; at?: string | null } | null; project_type?: string[]; brief: DocBlock; architecture: DocBlock; estimate: Estimate | null
  challenge?: { ba_on_architecture?: Challenge | string; architect_on_brief?: Challenge | string } | null
  verdict?: { best?: boolean; summary?: string; tradeoffs?: string[] } | null
  material?: { name: string; size: number }[]; runs?: Record<string, string | null>; sources?: SourceInfo[]
}
export interface LeadChatNumbers { phase: string; tasks: Record<string, number>; scenarios: { pass: number; total: number }; waiting_for_person: number; stuck: string[] }
/** A card of the chat: what it changes on the roadmap and in the brief, and where it stands. */
export interface ChatCardLine { kind: 'new' | 'changed' | 'moved' | 'cut'; item: string | null; title: string; note: string; after?: string[] }
export interface ChatCardView {
  id: string; at: string; decided_at: string | null; reason: string | null; tasks: string[]; specs_wait: boolean
  state: 'open' | 'accepted' | 'planning' | 'applied' | 'not_applied' | 'rejected' | 'withdrawn' | 'expired'
  title: string; why: string; cost: string; risk: string; running: string[]; untouched: { milestones: number; items: number }
  milestones: { id: string; name: string; lane: 'now' | 'next' | 'later'; lines: ChatCardLine[] }[]
  brief: { title: string; lines: { kind: 'new' | 'out'; text: string }[] }[]
}
export interface LeadChatMessage {
  id: string; who: 'person' | 'lead'; text: string; at: string; reply_to: string | null; run_id: string | null
  state: 'saved' | 'with_lead' | 'answered' | null; no_answer: boolean; numbers: LeadChatNumbers | null
  cards: ChatCardView[]
}
export interface DiscoveryMessage {
  id: string; run_id?: string; from: 'human' | 'agent'; role?: string; agent_id?: string; text: string; type?: string
  questions?: { text: string; options?: unknown[] }[]; ts?: string; attachment?: { name: string }
  /** Human messages: the agents that have not taken it. Empty when all have. */
  delivery?: Partial<Record<'analyst' | 'architect', 'queued' | 'not_delivered'>>
}
export interface Check { id: string; ok: boolean; detail?: string; warning?: boolean }
export interface DesignScreen { id: string; title: string; png_url: string; phone_png_url?: string; html_url?: string; [k: string]: unknown }
export interface DesignVersion {
  version: number; accepted: boolean; created_at: string; screens: DesignScreen[]; comments_open: number; comments_total: number
  dead_links?: { from: string; to: string }[]  // the current version only
  feasibility?: { verdict: string; notes: string } | null
}
export interface Design { current: number | null; accepted: number | null; versions: DesignVersion[]; start_refused: string | null; open: boolean; round: { name: string; copy_of: number | null } | null }
export interface DesignComment { uid: string; screen: string; x: number; y: number; text: string; status: string; version: number; author?: string }
export interface ProjectType { id: string; name: string; description: string }
export interface CreateProjectBody {
  name: string; repo_path: string; id?: string; create_repo?: boolean; project_type?: string[]; max_parallel_agents?: number; share?: number; first_message?: string; sources?: SourceDraft[]
}

// ---- endpoints -----------------------------------------------------------------------------

export type RoleUsage = {
  since: string | null; lead_avg_context: number | null; lead_avg_context_max: number; lead_share_ok: boolean; lead_avg_context_ok: boolean
  warnings: string[]
  roles: { role: string; models: string[]; runs: number; calls: number; input: number; output: number; cache_read: number; cache_write: number; avg_context: number; max_context: number; share: number }[]
}

export type Finding = {
  id: string; task_id: string; fact: string; checked: string; files: string[]; created_at: string
  state: 'active' | 'not merged' | 'stale' | 'not checked' | 'dropped'; reason: string | null; dropped_by: string | null
}

/** Times are seconds since 1970. */
export interface Phone { id: string; name: string; signed_in_at: number; last_used_at: number; ends_at: number }
/** `address` is where phones connect; null when the server was not started for phones. */
export interface Phones { address: string | null; items: Phone[] }
/** `qr` is the picture of the link, as an image address. */
export interface PhoneCode { link: string; qr: string; ends_at: number }
export interface FeedbackNote { id: string; project_id: string; project: string; text: string; page: string; author: string; created_at: string; taken_at: string | null }
/** One area of an attached folder: the files the cut put together, and how many of them are source and tests. */
export interface AttachArea { name: string; source: number; tests: number; files: string[] }
/** An attached folder as the page shows it: the state, the areas its files cut into and what is left out with the
 * reason and its true total, and the folder as it is now. `note` is what the person wrote while waiting.
 * `first_look.fetch_problem` is what the look that made the record found about the remote: when it is set, the
 * GitHub state is not known and the page does not show the lines. */
export interface AttachView {
  id: string; name: string; state: string; branch: string; commit: string;
  note: string | null; areas: AttachArea[]; left_out: [string, string][]; left_out_total: number;
  first_look: { at: string; fetch_problem: string | null };
  folder: { upstream: string | null; ahead: number | null; behind: number | null; github: boolean; changed: string[]; untracked: string[] };
}

/** The stored test run of an existing project on main. `red` is null when moshpit could not read the names. */
export interface FirstTestRun {
  commit: string; command: string; setup: string | null; outcome: 'green' | 'red' | 'not_run'; reason: string | null;
  runner: string | null; red: string[] | null; log_tail: string; ran_at: string;
}

/** The first reading of an attached folder. `on` false: reading is not switched on, and nothing else is sent.
 * `state` null: not started, and the areas are the ones it would have. */
export interface ReadingView {
  on: boolean; state?: 'running' | 'stopped' | 'done' | null; cost_usd?: number; limit_usd?: number;
  areas?: { name: string; files: number; state: string | null; opened: number }[];
  price_usd?: { reader: number[]; check: number[]; join: number };
}

/** A line of "What's built". `was`: the text it replaced; `question` and `answer` for a person's answer. */
export interface BuiltLine { id: string; text: string; by: 'reader' | 'person'; was: string | null; question?: string; answer?: string }
export interface BuiltPage {
  commit: string; signed: boolean; version: number;  // a signature names the version the person saw
  page: { section: string; lines: BuiltLine[] }[];
  areas: { name: string; state: string; files: number; opened: number; lines: BuiltLine[] }[];
  reading: { state: string; spent_usd: number; limit_usd: number; on: boolean };
}
const BUILT = (aid: string) => `/v1/attach/${encodeURIComponent(aid)}/built`

export const api = {
  knownRed: (pid: string) => get<{ offered: string[]; accepted: string[] | null }>(`${P(pid)}/known-red`),
  acceptRed: (pid: string, names: string[]) => post(`${P(pid)}/known-red`, { names }),
  built: (aid: string) => get<BuiltPage>(BUILT(aid)),
  correctBuilt: (aid: string, line: string, text: string) => post<BuiltLine>(`${BUILT(aid)}/lines/${line}`, { text }),
  answerBuilt: (aid: string, line: string, answer: string) => post<BuiltLine>(`${BUILT(aid)}/lines/${line}/answer`, { answer }),
  readBuiltToo: (aid: string, areas: string[]) => post<unknown>(`${BUILT(aid)}/read`, { areas }),
  signBuilt: (aid: string, version: number) => post<{ project_id: string }>(`${BUILT(aid)}/sign`, { version }),
  reading: (aid: string) => get<ReadingView>(`/v1/attach/${encodeURIComponent(aid)}/reading`),
  startReading: (aid: string, b: { areas?: string[] | null; quick?: boolean; limit_usd?: number }) =>
    post<{ id: string }>(`/v1/attach/${encodeURIComponent(aid)}/reading`, b),
  stopReading: (aid: string) => post<{ id: string }>(`/v1/attach/${encodeURIComponent(aid)}/reading/stop`),
  thisPhone: () => get<{ phone: Phone | null }>('/v1/phone'),
  signInPhone: (code: string, name: string) => post<{ key: string; name: string }>('/v1/phone/sign-in', { code, name }),
  signOutPhone: () => post<{ phone: null }>('/v1/phone/sign-out'),
  phones: () => get<Phones>('/v1/phones'),
  newPhoneCode: () => post<PhoneCode>('/v1/phones/code'),
  endPhone: (id: string) => post<Phones>(`/v1/phones/${encodeURIComponent(id)}/end`),
  endAllPhones: () => post<Phones>('/v1/phones/end-all'),
  findings: (pid: string, ids: string[] = []) => get<{ on: boolean; findings: Finding[]; total: number }>(`${P(pid)}/findings?${ids.map((id) => `id=${encodeURIComponent(id)}`).join('&')}`),
  dropFinding: (pid: string, id: string, reason: string) => post<{ id: string }>(`${P(pid)}/findings/${id}/drop`, { reason }),
  health: () => get<{ status: string; sandbox?: SandboxStatus }>('/v1/health'),
  overview: () => get<Overview>('/v1/overview'),
  notes: () => get<{ items: FeedbackNote[] }>('/v1/notes'),
  deleteNote: (id: string) => req<unknown>('DELETE', `/v1/notes/${id}`),
  putNoteBack: (id: string) => post<unknown>(`/v1/notes/${id}/put-back`),
  writeNote: (pid: string, text: string, page: string) => post<FeedbackNote>(`${P(pid)}/notes`, { text, page }),
  /** Does the typed folder already hold code? A folder whose attach row still waits answers that row's id. */
  checkFolder: (path: string) => get<{ holds_code: boolean; attach_id?: string }>(`/v1/check-folder${q({ path })}`),
  /** The attached folder and its areas. GET only; nothing is read from disk or written. */
  attach: (aid: string) => get<AttachView>(`/v1/attach/${encodeURIComponent(aid)}`),
  /** Make the attach row for an existing folder: the wizard's "Look at it first". */
  createAttach: (b: { name: string; repo_path: string }) => post<{ id: string }>('/v1/attach', b),
  /** Skip reading the folder and start the project anyway. */
  skipAttach: (aid: string) => post<{ project_id: string; state: string }>(`/v1/attach/${encodeURIComponent(aid)}/skip`),
  /** The note the person writes while waiting, kept on the attach row. */
  saveAttachNote: (aid: string, note: string) => post<{ id: string; note: string | null; state: string }>(`/v1/attach/${encodeURIComponent(aid)}/note`, { note }),
  projects: (signal?: AbortSignal) => get<{ items: ProjectRow[] }>('/v1/projects', signal),
  project: (pid: string) => get<ProjectDetail>(P(pid)),
  createProject: (b: CreateProjectBody, signal?: AbortSignal) => post<ProjectDetail>('/v1/projects', b, signal),
  /** Opens the OS folder dialog on the moshpit computer (not in this browser) and returns the chosen path. */
  chooseFolder: () => post<{ cancelled: boolean; path: string | null }>('/v1/fs/choose-folder'),
  createAgent: (pid: string, b: CreateAgentBody) => post<Agent>(`${P(pid)}/agents`, b),
  agent: (pid: string, aid: string) => get<AgentDetail>(`${P(pid)}/agents/${encodeURIComponent(aid)}`),
  setModel: (pid: string, aid: string, model: string | null) => put<AgentDetail>(`${P(pid)}/agents/${encodeURIComponent(aid)}/model`, { model }),
  prompt: (pid: string, kind: PromptKind, id: string) => get<PromptView>(promptPath(pid, kind, id)),
  previewPrompt: (pid: string, kind: PromptKind, id: string, text: string) => post<{ diff: string }>(`${promptPath(pid, kind, id)}/preview`, { text }),
  savePrompt: (pid: string, kind: PromptKind, id: string, b: { text: string; base: string; reason: string }) => put<PromptView>(promptPath(pid, kind, id), b),
  projectTypes: () => get<ProjectType[]>('/v1/project-types'),
  next: (pid: string) => get<Next>(`${P(pid)}/next`),
  firstTests: (pid: string) => get<{ first_tests: FirstTestRun | null }>(`${P(pid)}/first-tests`),
  lookAtGithub: (pid: string) => post<{ outcome: string; code: string; text: string }>(`${P(pid)}/github-main/look`, {}),
  markItemDone: (pid: string, item: string, note: string) =>
    post<unknown>(`${P(pid)}/roadmap/item/${encodeURIComponent(item)}/done`, { note }),
  mergeTask: (pid: string, tid: string) => post<unknown>(`${P(pid)}/tasks/${encodeURIComponent(tid)}/merge`, {}),
  waiveAcceptance: (pid: string, item: string, note: string) => post<unknown>(`${P(pid)}/acceptance/items/${encodeURIComponent(item)}/waive`, { note }),
  tryMergeAgain: (pid: string, tid: string) => post<unknown>(`${P(pid)}/tasks/${encodeURIComponent(tid)}/merge/try-again`, {}),
  waiveScenarios: (pid: string, tid: string, what: Waivable, note: string) =>
    post<unknown>(`${P(pid)}/tasks/${encodeURIComponent(tid)}/acceptance-waiver`, { ...what, note }),
  retryScenarios: (pid: string, item: string) => post<unknown>(`${P(pid)}/acceptance/items/${encodeURIComponent(item)}/retry`, {}),
  retryReview: (pid: string, tid: string) => post<unknown>(`${P(pid)}/tasks/${encodeURIComponent(tid)}/retry-review`, {}),
  restartTask: (pid: string, tid: string) => post<unknown>(`${P(pid)}/tasks/${encodeURIComponent(tid)}/restart`, {}),
  roadmapView: (pid: string) => get<RoadmapView>(`${P(pid)}/roadmap/view`),
  directions: (pid: string) => get<DirectionsView>(`${P(pid)}/directions`),
  askDirections: (pid: string, b?: { wish?: string }) => post<{ request: string }>(`${P(pid)}/directions`, b ?? {}),
  reorderRoadmap: (pid: string, b: ReorderBody) => put<{ decision: string; order: string[]; warnings: string[] }>(`${P(pid)}/roadmap/order`, b),
  goAhead: (pid: string, mid: string, on: boolean) => req<{ id: string }>('PUT', `${P(pid)}/roadmap/future/${encodeURIComponent(mid)}/go-ahead`, { on }),
  round: (pid: string) => get<{ round: Round | null }>(`${P(pid)}/round`),
  startRound: (pid: string, mid: string) => post<{ id: string }>(`${P(pid)}/roadmap/future/${encodeURIComponent(mid)}/start`, {}),
  retryRound: (pid: string) => post<object>(`${P(pid)}/round/retry`, {}),
  dropRound: (pid: string) => post<object>(`${P(pid)}/round/drop`, {}),
  addFuture: (pid: string, b: FutureBody) => post<{ id: string }>(`${P(pid)}/roadmap/future`, b),
  editFuture: (pid: string, mid: string, b: FutureBody) => put<{ id: string }>(`${P(pid)}/roadmap/future/${encodeURIComponent(mid)}`, b),
  removeFuture: (pid: string, mid: string) => req<{ id: string }>('DELETE', `${P(pid)}/roadmap/future/${encodeURIComponent(mid)}`),
  taskOrder: (pid: string) => get<OrderList>(`${P(pid)}/roadmap/order`),
  moveTask: (pid: string, b: TaskMove) => post<{ order: string[]; version: number; moved: string[] }>(`${P(pid)}/roadmap/order/move`, b),
  meter: () => get<{ seats: MeterSeat[] }>('/v1/usage/meter'),
  queue: () => get<{ cap: number | null; running: number; default_max_agents?: number }>('/v1/queue'),

  approvals: (pid: string, status?: string, inbox?: boolean) =>
    get<{ items: Approval[]; crew_answered?: number }>(`${P(pid)}/approvals${q({ status, inbox: inbox === undefined ? undefined : String(inbox) })}`),
  waitingApprovals: (pid: string) =>
    get<{ items: Approval[] }>(`${P(pid)}/approvals${q({ waiting: 'true', inbox: 'false' })}`),
  inbox: (pid: string) => get<Inbox>(`${P(pid)}/inbox`),
  overrideDecision: (pid: string, did: string, answer: string, note?: string) =>
    post<unknown>(`${P(pid)}/decisions/${encodeURIComponent(did)}/override`, { answer, note: note || '' }),
  advisor: (pid: string) => get<AdvisorState>(`${P(pid)}/advisor`),
  askAdvisor: (pid: string, note?: string) => post<unknown>(`${P(pid)}/advisor`, { note: note || '' }),
  decide: (pid: string, aid: string, outcome: 'approve' | 'reject' | 'answer' | 'withdraw', note?: string, answer?: unknown, covers?: string, seen?: Record<string, string>) =>
    post<Approval & { stopped?: string }>(`${P(pid)}/approvals/${aid}/decide`, { outcome, note, answer, ...(covers ? { covers } : {}), ...(seen ? { seen } : {}) })
      .then((a) => {
        if (a.stopped) window.dispatchEvent(new CustomEvent(STOPPED_EVENT, { detail: a.stopped }))
        return a
      }),
  commands: (pid: string) => get<Commands>(`${P(pid)}/commands`),
  /** `sha256` is of the proposal text shown to the operator: any other is refused. A typed test command with no
   *  proposal to accept sends no `sha256`: the route stores the `line` itself and accepts it. */
  adoptCommand: (pid: string, name: string, sha256?: string | null, unasked = false, line?: string) =>
    post<{ name: string; argv?: string[]; value?: SettingValue }>(`${P(pid)}/commands/adopt`, { name, sha256: sha256 ?? null, unasked, line }),
  keepAsking: (pid: string, line: string) => post<{ name: string }>(`${P(pid)}/commands/asking`, { line }),
  askEachTime: (pid: string) => post<{ name: string }>(`${P(pid)}/commands/ask-each-time`),
  allowUnasked: (pid: string, line: string) => post<{ name: string }>(`${P(pid)}/commands/unasked`, { line }),
  removeCommand: (pid: string, name: string) => post<{ name: string }>(`${P(pid)}/commands/remove`, { name }),
  startLead: (pid: string) => post<{ run_id: string; started: boolean; state: string; reason: string | null }>(`${P(pid)}/lead`),
  /** Kill the amps: stop every run and drop every queued start, in every project. */
  stopAll: () => post<{ stopped: unknown[]; dropped_from_queue: unknown[] }>('/v1/stop-all'),
  acceptance: (pid: string) => get<{ enabled: boolean; items: AcceptanceItem[] }>(`${P(pid)}/acceptance`),
  acceptanceItem: (pid: string, item: string) => get<AcceptanceItem>(`${P(pid)}/acceptance/items/${encodeURIComponent(item)}`),
  acceptanceTask: (pid: string, tid: string) =>
    get<AcceptanceItem & { task: { id: string; title: string; status: string; role_id: string; item_id: string }; done_summary?: string | null; evidence?: TaskEvidence | null }>(`${P(pid)}/acceptance/tasks/${encodeURIComponent(tid)}`),
  taskPictures: (pid: string, tid: string) => get<TaskPictures | null>(`${P(pid)}/tasks/${encodeURIComponent(tid)}/pictures`),
  spec: (pid: string, item: string) => get<{ body: string }>(`${P(pid)}/specs/${encodeURIComponent(item)}`),
  specReview: (pid: string) => get<{ items: SpecReviewItem[] }>(`${P(pid)}/spec-review`),
  reverse: (pid: string, aid: string, note?: string) => post<Approval>(`${P(pid)}/approvals/${aid}/reverse`, { note }),
  takeOver: (pid: string, aid: string) => post<Approval>(`${P(pid)}/approvals/${aid}/take-over`),

  setAutonomy: (pid: string, autonomy: Autonomy) => put<unknown>(`${P(pid)}/autonomy`, { autonomy }),
  audit: (pid: string, cursor?: number | null, limit = 100) =>
    get<{ items: AuditEvent[]; nextCursor: number | null }>(`${P(pid)}/audit${q({ cursor, limit })}`),
  compare: (pid: string, role?: string) => get<Compare>(`${P(pid)}/compare${q({ role })}`),
  time: (pid: string, filters: { period: TimePeriod; role?: string; model?: string }) => get<TimeStats>(`${P(pid)}/time${q(filters)}`),
  reviews: (pid: string) => get<{ items: ReviewListed[]; suggestions: ReviewSuggestion[] }>(`${P(pid)}/appraisals`),
  review: (pid: string, rid: string) => get<Review>(`${P(pid)}/appraisals/${encodeURIComponent(rid)}`),
  decideProposal: (pid: string, rid: string, section: ReviewSection, item: number, b: { action: 'accept' | 'reject'; text?: string }) =>
    post<unknown>(`${P(pid)}/appraisals/${encodeURIComponent(rid)}/proposals/${section}/${item}`, b),
  startReview: (pid: string, subject: string, period: ReviewPeriod) => post<Review>(`${P(pid)}/appraisals`, { subject, period }),
  taskTime: (pid: string, tid: string) => get<TaskTimes>(`${P(pid)}/tasks/${encodeURIComponent(tid)}/time`),

  usageRoles: (pid: string, since?: string) => get<RoleUsage>(`${P(pid)}/usage/roles${q({ since })}`),
  runs: (pid: string, status?: string) => get<{ items: RunSummary[] }>(`${P(pid)}/runs${q({ status })}`),
  run: (pid: string, rid: string, afterSeq = 0) => get<RunDetail>(`${P(pid)}/runs/${encodeURIComponent(rid)}${q({ after_seq: afterSeq || undefined })}`),
  runMessage: (pid: string, rid: string, text: string) => post<unknown>(`${P(pid)}/runs/${encodeURIComponent(rid)}/messages`, { text }),
  runRedirect: (pid: string, rid: string, text: string) => post<unknown>(`${P(pid)}/runs/${encodeURIComponent(rid)}/redirect`, { text }),
  runInterrupt: (pid: string, rid: string) => post<unknown>(`${P(pid)}/runs/${encodeURIComponent(rid)}/interrupt`),
  runStop: (pid: string, rid: string) => post<unknown>(`${P(pid)}/runs/${encodeURIComponent(rid)}/stop`),
  /** A new run on the session of an ended run (same worktree); it goes first in the queue. 201 with the new run. */
  runResume: (pid: string, rid: string) => post<RunDetail>(`${P(pid)}/runs/${encodeURIComponent(rid)}/resume`),

  discovery: (pid: string) => get<Discovery>(`${P(pid)}/discovery`),
  leadChat: (pid: string) => get<{ items: LeadChatMessage[]; lead: boolean }>(`${P(pid)}/chat/messages`),
  leadSend: (pid: string, text: string) => post<LeadChatMessage>(`${P(pid)}/chat/messages`, { text }),
  discoveryMessages: (pid: string) => get<{ items: DiscoveryMessage[]; pending_questions: Approval[] }>(`${P(pid)}/discovery/messages`),
  discoverySend: (pid: string, text: string, to: 'analyst' | 'architect' | 'both', replaces?: string) =>
    post<{ started: string[]; run_ids: Record<string, string> }>(`${P(pid)}/discovery/messages`, { text, to, replaces }),
  // raw body: the backend streams it with a size limit and takes the name from ?filename=
  discoveryMaterial: (pid: string, file: File) =>
    req<{ name: string; size: number; path: string }>('POST', `${P(pid)}/discovery/material?filename=${encodeURIComponent(file.name)}`,
      undefined, file, { 'Content-Type': file.type || 'application/octet-stream' }),
  sessions: (pid: string) => get<{ items: SessionInfo[] }>(`${P(pid)}/discovery/sessions`),
  sessionImport: (pid: string) => get<{ items: ImportItem[] }>(`${P(pid)}/discovery/sessions/import`),
  sessionImportStart: (pid: string, ids: string[]) => post<{ items: ImportItem[] }>(`${P(pid)}/discovery/sessions/import`, { ids }),
  sources: (pid: string) => get<{ items: SourceInfo[]; kinds: SourceKindInfo[] }>(`${P(pid)}/discovery/sources`),
  sourceKinds: () => get<SourceKindInfo[]>('/v1/source-kinds'),
  source: (pid: string, sid: string) => get<SourceInfo & { content: string }>(`${P(pid)}/discovery/sources/${encodeURIComponent(sid)}`),
  sourceAdd: (pid: string, b: SourceDraft) => post<{ source: SourceInfo; fetch: unknown; fetch_error?: string }>(`${P(pid)}/discovery/sources`, b),
  sourceLinks: (pid: string, text: string, note = '') => post<{ added: SourceInfo[]; skipped: string[]; fetch: unknown; fetch_error?: string }>(`${P(pid)}/discovery/sources/links`, { text, note }),
  sourcesFetch: (pid: string) => post<unknown>(`${P(pid)}/discovery/sources/fetch`),
  sourceRetry: (pid: string, sid: string) => post<unknown>(`${P(pid)}/discovery/sources/${encodeURIComponent(sid)}/retry`),
  discoverySection: (pid: string, key: string, b: { text?: string; complete?: boolean }) => put<{ fingerprint: Record<string, string> }>(`${P(pid)}/discovery/sections/${key}`, b),
  discoveryChecks: (pid: string) => get<{ checks: Check[]; ok: boolean }>(`${P(pid)}/discovery/checks`),
  discoverySign: (pid: string) => post<unknown>(`${P(pid)}/discovery/sign`),
  discoverySendBack: (pid: string, note: string) => post<unknown>(`${P(pid)}/discovery/send-back`, { note }),

  design: (pid: string) => get<Design>(`${P(pid)}/design`),
  designStart: (pid: string) => post<unknown>(`${P(pid)}/design/start`),
  designComments: (pid: string, version?: number) => get<{ items: DesignComment[] }>(`${P(pid)}/design/comments${q({ version })}`),
  designAddComment: (pid: string, b: { screen: string; x: number; y: number; text: string; version?: number }) => post<DesignComment>(`${P(pid)}/design/comments`, b),
  designCommentStatus: (pid: string, uid: string, status: 'open' | 'done' | 'wontfix') => patch<unknown>(`${P(pid)}/design/comments/${uid}`, { status }),
  designRequestChanges: (pid: string, note?: string) => post<unknown>(`${P(pid)}/design/request-changes`, { note }),
  designApprove: (pid: string, version?: number) => post<unknown>(`${P(pid)}/design/approve`, { version }),

  planningStart: (pid: string, note?: string, noteIds: string[] = [], milestone?: string) => post<{ id: string; status?: string; state?: string; exit_reason?: string | null }>(`${P(pid)}/planning/start`,
    note || noteIds.length || milestone ? { note: note || undefined, note_ids: noteIds.length ? noteIds : undefined, milestone } : undefined),
  dispatch: (pid: string) => post<{ started: unknown[]; waiting: { task_id: string; code: string; reason: string }[] }>(`${P(pid)}/build/dispatch`),
  syncProject: (pid: string) => post<unknown>(`${P(pid)}/sync`),
  askForSpec: (pid: string, item: string) => post<{ outcome: 'pending' | 'approved' | 'denied' }>(`${P(pid)}/specs/${encodeURIComponent(item)}/ask`),
  dispatcher: (pid: string) => get<Dispatcher>(`${P(pid)}/build/dispatcher`),
  dispatcherPass: (pid: string) => post<{ started: unknown[] }>(`${P(pid)}/build/dispatcher/pass`),
  dispatcherPause: (pid: string, reason: string) => post<unknown>(`${P(pid)}/build/dispatcher/pause`, { reason }),
  dispatcherResume: (pid: string, reason: string) => post<unknown>(`${P(pid)}/build/dispatcher/resume`, { reason }),
}

/** Command proposals from the repository, the accepted commands (`dropped`: the repository no longer has it),
 *  repository texts that cannot be one. */
/** A policy setting of project.yaml: the hosts agent Bash may reach, or a user id. A command has an argv instead. */
export type SettingValue = string[] | string
export type Commands = {
  proposals: { name: string; text: string; sha256: string; argv: string[] | null; shell: boolean; value: SettingValue | null; current: SettingValue | null; problem: string | null; source_file: string | null; source_commit: string | null; reason: string; may_unask?: boolean }[]
  accepted: { name: string; argv: string[] | null; value: SettingValue | null; set_by: string; set_at: string; dropped: boolean; unasked?: boolean; offer?: string | null }[]
  skipped: { name: string; text: string; code: string; reason: string }[]
}

/** The self-dispatcher's view of the ready tasks. */
export type DispatchRow = { task_id: string; item_id: string; role: string; agent_id: string | null; reason: string | null }
export type Dispatcher = {
  state: 'on' | 'paused' | 'idle'
  paused: { by: string; reason: string; at: string } | null
  next: DispatchRow | null
  waiting: DispatchRow[]
  holds: Record<string, { by: string; reason: string; at: string }>
  history: { at: string; task_id: string; agent_id: string; run_id: string }[]
}

/** Plain text for an error, with detail lines. */
export const errText = (e: unknown): string =>
  e instanceof ApiError ? [e.message, ...e.details].join(' ') : e instanceof Error ? e.message : String(e)

/** A planner start that failed, said in words: the two codes the backend leaves in exit_reason are not for a person.
 * Any other reason is shown as it is; with no reason, the Runs page holds the detail. */
export const startFailText = (exitReason?: string | null): string =>
  exitReason === 'auth' ? 'The planner did not start: the seat login failed'
    : exitReason === 'start' ? 'The planner did not start'
      : `The planner did not start: ${exitReason ?? 'see Runs'}`
