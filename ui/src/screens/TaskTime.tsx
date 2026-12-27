import { api } from '../api'
import { useAsync } from '../hooks'
import { Guard } from '../ui'
import { duration } from './Time'

const PARTS: [string, string][] = [['building', 'Building'], ['review_wait', 'Waiting for review'], ['review', 'Review'], ['fixes', 'Fixes']]
const APART: [string, string][] = [['limit', 'Waiting for the limit'], ['person', 'Waiting for a person'], ['crew_paused', 'Crew paused'], ['server_stopped', 'Server stopped'], ['unknown', 'Not known']]
const HEAD = { merged: 'Start to merge', open: 'Since the start, still open', end_unknown: 'Start to merge: not known' }

/** Where one task's time went. */
export function TaskTime({ pid, tid, tick }: { pid: string; tid: string; tick: number }) {
  const q = useAsync(() => api.taskTime(pid, tid), [pid, tid], tick)
  const d = q.data
  const total = d?.parts ? Object.values(d.parts).reduce((a, b) => a + b, 0) : 0
  const rows = (keys: [string, string][]) => keys.map(([k, label]) => (
    <tr key={k}><td>{label}</td><td className="num">{d?.parts ? duration(d.parts[k] ?? 0) : 'not known'}</td></tr>
  ))
  return (
    <section className="card" aria-label="Task time">
      <div className="t">Time</div>
      <Guard loading={q.loading} error={q.error} what="the task time">
        {d && (
          <>
            <p className="detail">
              {d.state === 'no_data' ? 'No run of this task is recorded.'
                : `${HEAD[d.state]}${d.state === 'end_unknown' ? '. Up to the last run' : ''}: ${duration(total)}`}
            </p>
            <table className="t" aria-label="Task time">
              <tbody>{rows(PARTS)}{rows(APART)}</tbody>
            </table>
            <p className="sub">Within a run, idle time and waiting for the lead or CI count as part of that run.</p>
            <p className="sub">Waiting for review may include time the server was not running: a stop between runs is not recorded.</p>
          </>
        )}
      </Guard>
    </section>
  )
}
