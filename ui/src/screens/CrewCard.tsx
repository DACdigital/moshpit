import { Link } from 'react-router-dom'
import type { Agent, ProjectDetail } from '../api'
import { Avatar, RoleTag, STATE_INFO, specFor, stateOf } from '../lib/avatar'

const localModel = (m?: string | null) => (m ?? '').replace(/^local:[^/]*\//, '')

export function CrewCard({ a, d }: { a: Agent; d: ProjectDetail }) {
  const role = d.roles.find((r) => r.id === a.role_id)
  const st = stateOf(a.status, a.started_at, a.step)
  const info = st ? STATE_INFO[st] : undefined
  return (
    <div className={`card m ${st === 'stuck' ? 'stuck' : ''} ${role?.id === 'agentic-engineer' ? 'se' : ''}`} tabIndex={0}
      title={`${a.stage_name}: ${role?.name ?? a.role_id}${role?.band_name ? ` (${role.band_name})` : ''}`}>
      <Avatar spec={specFor(role, a)} state={st} size={64} />
      <div style={{ minWidth: 0 }}>
        <div className="nm">{a.stage_name}</div>
        <div className="sub">
          {role ? <RoleTag role={role} /> : <span>{a.role_id}</span>}
        </div>
        <div className="sub">
          <span>{a.id}</span>
          <span title={info ? `${info.name}: ${info.plain}` : 'Off stage: idle, no run yet'}>{info ? info.plain : 'idle'}</span>
          {a.task_id && <span>on {a.task_id}</span>}
        </div>
        <div className="sub" title="The model this agent runs on">
          <span>{a.runs_on?.startsWith('local:') ? `local: ${a.runs_on.slice(6)}/${localModel(a.model ?? role?.model)}` : 'Claude seat'}</span>
        </div>
        {a.step && a.step !== 'idle' && st && <div className="ln">{a.step}</div>}
      </div>
    </div>
  )
}

export function crewSorted(d: ProjectDetail): Agent[] {
  const live = d.agents.filter((a) => a.def_status !== 'retired')
  return [...live].sort((x, y) => (x.role_id === d.lead_role ? -1 : 0) - (y.role_id === d.lead_role ? -1 : 0) || x.id.localeCompare(y.id))
}

export const CrewLink = ({ pid }: { pid: string }) => <Link to={`/p/${pid}/crew`} className="btn btn-line btn-sm">Whole crew</Link>
