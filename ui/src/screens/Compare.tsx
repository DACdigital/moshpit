import { useRef, useState } from 'react'
import { Navigate } from 'react-router-dom'
import { api, type CompareRow, type TimeStats } from '../api'
import { useAsync } from '../hooks'
import { useProject } from '../Shell'
import { Avatar, Icon, RoleTag, specFor } from '../lib/avatar'
import { Empty, ErrorBox, Guard, PageHead } from '../ui'
import { duration, tasksText } from './Time'

const pct = (v: number | null) => (v === null ? 'n/a' : `${Math.round(v * 100)}%`)
const usd = (v: number | null) => (v === null ? 'n/a' : `$${v.toFixed(2)}`)
const min = (v: number | null) => (v === null ? 'n/a' : `${v < 10 ? v.toFixed(1) : Math.round(v)} min`)
const int = (v: number | null) => (v === null ? 'n/a' : String(v))

interface Col { key: keyof CompareRow; label: string; fmt: (v: any) => string; best?: 'high' | 'low' }
const COLS: Col[] = [
  { key: 'runs', label: 'Runs', fmt: int },
  { key: 'tasks_done', label: 'Done', fmt: int, best: 'high' },
  { key: 'tasks_open', label: 'Open', fmt: int },
  { key: 'first_pass', label: 'First pass', fmt: pct, best: 'high' },
  { key: 'test_fail_rate', label: 'Test fails', fmt: pct, best: 'low' },
  { key: 'stuck', label: 'Stuck', fmt: int, best: 'low' },
  { key: 'cost_usd', label: 'Cost', fmt: usd },
  { key: 'cost_per_done_usd', label: 'Per done', fmt: usd, best: 'low' },
  { key: 'median_run_min', label: 'Median run', fmt: min, best: 'low' },
]

type AgentFigures = TimeStats['agents'][number]
const counted = (v: number | null, text: (v: number) => string, n: number) => `${v === null ? 'n/a' : text(v)} (${tasksText(n)})`
const TIME_COLS: [string, (f: AgentFigures) => string][] = [
  ['Agent hours', (f) => duration(f.agent_seconds)],
  ['Tests and checks', (f) => duration(f.kinds.tests ?? 0)],
  ['Review rounds', (f) => counted(f.review_rounds, (v) => v.toFixed(1), f.reviewed_tasks)],
  ['Median task time', (f) => counted(f.median_task_seconds, duration, f.tasks_done)],
  ['Tokens in / out', (f) => (f.tokens_in === null ? 'n/a' : `${f.tokens_in.toLocaleString('en-US')} / ${(f.tokens_out ?? 0).toLocaleString('en-US')}`)],
]

/** The best value of a column, or null when there is nothing to rank (fewer than two values, or all equal). */
function bestOf(rows: CompareRow[], c: Col): number | null {
  if (!c.best) return null
  const vals = rows.map((r) => r[c.key] as number | null).filter((v): v is number => v !== null)
  if (vals.length < 2 || vals.every((v) => v === vals[0])) return null
  return c.best === 'high' ? Math.max(...vals) : Math.min(...vals)
}

export default function Compare() {
  const { pid, detail, tick } = useProject()
  const [role, setRole] = useState<string | undefined>(undefined)
  // the role the server picks on its own, per project: it stays in the picker after a switch
  const defaults = useRef<Record<string, string>>({})
  const q = useAsync(() => api.compare(pid!, role).then((r) => {
    if (role === undefined) defaults.current[pid!] = r.role
    return r
  }), [pid, role], tick)
  const time = useAsync(() => api.time(pid!, { period: 'all' }), [pid], tick)
  if (!pid) return <Navigate to="/" replace />
  const d = q.data
  const figures = (aid: string) => time.data?.agents.find((a) => a.agent_id === aid)
  const picks = d ? Array.from(new Set([...d.roles, d.role, defaults.current[pid] ?? d.role])).sort() : []
  const roleObj = (id: string) => detail?.roles.find((r) => r.id === id)
  return (
    <>
      <PageHead title="Compare" sub="Side by side">
        {d && picks.length > 1 && (
          <label className="row" style={{ gap: 8 }}>
            <span className="sub">Role</span>
            <select value={d.role} onChange={(e) => setRole(e.target.value)} aria-label="Role to compare" style={{ width: 'auto' }}>
              {picks.map((id) => <option key={id} value={id}>{roleObj(id)?.name ?? id}</option>)}
            </select>
          </label>
        )}
      </PageHead>
      <Guard loading={q.loading} error={q.error} what="the comparison">
        {d && d.agents.length === 0 && <Empty icon="users" title="No agents in this role">Pick a role that has agents.</Empty>}
        {d && d.agents.length > 0 && (
          <>
            <div className="note" style={{ marginBottom: 14 }}>
              Agents of the role <RoleTag role={roleObj(d.role)} label={roleObj(d.role)?.label ?? d.role} bare />. The best value in each column is marked.
              {d.agents.length < 2 && ' Add a second agent of this role to compare.'}
            </div>
            {time.error && (
              <div className="stack" style={{ marginBottom: 14 }}>
                <ErrorBox error={time.error} what="Could not load the time figures." />
                <div className="row"><button className="btn btn-line btn-sm" onClick={time.reload}>Try again</button></div>
              </div>
            )}
            <div className="cmp-box">
            <table className="t cmp">
              <thead>
                <tr><th>Agent</th>{COLS.map((c) => <th key={c.key} className="num">{c.label}</th>)}
                  {TIME_COLS.map(([label]) => <th key={label} className="num">{label}</th>)}</tr>
              </thead>
              <tbody>
                {d.agents.map((r) => (
                  <tr key={r.agent.id}>
                    <td>
                      <span className="row who" style={{ gap: 8 }}>
                        <Avatar spec={specFor(roleObj(d.role), r.agent)} size={28} />
                        <span className="whom">
                          <b>{r.agent.stage_name}</b>
                          <RoleTag role={roleObj(d.role)} label={roleObj(d.role)?.label ?? d.role} bare />
                        </span>
                      </span>
                    </td>
                    {COLS.map((c) => {
                      const v = r[c.key] as number | null
                      const best = bestOf(d.agents, c)
                      const isBest = best !== null && v === best
                      return (
                        <td key={c.key} className={`num ${isBest ? 'best' : ''}`} title={isBest ? 'Best in this column' : undefined}>
                          {isBest && <Icon name="check" />}{c.fmt(v)}
                        </td>
                      )
                    })}
                    {TIME_COLS.map(([label, text]) => {
                      const f = figures(r.agent.id)
                      return <td key={label} className="num">{f ? text(f) : 'n/a'}</td>
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
            </div>
            <p className="sub">Done counts the tasks assigned to each agent; Median task time counts the done tasks each agent worked on.</p>
          </>
        )}
      </Guard>
    </>
  )
}
