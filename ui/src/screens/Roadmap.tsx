import { useCallback, useMemo, useState } from 'react'
import { Navigate, useNavigate } from 'react-router-dom'
import { api, type ReorderBody, type RoadmapDraft, type RoadmapPhase } from '../api'
import { useAsync } from '../hooks'
import { Icon } from '../lib/avatar'
import { useProject } from '../Shell'
import '../roadmap.css'
import { FutureCard, FutureForm, PlanBox } from './FutureMilestone'
import { RoadmapViews } from './OrderView'
import StructuredDraft from './RoadmapDraft'
import TaskTimeline from './TaskTimeline'
import { Empty, ErrorBox, Guard, PageHead, screenPath } from '../ui'

type Move = ReorderBody & { label: string }

/** The roadmap. While the planner has no plan: the architect's draft. Then the timeline, the tasks of each
 * functionality in one shared sequence, and the milestones kept for later as cards after it. No calendar. The order of the
 * open tasks is the Order view's; a move of a card is recorded as a decision. */
export default function Roadmap() {
  const { pid, tick, detail } = useProject()
  const [rev, setRev] = useState(0)
  // Only for why a task cannot start: the timeline is shown without it too.
  const order = useAsync(() => (pid ? api.taskOrder(pid) : Promise.resolve({ version: 0, tasks: [] })), [pid], tick)
  const [form, setForm] = useState<{ m: RoadmapPhase | null } | null>(null)
  const closeForm = useCallback(() => setForm(null), [])
  const [planning, setPlanning] = useState<RoadmapPhase | null>(null)
  const closePlan = useCallback(() => setPlanning(null), [])
  const nextQ = useAsync(() => (pid ? api.next(pid) : Promise.resolve(null)), [pid, rev], tick)
  const planMore = ['plan_more', 'start_milestone'].includes(nextQ.data?.action.do ?? '')
  const roundQ = useAsync(() => (pid ? api.round(pid) : Promise.resolve({ round: null })), [pid, rev], tick)
  const nav = useNavigate()
  const [startFailed, setStartFailed] = useState<unknown>(null)
  const [tickFailed, setTickFailed] = useState<unknown>(null)
  const [move, setMove] = useState<Move | null>(null)
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<unknown>(null)
  const [done, setDone] = useState<string | null>(null)
  const [warn, setWarn] = useState<string[]>([])
  const q = useAsync(() => (pid ? api.roadmapView(pid) : Promise.resolve({ phases: [] })), [pid, rev], tick)
  // the timeline draws planned work only; a milestone kept for later is a card after it
  const timeline = useMemo(() => q.data && { ...q.data, phases: q.data.phases.filter((p) => !p.future) }, [q.data])
  if (!pid) return <Navigate to="/" replace />
  const phases = q.data?.phases ?? []
  const draft = q.data?.draft ?? null
  const structured = q.data?.draft_structured ?? null
  const planned = phases.filter((p) => !p.future)
  const open = roundQ.data?.round && roundQ.data.round.status !== 'closed' ? roundQ.data.round : null
  const kept = phases.filter((p) => p.future)
  const canKeep = detail?.current_phase === 'build' && planned.some((p) => p.items.length > 0)
  const running = planned.filter((p) => p.items.length > 0 && p.lane !== 'done')
  // what it waits for: the kept milestone before it, and for the first the planned work
  const leadWords = (i: number) => {
    const before = i > 0 ? kept[i - 1].id : running.length === 1 ? running[0].id : running.length ? 'the planned work' : null
    return before ? `The lead may start this when ${before} is done` : 'The lead may start this one'
  }
  const goAhead = async (mid: string, on: boolean) => {
    setBusy(true); setTickFailed(null)
    try { await api.goAhead(pid, mid, on); setRev((n) => n + 1) } catch (e) { setTickFailed(e) } finally { setBusy(false) }
  }

  const ask = (m: Move) => { setMove(m); setReason(''); setErr(null); setDone(null); setWarn([]) }
  const save = async () => {
    if (!move || !reason.trim()) return
    setBusy(true); setErr(null)
    try {
      const { label: _label, ...body } = move
      const r = await api.reorderRoadmap(pid, { ...body, reason: reason.trim() })
      setDone(`Recorded as ${r.decision}.`)
      setWarn(r.warnings ?? [])
      setMove(null)
      setRev((n) => n + 1)
    } catch (e) { setErr(e) } finally { setBusy(false) }
  }
  const onDrop = (id: string, position: number, e: React.DragEvent) => {
    e.preventDefault()
    const [, from] = e.dataTransfer.getData('text/plain').split(':')
    const dragged = kept.find((m) => m.id === from) // anything else dropped here, a task's link too, moves nothing
    if (!dragged || from === id) return
    ask({ kind: 'milestone', id: dragged.id, position, reason: '', label: dragged.name })
  }

  return (
    <>
      <PageHead title="Roadmap" sub="Order, not dates" />
      <div className="roadmap-bar">
        <RoadmapViews pid={pid} on="timeline" />
        {q.data?.came_with_code && <button type="button" className="btn btn-line btn-sm" onClick={() => nav(screenPath(pid, 'where-next'))}>Where next?</button>}
        {canKeep && <button type="button" className="btn btn-line btn-sm" onClick={() => setForm({ m: null })}><Icon name="plus" />Add a milestone</button>}
      </div>
      {form && <FutureForm pid={pid} m={form.m} onClose={closeForm} onSaved={() => { setForm(null); setRev((n) => n + 1) }} />}
      {planning && <PlanBox pid={pid} m={planning} onClose={closePlan}
        onStarted={(said) => { setPlanning(null); setWarn([]); setDone(said); setRev((n) => n + 1) }} />}
      {done && <div className="note" role="status">{done}{warn.map((w, i) => <div key={i}>Note: {w}</div>)}</div>}
      {q.data && q.error != null && <ErrorBox error={q.error} what="The roadmap could not be loaded again." />}
      <Guard loading={q.loading && !q.data} error={q.data ? null : q.error} what="the roadmap">
        {phases.length === 0
          ? (structured && structured.phases.length > 0
            ? <StructuredDraft draft={structured} />
            : draft
            ? <Draft draft={draft} />
            : <Empty icon="list" title="No roadmap yet">When the planner has written the plan, its phases and their order show up here.</Empty>)
          : <>
            <TaskTimeline key={pid} pid={pid} view={timeline!} order={order.data} />
            <div className="stack roadmap">
            {kept.length > 0 && <section className="later" aria-labelledby="later-h">
              <h2 id="later-h">Not planned yet</h2>
              {startFailed ? <ErrorBox error={startFailed} what="Not started." /> : null}
              {tickFailed ? <ErrorBox error={tickFailed} what="Not saved." /> : null}
              <div className="later-grid">{kept.map((m, i) => (
                <FutureCard key={m.id} m={m} next={i === 0 && !planned.some((p) => p.lane === 'next')} onEdit={() => setForm({ m })}
                  onPlan={planMore ? () => { setDone(null); setPlanning(m) } : undefined}
                  onStart={roundQ.data && !open ? () => { setStartFailed(null); api.startRound(pid, m.id).then(() => nav(screenPath(pid, 'round')), setStartFailed) } : undefined}
                  round={open?.mid === m.id ? screenPath(pid, 'round') : undefined}
                  lead={detail?.autonomy === 'autonomous' && open?.mid !== m.id ? { label: leadWords(i), busy, set: (on) => void goAhead(m.id, on) } : undefined}
                  onDrop={(e) => onDrop(m.id, m.position, e)}
                  movers={kept.length > 1 && <Mover label={m.name} first={i === 0} last={i === kept.length - 1}
                    up={() => ask({ kind: 'milestone', id: m.id, position: kept[i - 1].position, reason: '', label: m.name })}
                    down={() => ask({ kind: 'milestone', id: m.id, position: kept[i + 1].position, reason: '', label: m.name })} />}>
                  {move?.kind === 'milestone' && move.id === m.id &&
                    <ReasonForm move={move} reason={reason} busy={busy} err={err} setReason={setReason} cancel={() => setMove(null)} save={save} />}
                </FutureCard>
              ))}</div>
            </section>}
            </div>
          </>}
      </Guard>
    </>
  )
}

