import { useState, type ReactNode } from 'react'
import { Navigate } from 'react-router-dom'
import { api, type TimeFigures, type TimePeriod } from '../api'
import { useAsync } from '../hooks'
import { useProject } from '../Shell'
import { Empty, ErrorBox, Guard, PageHead } from '../ui'

export const WORK: [string, string][] = [['tests', 'Tests and checks'], ['thinking', 'Thinking and writing'], ['commands', 'Reading and commands']]
export const WAITING: [string, string][] = [
  ['wait_person', 'Waiting for a person'], ['wait_agent', 'Waiting for the lead or a reviewer'], ['wait_limit', 'Waiting for the limit'],
  ['wait_ci', 'Waiting for CI or a timer'], ['crew_paused', 'Crew paused'], ['server_stopped', 'Server stopped'], ['idle', 'Idle'],
]
export const BY_WORK: [string, string][] = [['planning', 'Planning'], ['first_build', 'First build'], ['fixes', 'Fixes after review'], ['review', 'Review'], ['other', 'Other']]
export const PERIODS: [TimePeriod, string][] = [['24h', 'Last 24 hours'], ['7d', 'Last 7 days'], ['30d', 'Last 30 days'], ['all', 'All time']]

export const TASK_NOTE = 'A task counts in the period it was marked done, with all its agent time, for every agent who worked on it, so '
  + "the agents' task counts can add up to more than the crew's, which counts each task once."

export function duration(s: number): string {
  if (s < 60) return `${Math.round(s)} s`
  const m = Math.round(s / 60)
  return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60} min`
}
export const sum = (kinds: Record<string, number>, keys: [string, string][]) => keys.reduce((n, [k]) => n + (kinds[k] ?? 0), 0)
/** The change against the period before; "n/a" when nothing was recorded in it. */
const change = (now: number, before: number | null) => (before === null ? 'n/a' : now === before ? 'same' : `${now > before ? '+' : '−'}${duration(Math.abs(now - before))}`)
export const tasksText = (n: number) => `${n} task${n === 1 ? '' : 's'}`

export default function Time() {
  const { pid, detail, tick } = useProject()
  const [period, setPeriod] = useState<TimePeriod>('7d')
  const [role, setRole] = useState('')
  const [model, setModel] = useState('')
  const [split, setSplit] = useState<'activity' | 'work'>('activity')
  const q = useAsync(() => api.time(pid!, { period, role: role || undefined, model: model || undefined }), [pid, period, role, model], tick)
  if (!pid) return <Navigate to="/" replace />
  const d = q.data
  const before = d?.previous && d.previous.crew.run_seconds > 0 ? d.previous.crew : null
  const roleName = (id: string) => detail?.roles.find((r) => r.id === id)?.name ?? id
  const select = (label: string, value: string, set: (v: string) => void, options: [string, string][]) => (
    <label className="row" style={{ gap: 8 }}>
      <span className="sub">{label}</span>
      <select value={value} onChange={(e) => set(e.target.value)} aria-label={label} style={{ width: 'auto' }}>
        {options.map(([v, text]) => <option key={v} value={v}>{text}</option>)}
      </select>
    </label>
  )
  const line = (label: ReactNode, key: string, value: number, prior: number | null, inner = false) => (
    <tr key={key}><td className={inner ? 'inner' : undefined}>{label}</td><td className="num">{duration(value)}</td>{period !== 'all' && <td className="num">{change(value, prior)}</td>}</tr>
  )
  const part = (crew: TimeFigures, keys: [string, string][], from: 'kinds' | 'by_work') =>
    keys.map(([k, label]) => line(label, k, crew[from][k] ?? 0, before ? before[from][k] ?? 0 : null, from === 'kinds'))
  const table = (name: string, body: ReactNode) => (
    <table className="t" aria-label={name}>
      <thead><tr><th>{name}</th><th className="num">Time</th>{period !== 'all' && <th className="num">Change</th>}</tr></thead>
      <tbody>{body}</tbody>
    </table>
  )
  const columns = split === 'activity' ? WORK : BY_WORK
  const from = split === 'activity' ? 'kinds' : 'by_work'
  const cells = (f: TimeFigures) => (
    <>
      <td className="num">{duration(f.agent_seconds)}</td>
      {columns.map(([k]) => <td key={k} className="num">{duration(f[from][k] ?? 0)}</td>)}
      <td className="num">{duration(sum(f.kinds, WAITING))}</td>
      <td className="num">{duration(f.kinds.unknown ?? 0)}</td>
      <td className="num">{f.median_task_seconds === null ? 'n/a' : duration(f.median_task_seconds)} ({tasksText(f.tasks_done)})</td>
    </>
  )
  return (
    <>
      <PageHead title="Time" sub="Where the hours go">
        {select('Period', period, (v) => setPeriod(v as TimePeriod), PERIODS)}
        {d && select('Role', role, setRole, [['', 'All roles'], ...d.roles.map((r): [string, string] => [r, roleName(r)])])}
        {select('Model', model, setModel, [['', 'All models'], ['claude', 'Claude'], ['local', 'Local']])}
      </PageHead>
      {d && q.error != null && <ErrorBox error={q.error} what="The time figures could not be loaded again." />}
      <Guard loading={q.loading && !d} error={d ? null : q.error} what="the time statistics">
        {d && d.running > 0 && <div className="note" style={{ marginBottom: 14 }}>{d.running} {d.running === 1 ? 'run has not ended yet, so it is' : 'runs have not ended yet, so they are'} not counted.</div>}
        {d && d.agents.length === 0 && <Empty icon="activity" title="No time recorded">Ended runs in this period show here.</Empty>}
        {d && d.agents.length > 0 && (
          <div className="timeview">
            {table('By activity', (
              <>
                {line(<b>Agent hours</b>, 'agent', d.crew.agent_seconds, before && before.agent_seconds)}
                {part(d.crew, WORK, 'kinds')}
                {line(<b>Waiting</b>, 'waiting', sum(d.crew.kinds, WAITING), before && sum(before.kinds, WAITING))}
                {part(d.crew, WAITING, 'kinds')}
                {line('Not known', 'unknown', d.crew.kinds.unknown ?? 0, before && (before.kinds.unknown ?? 0))}
              </>
            ))}
            {table('By kind of work', part(d.crew, BY_WORK, 'by_work'))}
            <div className="row">{select('Agent columns', split, (v) => setSplit(v as 'activity' | 'work'), [['activity', 'By activity'], ['work', 'By kind of work']])}</div>
            <table className="t" aria-label="Agents">
              <thead>
                <tr><th>Agent</th><th className="num">Agent hours</th>{columns.map(([k, label]) => <th key={k} className="num">{label}</th>)}
                  <th className="num">Waiting</th><th className="num">Not known</th><th className="num">Median per task</th></tr>
              </thead>
              <tbody>{d.agents.map((a) => <tr key={a.agent_id}><td><b>{a.name ?? a.agent_id}</b></td>{cells(a)}</tr>)}</tbody>
              <tfoot><tr><td>Crew</td>{cells(d.crew)}</tr></tfoot>
            </table>
            <p className="sub">{TASK_NOTE}</p>
            <p className="sub">Thinking, commands and tests are worked out from the times of run events, not measured.</p>
            <p className="sub">Not known: background or unfinished commands, and long silences that could be work, a wait or sleep.</p>
          </div>
        )}
      </Guard>
    </>
  )
}
