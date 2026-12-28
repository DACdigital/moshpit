import { useCallback, useState } from 'react'
import { Navigate } from 'react-router-dom'
import { api, type ReorderBody, type RoadmapDraft, type RoadmapItem, type RoadmapPhase } from '../api'
import { useAsync } from '../hooks'
import { Icon } from '../lib/avatar'
import { useProject } from '../Shell'
import '../roadmap.css'
import { FutureCard, FutureForm, PlanBox } from './FutureMilestone'
import { RoadmapViews } from './OrderView'
import StructuredDraft from './RoadmapDraft'
import { Empty, ErrorBox, Guard, PageHead } from '../ui'

const LANE: Record<RoadmapPhase['lane'], string> = { now: 'Now', next: 'Next', later: 'Later', done: 'Done' }

type Move = ReorderBody & { label: string }

/** The roadmap: phases in order (Now, Next, Later), priority inside each, what waits for what. No calendar.
 * Progress is tasks done plus scenarios passed. The PO reorders; each move is recorded as a decision. */
export default function Roadmap() {
  const { pid, tick, detail } = useProject()
  const [rev, setRev] = useState(0)
  const [form, setForm] = useState<{ m: RoadmapPhase | null } | null>(null)
  const closeForm = useCallback(() => setForm(null), [])
  const [planning, setPlanning] = useState<RoadmapPhase | null>(null)
  const closePlan = useCallback(() => setPlanning(null), [])
  const nextQ = useAsync(() => (pid ? api.next(pid) : Promise.resolve(null)), [pid, rev], tick)
  const planMore = nextQ.data?.action.do === 'plan_more'
  const [move, setMove] = useState<Move | null>(null)
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<unknown>(null)
  const [done, setDone] = useState<string | null>(null)
  const [warn, setWarn] = useState<string[]>([])
  const q = useAsync(() => (pid ? api.roadmapView(pid) : Promise.resolve({ phases: [] })), [pid, rev], tick)
  if (!pid) return <Navigate to="/" replace />
  const phases = q.data?.phases ?? []
  const draft = q.data?.draft ?? null
  const structured = q.data?.draft_structured ?? null
  const planned = phases.filter((p) => !p.future)
  const kept = phases.filter((p) => p.future)
  const canKeep = detail?.current_phase === 'build' && planned.some((p) => p.items.length > 0)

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
  const onDrop = (kind: 'milestone' | 'item', id: string, position: number, e: React.DragEvent, phase = '') => {
    e.preventDefault()
    const from = e.dataTransfer.getData('text/plain')
    if (from === `${kind}:${id}`) return
    const [k, fid, fromPhase] = from.split(':')
    if (k !== kind || !fid || (kind === 'item' && fromPhase !== phase)) return
    const dragged = kind === 'item' ? phases.flatMap((p) => p.items).find((i) => i.id === fid) : phases.find((p) => p.id === fid)
    if (!dragged) return
    // planned milestones and cards are two lists: a move across them would be recorded and seen nowhere
    if ('future' in dragged && dragged.future !== phases.find((p) => p.id === id)?.future) return
    ask({ kind, id: fid, position, reason: '', label: 'name' in dragged ? dragged.name : dragged.title })
  }

  return (
    <>
      <PageHead title="Roadmap" sub="Phases and priority. No dates." />
      <div className="roadmap-bar">
        <RoadmapViews pid={pid} on="timeline" />
        {canKeep && <button type="button" className="btn btn-line btn-sm" onClick={() => setForm({ m: null })}><Icon name="plus" />Add a milestone</button>}
      </div>
      {form && <FutureForm pid={pid} m={form.m} onClose={closeForm} onSaved={() => { setForm(null); setRev((n) => n + 1) }} />}
      {planning && <PlanBox pid={pid} m={planning} onClose={closePlan}
        onStarted={(said) => { setPlanning(null); setWarn([]); setDone(said); setRev((n) => n + 1) }} />}
      {done && <div className="note" role="status">{done}{warn.map((w, i) => <div key={i}>Note: {w}</div>)}</div>}
      <Guard loading={q.loading} error={q.error} what="the roadmap">
        {phases.length === 0
          ? (structured && structured.phases.length > 0
            ? <StructuredDraft draft={structured} />
            : draft
            ? <Draft draft={draft} />
            : <Empty icon="list" title="No roadmap yet">When the planner has written the plan, its phases and their order show up here.</Empty>)
          : <div className="stack roadmap">
            {planned.map((p, i) => (
              <PhaseCard key={p.id} p={p} before={planned[i - 1]} after={planned[i + 1]} move={move} reason={reason} busy={busy} err={err}
                setReason={setReason} ask={ask} cancel={() => setMove(null)} save={save} onDrop={onDrop} />
            ))}
            {kept.length > 0 && <section className="later" aria-labelledby="later-h">
              <h2 id="later-h">Not planned yet</h2>
              <div className="later-grid">{kept.map((m, i) => (
                <FutureCard key={m.id} m={m} next={i === 0 && !planned.some((p) => p.lane === 'next')} onEdit={() => setForm({ m })}
                  onPlan={planMore ? () => { setDone(null); setPlanning(m) } : undefined}
                  onDrop={(e) => onDrop('milestone', m.id, m.position, e)}
                  movers={kept.length > 1 && <Mover label={m.name} first={i === 0} last={i === kept.length - 1}
                    up={() => ask({ kind: 'milestone', id: m.id, position: kept[i - 1].position, reason: '', label: m.name })}
                    down={() => ask({ kind: 'milestone', id: m.id, position: kept[i + 1].position, reason: '', label: m.name })} />}>
                  {move?.kind === 'milestone' && move.id === m.id &&
                    <ReasonForm move={move} reason={reason} busy={busy} err={err} setReason={setReason} cancel={() => setMove(null)} save={save} />}
                </FutureCard>
              ))}</div>
            </section>}
          </div>}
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

type CardProps = {
  p: RoadmapPhase; before?: RoadmapPhase; after?: RoadmapPhase; move: Move | null; reason: string; busy: boolean; err: unknown
  setReason: (s: string) => void; ask: (m: Move) => void; cancel: () => void; save: () => void
  onDrop: (kind: 'milestone' | 'item', id: string, position: number, e: React.DragEvent, phase?: string) => void
}

function PhaseCard({ p, before, after, move, reason, busy, err, setReason, ask, cancel, save, onDrop }: CardProps) {
  const pr = p.progress
  const mine = move?.kind === 'milestone' && move.id === p.id
  return (
    <section className={`card phase lane-${p.lane}`} aria-label={`${LANE[p.lane]}: ${p.name}`}
      onDragOver={(e) => e.preventDefault()} onDrop={(e) => onDrop('milestone', p.id, p.position, e)}>
      <div className="phase-h" draggable onDragStart={(e) => e.dataTransfer.setData('text/plain', `milestone:${p.id}`)}>
        <span className="pill cyan">{LANE[p.lane]}</span>
        <h2 className="t">{p.name}</h2>
        <span className="grow" />
        <Mover label={p.name} first={!before} last={!after}
          up={() => before && ask({ kind: 'milestone', id: p.id, position: before.position, reason: '', label: p.name })}
          down={() => after && ask({ kind: 'milestone', id: p.id, position: after.position, reason: '', label: p.name })} />
      </div>
      <div className="rbar" role="progressbar" aria-valuenow={pr.pct} aria-valuemin={0} aria-valuemax={100}
        aria-label={`${p.name} progress`}><i style={{ width: `${pr.pct}%` }} /></div>
      <p className="detail">{pr.pct}% - {pr.tasks_done} of {pr.tasks_total} tasks done, {pr.scenarios_pass} of {pr.scenarios_total} scenarios passed</p>
      {p.blocked_by.length > 0 && <Chips list={p.blocked_by} />}
      {mine && <ReasonForm move={move} reason={reason} busy={busy} err={err} setReason={setReason} cancel={cancel} save={save} />}
      <ol className="items">
        {p.items.map((it, n) => (
          <ItemRow key={it.id} it={it} first={n === 0} last={n === p.items.length - 1} move={move} reason={reason} busy={busy} err={err}
            setReason={setReason} cancel={cancel} save={save}
            up={() => ask({ kind: 'item', id: it.id, position: n, reason: '', label: it.title })}
            down={() => ask({ kind: 'item', id: it.id, position: n + 2, reason: '', label: it.title })}
            onDrop={(e) => onDrop('item', it.id, n + 1, e, p.id)} phase={p.id} />
        ))}
      </ol>
    </section>
  )
}

function ItemRow({ phase, it, first, last, move, reason, busy, err, setReason, cancel, save, up, down, onDrop }: {
  phase: string; it: RoadmapItem; first: boolean; last: boolean; move: Move | null; reason: string; busy: boolean; err: unknown
  setReason: (s: string) => void; cancel: () => void; save: () => void; up: () => void; down: () => void; onDrop: (e: React.DragEvent) => void
}) {
  const sc = it.scenarios
  const mine = move?.kind === 'item' && move.id === it.id
  return (
    <li className="item"
      onDragOver={(e) => e.preventDefault()} onDrop={(e) => { e.stopPropagation(); onDrop(e) }}>
      <div className="item-h" draggable onDragStart={(e) => { e.stopPropagation(); e.dataTransfer.setData('text/plain', `item:${it.id}:${phase}`) }}>
        <span className="prio" aria-label={`Priority ${it.priority}`}>{it.priority}</span>
        <span className="item-t"><b>{it.id}</b> {it.title}</span>
        <Mover label={it.title} first={first} last={last} up={up} down={down} />
      </div>
      <p className="detail">
        {it.status.replace(/_/g, ' ')} - {it.tasks_done}/{it.tasks_total} tasks - {sc.pass} pass, {sc.fail} fail, {sc.not_run} not run
        {it.human_step && ' - human step'}
      </p>
      {it.blocked_by.length > 0 && <Chips list={it.blocked_by} />}
      {mine && <ReasonForm move={move} reason={reason} busy={busy} err={err} setReason={setReason} cancel={cancel} save={save} />}
    </li>
  )
}

function Chips({ list }: { list: { kind: string; text: string }[] }) {
  return <div className="chips">{list.map((b, i) => <span key={i} className={`chip ${b.kind === 'stuck' ? 'danger' : b.kind === 'human' ? 'gold' : ''}`}>{b.text}</span>)}</div>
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
