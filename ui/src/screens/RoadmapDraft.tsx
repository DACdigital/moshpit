import { useState } from 'react'
import type { RoadmapDraftItem, RoadmapDraftPhase, RoadmapDraftStructured } from '../api'

/** The architect's structured draft: phases as lanes, items as cards. Every string here is agent text and is
 * rendered as a text node only: no markup, no markdown, and no links (an epics value is never an anchor). */
export default function RoadmapDraft({ draft }: { draft: RoadmapDraftStructured }) {
  const [hl, setHl] = useState<string | null>(null)
  const titles = new Map<string, string>()
  for (const p of draft.phases) {
    titles.set(p.id, p.name)
    for (const it of p.items) titles.set(it.id, it.title)
  }
  const go = (id: string) => {
    setHl((cur) => (cur === id ? null : id))
    // the chip tap also brings the target into view (it may be in another lane)
    requestAnimationFrame(() => document.querySelector(`[data-draft-id="${CSS.escape(id)}"]`)?.scrollIntoView?.({ block: 'nearest' }))
  }
  return (
    <div className="stack roadmap draft-lanes" aria-label="Draft roadmap">
      <div className="draft-head">
        <span className="pill">Draft</span>
        <span className="muted">Replaced when the planner writes the roadmap.</span>
      </div>
      {draft.phases.map((p) => <Lane key={p.id} p={p} hl={hl} titles={titles} go={go} />)}
    </div>
  )
}

function Lane({ p, hl, titles, go }: { p: RoadmapDraftPhase; hl: string | null; titles: Map<string, string>; go: (id: string) => void }) {
  const [open, setOpen] = useState(false)
  return (
    <section className={`card draft-lane${hl === p.id ? ' draft-hl' : ''}`} data-draft-id={p.id} aria-label={`Draft: ${p.name}`}>
      <div className="draft-lane-head">
        <span className="pill">Draft</span>
        <h2 className="t">{p.name}</h2>
        <After list={p.after} titles={titles} go={go} hl={hl} />
      </div>
      <p className="detail">{p.goal}</p>
      <button type="button" className="draft-exit" aria-expanded={open} onClick={() => setOpen((o) => !o)}>{p.exit_check}</button>
      {open && <p className="draft-exit-full"><b>Exit check:</b> {p.exit_check}</p>}
      <ol className="draft-cards">{p.items.map((it) => <Card key={it.id} it={it} hl={hl} titles={titles} go={go} />)}</ol>
    </section>
  )
}

function Card({ it, hl, titles, go }: { it: RoadmapDraftItem; hl: string | null; titles: Map<string, string>; go: (id: string) => void }) {
  return (
    <li className={`draft-card${hl === it.id ? ' draft-hl' : ''}`} data-draft-id={it.id}>
      <div className="draft-card-h">
        <span className="item-t">{it.title}</span>
        <span className="chip draft-size" aria-label={`Size ${it.size}`}>{it.size}</span>
      </div>
      <p className="detail">{it.exit_check}</p>
      <After list={it.after} titles={titles} go={go} hl={hl} />
      {it.epics.length > 0 && <p className="detail draft-epics">Epics: {it.epics.join(', ')}</p>}
    </li>
  )
}

function After({ list, titles, go, hl }: { list: string[]; titles: Map<string, string>; go: (id: string) => void; hl: string | null }) {
  if (list.length === 0) return null
  return (
    <div className="chips">{list.map((id) => (
      <button key={id} type="button" className={`chip${hl === id ? ' gold' : ''}`} aria-pressed={hl === id}
        aria-label={`After ${titles.get(id) ?? id}: show it`} onClick={() => go(id)}>after {id}</button>
    ))}</div>
  )
}
