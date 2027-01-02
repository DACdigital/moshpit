import { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import type { OrderList, RoadmapPhase, RoadmapView } from '../api'
import { layout, type TaskRow, type TaskState } from '../lib/tasksLayout.js'
import '../timeline.css'
import { Rows, Selected } from './TaskRows'
import { cls, taskPath } from './taskTimelineShared'

const LANE: Record<RoadmapPhase['lane'], string> = { now: 'Now', next: 'Next', later: 'Later', done: 'Done' }
const STATES: TaskState[] = ['works now', 'built, not checked', 'being built', 'waiting', 'blocked']
const PHONE = '(max-width: 700px)'

function usePhone() {
  const [phone, setPhone] = useState(() => window.matchMedia(PHONE).matches)
  useEffect(() => {
    const m = window.matchMedia(PHONE)
    const change = () => setPhone(m.matches)
    m.addEventListener('change', change)
    return () => m.removeEventListener('change', change)
  }, [])
  return phone
}

type Shared = {
  pid: string; view: RoadmapView; rows: TaskRow[]; shown: Set<string>; toggle: (phase: string) => void
}

/** The Tasks level of the roadmap: one row per functionality, one box per task, left to right in one shared sequence.
 * A phone starts with the list, a wider screen with the rows. */
export default function TaskTimeline({ pid, view, order }: { pid: string; view: RoadmapView; order: OrderList | null }) {
  const phone = usePhone()
  const [chosen, setChosen] = useState<'list' | 'rows' | null>(null)
  const [shown, setShown] = useState<Set<string>>(new Set()) // done milestones whose functionalities are open
  const [selected, setSelected] = useState<string | null>(null)
  const laid = useMemo(() => layout(view), [view])
  const mode = chosen ?? (phone ? 'list' : 'rows')
  const toggle = (id: string) => setShown((s) => { const next = new Set(s); if (!next.delete(id)) next.add(id); return next })
  useEffect(() => {
    if (!selected) return
    const escape = (e: KeyboardEvent) => { if (e.key === 'Escape') setSelected(null) }
    window.addEventListener('keydown', escape)
    return () => window.removeEventListener('keydown', escape)
  }, [selected])
  const closed = view.phases.filter((p) => p.lane === 'done' && p.items.length > 0)

  return (
    <div className="tasks-level">
      <p className="tl-order"><Link to={`/p/${pid}/roadmap/order`}>Change what comes next in Order</Link></p>
      <div className="seg" role="group" aria-label="Layout">
        {(['list', 'rows'] as const).map((m) => (
          <button key={m} type="button" aria-pressed={mode === m} onClick={() => setChosen(m)}>{m === 'list' ? 'List' : 'Rows'}</button>
        ))}
      </div>
      {mode === 'list'
        ? <TaskList pid={pid} view={view} rows={laid.rows} shown={shown} toggle={toggle} />
        : <>
          {closed.map((p) => (
            <Collapse key={p.id} p={p} open={shown.has(p.id)} toggle={toggle} named={closed.length > 1} />
          ))}
          {view.phases.filter((p) => !laid.milestones.some((m) => m.id === p.id)).map((p) => (
            <p key={p.id} className="tl-empty"><span className="pill">{LANE[p.lane]}</span> {p.name}: no tasks yet</p>
          ))}
          <Rows view={view} rows={laid.rows} shown={shown} phone={phone} milestones={laid.milestones} now={laid.now} selected={selected} select={setSelected} />
          {selected && <Selected pid={pid} rows={laid.rows} id={selected} order={order} />}
          <div className="tl-key" aria-label="Task states">{STATES.map((s) => <span key={s} className={cls(s)}>{s}</span>)}</div>
        </>}
    </div>
  )
}

function Collapse({ p, open, toggle, named }: { p: RoadmapPhase; open: boolean; toggle: (id: string) => void; named?: boolean }) {
  return (
    <button type="button" className="btn btn-line tl-collapse" aria-expanded={open} onClick={() => toggle(p.id)}>
      {named ? `${p.id}: ` : ''}{open ? 'Hide' : 'Show'} {p.items.length} {p.items.length === 1 ? 'functionality' : 'functionalities'}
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
                        <span>{t.title}{t.stepFull.startsWith('steps') && <small> ({t.stepFull})</small>}</span><span>{t.state}</span>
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
