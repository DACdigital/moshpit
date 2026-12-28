import { Link } from 'react-router-dom'
import { api, type Agent, type ProjectDetail } from '../api'
import { Avatar, RoleTag, STATE_INFO, specFor, stateOf } from '../lib/avatar'
import { useAction } from '../ui'

const localModel = (m?: string | null) => (m ?? '').replace(/^local:[^/]*\//, '')

/** The step the run manager writes when a restart interrupted a run. Only this pause offers Resume — but the step
 *  alone does not say what the newest run was: a restart that lost a queued start leaves it behind a stopped run, so
 *  the run's own exit_reason is checked before resuming. */
const RESTART_STEP = 'interrupted by restart'

/** The Resume button of a restart pause: it resumes this agent's newest interrupted run on the run manager, the run
 *  the restart cut short (exit_reason "interrupted", what recovery writes) — never a finished run, never another
 *  agent's run, and never one the user stopped (exit_reason "stopped"). One with nothing to resume, or one the run
 *  manager refuses, shows its error on the card; the button stays, so it can be tried again. */
function ResumeButton({ a, pid }: { a: Agent; pid: string }) {
  const act = useAction()
  const resume = () => act.run(async () => {
    const runs = await api.runs(pid, 'interrupted')
    const run = runs.items.find((r) => r.agent_id === a.id)
    if (!run || run.exit_reason !== 'interrupted') throw new Error('This agent has no run to resume')
    return api.runResume(pid, run.id)
  })
  return (
    <div style={{ marginTop: 8, position: 'relative', zIndex: 1 }}>
      <button className="btn btn-line btn-sm" disabled={act.busy} onClick={resume}>Resume</button>
      {act.error && <div style={{ marginTop: 6, fontSize: 12, color: 'var(--danger)' }}>{act.error}</div>}
    </div>
  )
}

/** `onOpen`: the whole card opens the agent's configuration; the stage name is the button that says so. */
export function CrewCard({ a, d, onOpen }: { a: Agent; d: ProjectDetail; onOpen?: (a: Agent) => void }) {
  const role = d.roles.find((r) => r.id === a.role_id)
  const st = stateOf(a.status, a.started_at, a.step)
  const info = st ? STATE_INFO[st] : undefined
  const stale = a.status === 'stale'
  return (
    <div className={`card m ${st === 'stuck' ? 'stuck' : ''} ${role?.id === 'agentic-engineer' ? 'se' : ''}`} tabIndex={onOpen ? undefined : 0}
      title={`${a.stage_name}: ${role?.name ?? a.role_id}${role?.band_name ? ` (${role.band_name})` : ''}`}>
      <Avatar spec={specFor(role, a)} state={st} size={64} />
      <div style={{ minWidth: 0 }}>
        <div className="nm">
          {onOpen ? <button type="button" className="open" aria-haspopup="dialog" onClick={() => onOpen(a)}>{a.stage_name}</button> : a.stage_name}
        </div>
        <div className="sub">
          {role ? <RoleTag role={role} /> : <span>{a.role_id}</span>}
        </div>
        <div className="sub">
          <span>{a.id}</span>
          <span title={isQueued(a) ? 'Queued: it has no free slot yet' : info ? `${info.name}: ${info.plain}` : a.status === 'done' ? 'Off stage: idle, no run yet' : 'Off stage: its run waits for a message'}>{stale ? 'stale' : isQueued(a) ? 'queued' : info ? info.plain : a.status === 'done' && !a.started_at ? 'idle, no run yet' : 'idle'}</span>
          {a.task_id && <span>on {a.task_id}</span>}
        </div>
        <div className="sub" title="The model this agent runs on">
          <span>{a.runs_on?.startsWith('local:') ? `local: ${a.runs_on.slice(6)}/${localModel(a.model ?? role?.model)}` : 'Claude seat'}</span>
        </div>
        {stale && <div className="ln">No process is behind its run. Stop the run to clear this.</div>}
        {a.silent && <div className="ln">running, {a.silent}</div>}
        {!stale && !isQueued(a) && a.step && a.step !== 'idle' && st && <div className="ln" title={a.step}>{a.step}</div>}
        {a.status === 'paused' && (a.step ?? '').startsWith(RESTART_STEP) && <ResumeButton a={a} pid={d.id} />}
      </div>
    </div>
  )
}

export function crewSorted(d: ProjectDetail): Agent[] {
  const live = d.agents.filter((a) => a.def_status !== 'retired')
  return [...live].sort((x, y) => (x.role_id === d.lead_role ? -1 : 0) - (y.role_id === d.lead_role ? -1 : 0) || x.id.localeCompare(y.id))
}

/** The states the crew page can be filtered by. All is the filter that shows every agent. */
export const CREW_STATES = ['All', 'Running', 'Waiting', 'Queued', 'Paused', 'Done', 'Failed', 'Idle'] as const
export type CrewState = (typeof CREW_STATES)[number]

const isQueued = (a: Agent) => a.status === 'starting' && a.step === 'queued'

/** The filter state of an agent: the state its card shows, in the words of the filter. An agent that is starting is
 *  on its way, one that is stopped is paused, and a stuck or a failed run needs help, so both are Failed. An agent
 *  whose card shows no state has none here either: one that never ran and one that is in a live run but waits for a
 *  message are both off stage, Idle (the two cases `stateOf` leaves undefined). */
export function crewState(a: Agent): CrewState {
  if (isQueued(a)) return 'Queued'
  switch (stateOf(a.status, a.started_at, a.step)) {
    case 'working': return 'Running'
    case 'waiting': return 'Waiting'
    case 'paused': return 'Paused'
    case 'done': return 'Done'
    case 'stuck': return 'Failed'
    default: return 'Idle'
  }
}

export const CrewLink = ({ pid }: { pid: string }) => <Link to={`/p/${pid}/crew`} className="btn btn-line btn-sm">Whole crew</Link>
