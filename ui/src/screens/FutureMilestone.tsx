import { useState, type DragEvent, type ReactNode } from 'react'
import { api, type FutureBody, type RoadmapPhase } from '../api'
import { Confirm, ErrorBox, Modal } from '../ui'

const MAX_FEATURES = 10
const MAX_FEATURE = 200

/** A milestone kept for later: a name, a goal and rough features. `movers` and `children` are the page's reorder controls. */
export function FutureCard({ m, next, onEdit, movers, children, onDrop }: {
  m: RoadmapPhase; next: boolean; onEdit: () => void; movers?: ReactNode; children?: ReactNode; onDrop: (e: DragEvent) => void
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
      <div className="row"><button type="button" className="btn btn-line btn-sm" onClick={onEdit}>Edit</button></div>
    </article>
  )
}

/** Keeps a new milestone for later, or changes or removes a kept one (`m`). `onClose` must not change between renders:
 * the dialog would take the focus again. */
export function FutureForm({ pid, m, onClose, onSaved }: { pid: string; m: RoadmapPhase | null; onClose: () => void; onSaved: () => void }) {
  const [name, setName] = useState(m?.name ?? '')
  const [goal, setGoal] = useState(m?.goal ?? '')
  const [features, setFeatures] = useState((m?.features ?? []).join('\n'))
  const [removing, setRemoving] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<unknown>(null)
  const lines = features.split('\n').map((l) => l.trim()).filter(Boolean)
  const tooMany = lines.length > MAX_FEATURES || lines.some((l) => l.length > MAX_FEATURE)
  const ready = !busy && !tooMany && !!name.trim() && !!goal.trim()

  const send = async (call: () => Promise<unknown>) => {
    setBusy(true); setErr(null); setRemoving(false)
    try { await call(); onSaved() } catch (e) { setErr(e); setBusy(false) }
  }
  const save = () => {
    const body: FutureBody = { name: name.trim(), goal: goal.trim(), features: lines }
    void send(() => (m ? api.editFuture(pid, m.id, body) : api.addFuture(pid, body)))
  }

  if (m && removing) {
    return <Confirm title={`Remove ${m.id}?`} text={`${m.name} leaves the roadmap. No work is lost: it was not planned yet.`}
      ok="Remove" danger onOk={() => void send(() => api.removeFuture(pid, m.id))} onCancel={() => setRemoving(false)} />
  }
  return (
    <Modal title={m ? `Change ${m.id}` : 'What do you want next?'} onClose={onClose}>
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
        {err ? <ErrorBox error={err} what="Not saved." /> : null}
        {!m && <p className="meta">For later costs nothing: no agent works on it.</p>}
        <div className="row">
          {m && <button type="button" className="btn btn-line" disabled={busy} onClick={() => setRemoving(true)}>Remove</button>}
          <button type="button" className="btn btn-line" onClick={onClose}>Cancel</button>
          <button type="submit" className="btn btn-go" disabled={!ready}>{m ? 'Save' : 'Keep for later'}</button>
        </div>
      </form>
    </Modal>
  )
}
