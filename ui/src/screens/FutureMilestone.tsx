import { useCallback, useRef, useState, type DragEvent, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { api, ApiError, errText, type FutureBody, type RoadmapPhase } from '../api'
import { Confirm, ErrorBox, Modal, screenPath } from '../ui'

const MAX_FEATURES = 10
const MAX_FEATURE = 200
const ASKS: Record<string, string> = { PLANNER_ASKS_PO: 'inbox', PLANNER_ASKS: 'approvals' }

/** `busy` of a box that sends something. While it is set the box does not close: its answer is said in it. `close` stays
 * the same between renders, as the dialog would take the focus again. */
function useBusyClose(onClose: () => void) {
  const [busy, set] = useState(false)
  const held = useRef(false)
  const setBusy = useCallback((b: boolean) => { held.current = b; set(b) }, [])
  const close = useCallback(() => { if (!held.current) onClose() }, [onClose])
  return { busy, setBusy, close }
}

/** A milestone kept for later: a name, a goal and rough features. `movers` and `children` are the page's reorder controls. */
export function FutureCard({ m, next, onEdit, onPlan, movers, children, onDrop }: {
  m: RoadmapPhase; next: boolean; onEdit: () => void; onPlan?: () => void; movers?: ReactNode; children?: ReactNode; onDrop: (e: DragEvent) => void
}) {
  return (
    <article className="card future" aria-label={`${m.id} ${m.name}`} onDragOver={(e) => e.preventDefault()} onDrop={onDrop}>
      <div className="phase-h" draggable onDragStart={(e) => e.dataTransfer.setData('text/plain', `milestone:${m.id}`)}>
        <span className="pill cyan">{next ? 'Next' : 'Later'}</span>
        <span className="pill">Only a sketch</span>
        <span className="grow" />
        {movers}
      </div>
      <h2>{m.id} {m.name}</h2>
      <p>{m.goal}</p>
      {m.features && m.features.length > 0 && <ul>{m.features.map((f, i) => <li key={i}>{f}</li>)}</ul>}
      {children}
      <div className="row wrap">
        <button type="button" className="btn btn-line btn-sm" onClick={onEdit}>Edit</button>
        {onPlan && <button type="button" className="btn btn-line btn-sm" onClick={onPlan}>Plan this now</button>}
      </div>
    </article>
  )
}

/** "Plan more work" filled in from a kept card. The card leaves only once the planner is running: a refused, failed or
 * queued start keeps it. `onClose` must not change between renders. */
export function PlanBox({ pid, m, onClose, onStarted }: { pid: string; m: RoadmapPhase; onClose: () => void; onStarted: (said: string) => void }) {
  const [note, setNote] = useState(() => [m.name, m.goal, ...(m.features ?? []).map((f) => `- ${f}`)].join('\n'))
  const { busy, setBusy, close } = useBusyClose(onClose)
  const [err, setErr] = useState<unknown>(null)
  const asks = err instanceof ApiError ? ASKS[err.code] : undefined
  const send = async () => {
    setBusy(true); setErr(null)
    try {
      const run = await api.planningStart(pid, note.trim())
      if (run.status === 'failed') throw new Error(`The planner did not start: ${run.exit_reason ?? 'see Runs'}`)
      if (run.state === 'queued') {
        onStarted(`The planner is queued and starts when a slot is free. ${m.name} stays here: remove it with Edit once the plan has it.`)
        return
      }
    } catch (e) { setErr(e); setBusy(false); return }
    try {
      await api.removeFuture(pid, m.id)
      onStarted(`The planner started on ${m.name}.`)
    } catch (e) { onStarted(`The planner started on ${m.name}, but its card could not be removed: ${errText(e)}`) }
  }
  return (
    <Modal title={`Plan ${m.id} now`} onClose={close}>
      <form onSubmit={(e) => { e.preventDefault(); void send() }}>
        <div className="field">
          <label htmlFor="fm-plan">What do you want planned?</label>
          <textarea id="fm-plan" rows={8} maxLength={8000} value={note} disabled={busy} onChange={(e) => setNote(e.target.value)} />
        </div>
        {err ? <ErrorBox error={err} /> : null}
        {asks && <p><Link to={screenPath(pid, asks)}>See what it asks</Link></p>}
        <div className="row">
          <button type="button" className="btn btn-line" disabled={busy} onClick={close}>Cancel</button>
          <button type="submit" className="btn btn-go" disabled={busy || !note.trim()}>Plan more work</button>
        </div>
      </form>
    </Modal>
  )
}

/** Keeps a new milestone for later, or changes or removes a kept one (`m`). `onClose` must not change between renders:
 * the dialog would take the focus again. */
export function FutureForm({ pid, m, onClose, onSaved }: { pid: string; m: RoadmapPhase | null; onClose: () => void; onSaved: () => void }) {
  const [name, setName] = useState(m?.name ?? '')
  const [goal, setGoal] = useState(m?.goal ?? '')
  const [features, setFeatures] = useState((m?.features ?? []).join('\n'))
  const [removing, setRemoving] = useState(false)
  const { busy, setBusy, close } = useBusyClose(onClose)
  const [err, setErr] = useState<{ error: unknown; what: string } | null>(null)
  const lines = features.split('\n').map((l) => l.trim()).filter(Boolean)
  const tooMany = lines.length > MAX_FEATURES || lines.some((l) => l.length > MAX_FEATURE)
  const ready = !busy && !tooMany && !!name.trim() && !!goal.trim()

  const send = async (call: () => Promise<unknown>, what = 'Not saved.') => {
    setBusy(true); setErr(null); setRemoving(false)
    try { await call(); onSaved() } catch (error) { setErr({ error, what }); setBusy(false) }
  }
  const save = () => {
    const body: FutureBody = { name: name.trim(), goal: goal.trim(), features: lines }
    void send(() => (m ? api.editFuture(pid, m.id, body) : api.addFuture(pid, body)))
  }

  if (m && removing) {
    return <Confirm title={`Remove ${m.id}?`} text={`${m.name} leaves the roadmap. No work is lost: it was not planned yet.`}
      ok="Remove" danger onOk={() => void send(() => api.removeFuture(pid, m.id), 'Not removed.')} onCancel={() => setRemoving(false)} />
  }
  return (
    <Modal title={m ? `Change ${m.id}` : 'What do you want next?'} onClose={close}>
      {!m && <p>A few words are enough. When the milestone starts, the analyst asks you the rest.</p>}
      <form onSubmit={(e) => { e.preventDefault(); if (ready) save() }}>
        <div className="field">
          <label htmlFor="fm-name">Name</label>
          <input id="fm-name" type="text" value={name} maxLength={80} onChange={(e) => setName(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor="fm-goal">What should be better then?</label>
          <textarea id="fm-goal" value={goal} maxLength={500} onChange={(e) => setGoal(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor="fm-features">Rough features, one per line</label>
          <textarea id="fm-features" value={features} onChange={(e) => setFeatures(e.target.value)} />
        </div>
        {tooMany && <ErrorBox error={new Error(`At most ${MAX_FEATURES} features, ${MAX_FEATURE} characters each.`)} />}
        {err ? <ErrorBox error={err.error} what={err.what} /> : null}
        {!m && <p className="meta">For later costs nothing: no agent works on it.</p>}
        <div className="row">
          {m && <button type="button" className="btn btn-line start" disabled={busy} onClick={() => setRemoving(true)}>Remove</button>}
          <button type="button" className="btn btn-line" disabled={busy} onClick={close}>Cancel</button>
          <button type="submit" className="btn btn-go" disabled={!ready}>{m ? 'Save' : 'Keep for later'}</button>
        </div>
      </form>
    </Modal>
  )
}
