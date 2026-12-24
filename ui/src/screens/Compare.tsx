import { useRef, useState } from 'react'
import { Navigate } from 'react-router-dom'
import { api, type CompareRow } from '../api'
import { useAsync } from '../hooks'
import { useProject } from '../Shell'
import { Avatar, Icon, RoleTag, specFor } from '../lib/avatar'
import { Empty, Guard, PageHead } from '../ui'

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
  if (!pid) return <Navigate to="/" replace />
  const d = q.data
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
            <table className="t cmp">
              <thead>
                <tr><th>Agent</th>{COLS.map((c) => <th key={c.key} className="num">{c.label}</th>)}</tr>
              </thead>
              <tbody>
                {d.agents.map((r) => (
                  <tr key={r.agent.id}>
                    <td>
                      <span className="row" style={{ gap: 8 }}>
                        <Avatar spec={specFor(roleObj(d.role), r.agent)} size={28} />
                        <b>{r.agent.stage_name}</b>
                        <RoleTag role={roleObj(d.role)} label={roleObj(d.role)?.label ?? d.role} bare />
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
                  </tr>
                ))}
              </tbody>
            </table>
          </>
        )}
      </Guard>
    </>
  )
}
