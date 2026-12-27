import { useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import type { RoadmapPhase, RoadmapView } from '../api'
import { layout, type TaskRow, type TaskState } from '../lib/tasksLayout.js'
import '../timeline.css'

const LANE: Record<RoadmapPhase['lane'], string> = { now: 'Now', next: 'Next', later: 'Later', done: 'Done' }
const cls = (state: TaskState) => `s-${state.replace(/[^a-z]+/g, '-')}`

type Shared = {
  pid: string; view: RoadmapView; rows: TaskRow[]; shown: Set<string>; toggle: (phase: string) => void
}

/** The Tasks level of the roadmap: each functionality with its tasks under the steps they build. */
export default function TaskTimeline({ pid, view }: { pid: string; view: RoadmapView }) {
  const [shown, setShown] = useState<Set<string>>(new Set()) // done milestones whose functionalities are open
  const laid = useMemo(() => layout(view), [view])
  const toggle = (id: string) => setShown((s) => { const next = new Set(s); if (!next.delete(id)) next.add(id); return next })
  return (
    <div className="tasks-level">
      <p className="tl-order"><Link to={`/p/${pid}/roadmap/order`}>Change what comes next in Order</Link></p>
      <TaskList pid={pid} view={view} rows={laid.rows} shown={shown} toggle={toggle} />
    </div>
  )
}

function Collapse({ p, open, toggle }: { p: RoadmapPhase; open: boolean; toggle: (id: string) => void }) {
  return (
    <button type="button" className="btn btn-line tl-collapse" aria-expanded={open} onClick={() => toggle(p.id)}>
      {open ? 'Hide' : 'Show'} {p.items.length} {p.items.length === 1 ? 'functionality' : 'functionalities'}
    </button>
  )
}

/** Why a functionality cannot move, in words. */
function reasons(view: RoadmapView, id: string): string[] {
  const items = view.phases.flatMap((p) => p.items)
  const item = items.find((i) => i.id === id)
  if (!item) return []
  if (item.in_loop) return ['Waits in a loop: nothing here can start']
  const title = (ref: string) => items.find((i) => i.id === ref)?.title ?? ref
  const waits = item.blocked_by.filter((b) => b.kind === 'item').map((b) => title(b.ref))
  const out = waits.length ? [`Waits for: ${waits.join(', ')}`] : []
  if (item.blocked_by.some((b) => b.kind === 'stuck')) out.push('A task is stuck: open it to answer')
  if (item.blocked_by.some((b) => b.kind === 'question')) out.push('A blocking question is open')
  if (item.blocked_by.some((b) => b.kind === 'human')) out.push('Waits for you to mark it done')
  return out
}

const taskPath = (pid: string, id: string) => `/p/${pid}/outcomes?task=${encodeURIComponent(id)}`

function TaskList({ pid, view, rows, shown, toggle }: Shared) {
  return (
    <div className="tl-list">
      {view.phases.map((p) => {
        const done = p.lane === 'done'
        return (
          <section key={p.id} aria-label={`${LANE[p.lane]}: ${p.name}`}>
            <h2 className="tl-mh"><span className={`pill${p.lane === 'now' ? ' cyan' : ''}`}>{LANE[p.lane]}</span> {p.id} {p.name}</h2>
            <p className="muted">{done ? 'Closed: no plan can change it' : `${p.progress.tasks_done} of ${p.progress.tasks_total} tasks done`}</p>
            {done && p.items.length > 0 && <Collapse p={p} open={shown.has(p.id)} toggle={toggle} />}
            {(!done || shown.has(p.id)) && rows.filter((r) => r.phase === p.id).map((r) => (
              <article key={r.id} className="tl-card">
                <h3>{r.title}</h3>
                {reasons(view, r.id).map((w) => <p key={w} className="why">{w}</p>)}
                {r.steps.length === 0 && <p className="why">No tasks yet</p>}
                {r.steps.map((s) => (
                  <div key={s.n ?? 'loose'}>
                    <h4>{s.n === null ? 'Not linked to a step' : `${s.n}. ${s.name ?? s.text}`}</h4>
                    {s.tasks.map((t) => (
                      <Link key={t.id} className={`tl-item ${cls(t.state)}`} to={taskPath(pid, t.id)}>
                        <span>{t.title}{t.step.startsWith('steps') && <small> ({t.step})</small>}</span><span>{t.state}</span>
                      </Link>
                    ))}
                  </div>
                ))}
              </article>
            ))}
          </section>
        )
      })}
    </div>
  )
}
