import { useState } from 'react'
import { api, type TimePeriod } from '../api'
import { useAsync } from '../hooks'
import { ErrorBox, Loading } from '../ui'
import { BY_WORK, duration, PERIODS, sum, tasksText, WAITING, WORK } from './Time'

const count = (v: number | null) => (v === null ? 'n/a' : v.toLocaleString('en-US'))

/** The time figures of one agent, on its detail dialog. */
export function AgentTime({ pid, aid }: { pid: string; aid: string }) {
  const [period, setPeriod] = useState<TimePeriod>('all')
  const q = useAsync(() => api.time(pid, { period }), [pid, period])
  const a = q.data?.agents.find((x) => x.agent_id === aid)
  const rows: [string, string][] = a ? [
    ['Agent hours', duration(a.agent_seconds)],
    ...WORK.map(([k, label]): [string, string] => [label, duration(a.kinds[k] ?? 0)]),
    ['Waiting', duration(sum(a.kinds, WAITING))],
    ['Not known', duration(a.kinds.unknown ?? 0)],
    ...BY_WORK.map(([k, label]): [string, string] => [label, duration(a.by_work[k] ?? 0)]),
    ['Tasks done', String(a.tasks_done)],
    ['Median time per task', `${a.median_task_seconds === null ? 'n/a' : duration(a.median_task_seconds)} (${tasksText(a.tasks_done)})`],
    ['Review rounds per task', `${a.review_rounds === null ? 'n/a' : a.review_rounds.toFixed(1)} (${tasksText(a.reviewed_tasks)})`],
    ['First-review approvals', `${a.first_pass === null ? 'n/a' : `${Math.round(a.first_pass * 100)}%`} (${tasksText(a.reviewed_tasks)})`],
    ['Tokens in', count(a.tokens_in)],
    ['Tokens out', count(a.tokens_out)],
  ] : []
  return (
    <section aria-label="Time">
      <h4>Time</h4>
      <label className="row" style={{ gap: 8 }}>
        <span className="sub">Period</span>
        <select value={period} onChange={(e) => setPeriod(e.target.value as TimePeriod)} aria-label="Time period" style={{ width: 'auto' }}>
          {PERIODS.map(([v, text]) => <option key={v} value={v}>{text}</option>)}
        </select>
      </label>
      {q.error ? <ErrorBox error={q.error} what="Could not load the time figures." />
        : !q.data ? <Loading />
          : !a ? <p>No time recorded in this period.</p>
            : (
                <>
                  <dl>{rows.map(([name, value]) => <div key={name} style={{ display: 'contents' }}><dt>{name}</dt><dd>{value}</dd></div>)}</dl>
                  <p className="sub">Tokens are those of whole runs with time in the period; a run that recorded none adds nothing.</p>
                </>
              )}
      <p className="sub">Tasks done and median time per task count the tasks this agent worked on that were marked done in the period.</p>
    </section>
  )
}