/** The architect's draft. The server sends plain-text blocks; they are shown as text nodes, never as markup. */
function Draft({ draft }: { draft: RoadmapDraft }) {
  const items = draft.blocks.reduce<(typeof draft.blocks)[]>((groups, b) => {
    const last = groups[groups.length - 1]
    if (b.kind === 'bullet' && last && last[0].kind === 'bullet') last.push(b)
    else groups.push([b])
    return groups
  }, [])
  return (
    <section className="card draft" aria-label="Draft roadmap">
      <div className="phase-h"><h2>Roadmap</h2><span className="pill">Draft</span></div>
      <p className="muted">From discovery. The planner replaces it when the roadmap is written.</p>
      {items.map((g, i) => g[0].kind === 'bullet'
        ? <ul key={i}>{g.map((b, j) => <li key={j}>{b.text}</li>)}</ul>
        : g[0].kind === 'heading' ? <h3 key={i}>{g[0].text}</h3> : <p key={i}>{g[0].text}</p>)}
    </section>
  )
}

function Mover({ label, first, last, up, down }: { label: string; first: boolean; last: boolean; up: () => void; down: () => void }) {
  return (
    <span className="mover">
      <button type="button" className="btn btn-line btn-sm mv up" disabled={first} onClick={up} aria-label={`Move ${label} up`}><Icon name="chevron" /></button>
      <button type="button" className="btn btn-line btn-sm mv down" disabled={last} onClick={down} aria-label={`Move ${label} down`}><Icon name="chevron" /></button>
    </span>
  )
}

function ReasonForm({ move, reason, busy, err, setReason, cancel, save }: {
  move: Move | null; reason: string; busy: boolean; err: unknown; setReason: (s: string) => void; cancel: () => void; save: () => void
}) {
  if (!move) return null
  return (
    <form className="reason" onSubmit={(e) => { e.preventDefault(); save() }}>
      <label>Why move {move.label}? This is recorded as a decision.
        <textarea value={reason} onChange={(e) => setReason(e.target.value)} rows={2} maxLength={2000} required />
      </label>
      {err ? <ErrorBox error={err} what="Not moved." /> : null}
      <div className="row">
        <button type="submit" className="btn btn-go btn-sm" disabled={busy || !reason.trim()}>Record and move</button>
        <button type="button" className="btn btn-line btn-sm" onClick={cancel}>Cancel</button>
      </div>
    </form>
  )
}
