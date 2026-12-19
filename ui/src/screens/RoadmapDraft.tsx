import { useState } from 'react'
import type { RoadmapDraftPhase, RoadmapDraftStructured } from '../api'
import { dedupeEdges, orderItems, routeEdges, type Route } from '../lib/draftLayout'

/** The architect's structured draft as a graph: one column per phase, one node per item, one arrow per "after".
 * Every string here is agent text and is rendered as a text node only: no markup, no markdown, no links (an epics
 * value is never an anchor). The nodes are HTML buttons laid over an SVG that holds only the arrows, so there is
 * no foreignObject and no innerHTML. */

/** Node status -> colour token. The draft has no status field, so every node is `draft`; the planner roadmap
 * can reuse this when its items get a status colour. */
export type NodeStatus = 'draft'
export function statusToken(s: NodeStatus): string {
  return { draft: 'var(--cyan)' }[s]
}

// The grid is fixed, so the layout is plain arithmetic. The gap between columns grows with the number of arrows that
// use it (same-column loops and arrows that skip a column), so each has its own lane. Arrows that skip a column
// run in a corridor under all the nodes, so they never pass behind a node or a header.
const COL_W = 200, MIN_GAP = 64, NODE_H = 72, NODE_GAP = 16, HEAD_H = 148, PAD = 12, LANE0 = 14, LANE_W = 8, CORR_W = 8

type Box = { x: number; y: number }
type Edge = { from: string; to: string; kind: 'item' | 'phase'; fromCol: number; toCol: number } & Route
type ItemInfo = { id: string; title: string; size: string; exit_check: string; epics: string[] }

function layout(draft: RoadmapDraftStructured) {
  const pos = new Map<string, Box>()
  const names = new Map<string, string>()
  const column = new Map<string, number>()
  const order = orderItems(draft.phases)
  const byId = new Map(draft.phases.flatMap((p) => p.items.map((it) => [it.id, it] as const)))
  draft.phases.forEach((p, c) => {
    names.set(p.id, p.name)
    column.set(p.id, c)
    order[c].forEach((id) => { column.set(id, c); names.set(id, byId.get(id)?.title ?? id) })
  })
  // the arrows: phase waits first, then item waits in column order; repeated ones and ones to an unknown id are dropped
  const raw: Omit<Edge, keyof Route>[] = []
  draft.phases.forEach((p, c) => {
    p.after.forEach((a) => raw.push({ from: a, to: p.id, kind: 'phase', fromCol: column.get(a) ?? -1, toCol: c }))
    order[c].forEach((id) => byId.get(id)?.after.forEach((a) => raw.push({ from: a, to: id, kind: 'item', fromCol: column.get(a) ?? -1, toCol: c })))
  })
  const known = dedupeEdges(raw).filter((e) => e.fromCol >= 0)
  const routes = routeEdges(known)
  const edges: Edge[] = known.map((e, i) => ({ ...e, ...routes[i] }))
  // how many lanes each gap needs: on the right of column c (loops and skip arrows leaving it) and on the left of c + 1
  const n = draft.phases.length
  const out = Array<number>(n + 1).fill(0), into = Array<number>(n + 1).fill(0)
  for (const e of edges) {
    if (e.route === 'same') out[e.fromCol] = Math.max(out[e.fromCol], e.lane + 1)
    if (e.route === 'skip') { out[e.fromCol] = Math.max(out[e.fromCol], e.outLane + 1); into[e.toCol] = Math.max(into[e.toCol], e.inLane + 1) }
  }
  let gap = MIN_GAP
  for (let c = 0; c < n; c++) gap = Math.max(gap, 2 * LANE0 + LANE_W * (out[c] + into[c + 1]) + 8)
  const skips = edges.filter((e) => e.route === 'skip').length
  let rows = 0
  draft.phases.forEach((p, c) => {
    const x = PAD + c * (COL_W + gap)
    pos.set(p.id, { x, y: PAD })
    order[c].forEach((id, k) => pos.set(id, { x, y: PAD + HEAD_H + NODE_GAP + k * (NODE_H + NODE_GAP) }))
    rows = Math.max(rows, p.items.length)
  })
  const bottom = PAD + HEAD_H + NODE_GAP + rows * (NODE_H + NODE_GAP) // under the lowest node
  return {
    pos, edges, names,
    order, bottom,
    width: PAD * 2 + n * COL_W + Math.max(0, n - 1) * gap,
    height: bottom + PAD + skips * CORR_W,
  }
}

export default function RoadmapDraft({ draft }: { draft: RoadmapDraftStructured }) {
  const [sel, setSel] = useState<string | null>(null)
  const [view, setView] = useState<'graph' | 'list'>('graph')
  const g = layout(draft)
  const toggle = (id: string) => setSel((cur) => (cur === id ? null : id))

  const items = new Map<string, ItemInfo>(draft.phases.flatMap((p) => p.items.map((it) => [it.id, it] as const)))
  const phases = new Map(draft.phases.map((p) => [p.id, p] as const))
  // what the selected node waits on (up) and what waits on it (down): items for an item, phases for a phase
  const up = new Set<string>(), down = new Set<string>()
  const selKind = sel !== null && items.has(sel) ? 'item' : 'phase'
  if (sel) for (const e of g.edges) {
    if (e.kind !== selKind) continue
    if (e.to === sel) up.add(e.from)
    if (e.from === sel) down.add(e.to)
  }
  const cls = (id: string) => (id === sel ? ' dg-sel' : up.has(id) ? ' dg-up' : down.has(id) ? ' dg-down' : sel ? ' dg-dim' : '')

  return (
    <div className="roadmap draft-graph" onKeyDown={(e) => { if (e.key === 'Escape') setSel(null) }}>
      <div className="draft-head">
        <span className="pill">Draft</span>
        <span className="muted">Replaced when the planner writes the roadmap.</span>
        <span className="grow" />
        <span className="dg-toggle" role="group" aria-label="View">
          <button type="button" className="btn btn-line btn-sm" aria-pressed={view === 'graph'} onClick={() => setView('graph')}>Graph</button>
          <button type="button" className="btn btn-line btn-sm" aria-pressed={view === 'list'} onClick={() => setView('list')}>List</button>
        </span>
      </div>
      {view === 'list'
        ? <List phases={draft.phases} names={g.names} />
        : (
          <div className="dg-box" role="group" aria-label="Roadmap draft graph. Tap a node to see what it waits on.">
            <div className="dg-grid" style={{ width: g.width, height: g.height }}>
              <svg className="dg-edges" width={g.width} height={g.height} aria-hidden="true" focusable="false">
                <defs>
                  <marker id="dg-arrow" viewBox="0 0 8 8" refX="8" refY="4" markerWidth="8" markerHeight="8" markerUnits="userSpaceOnUse" orient="auto">
                    <path d="M0 0 L8 4 L0 8 z" className="dg-tip" />
                  </marker>
                </defs>
                {g.edges.map((e) => {
                  const a = g.pos.get(e.from), b = g.pos.get(e.to)
                  if (!a || !b) return null
                  const h = e.kind === 'phase' ? HEAD_H : NODE_H
                  const x1 = a.x + COL_W, y1 = a.y + h / 2, y2 = b.y + h / 2
                  // next column: right edge to left edge. Inside a column: out of the right edge, down its own lane in
                  // the gap, back into the right edge of the target. Skipping columns: out through a lane, along a
                  // corridor under all the nodes, up through a lane in front of the target. Never through a box.
                  let d: string
                  if (e.route === 'same') {
                    const off = LANE0 + LANE_W * e.lane
                    d = `M${x1} ${y1} C${x1 + off * 4 / 3} ${y1} ${x1 + off * 4 / 3} ${y2} ${x1} ${y2}`
                  } else if (e.route === 'skip') {
                    const xo = x1 + LANE0 + LANE_W * e.outLane, xi = b.x - LANE0 - LANE_W * e.inLane
                    const cy = g.bottom + 4 + CORR_W * e.corridor
                    d = `M${x1} ${y1} L${xo} ${y1} L${xo} ${cy} L${xi} ${cy} L${xi} ${y2} L${b.x} ${y2}`
                  } else {
                    d = `M${x1} ${y1} C${x1 + 40} ${y1} ${b.x - 40} ${y2} ${b.x} ${y2}`
                  }
                  const hot = sel !== null && e.kind === selKind && (e.from === sel || e.to === sel)
                  return <path key={`${e.kind}:${e.from}>${e.to}`} className={`dg-edge ${e.kind}${hot ? ' dg-hot' : sel ? ' dg-faint' : ''}`}
                    data-from={e.from} data-to={e.to} markerEnd="url(#dg-arrow)"
                    d={d} />
                })}
              </svg>
              {draft.phases.map((p) => {
                const b = g.pos.get(p.id)!
                return (
                  <button key={p.id} type="button" className={`dg-head${cls(p.id)}`} data-draft-id={p.id} aria-pressed={sel === p.id}
                    style={{ left: b.x, top: b.y, width: COL_W, height: HEAD_H }} onClick={() => toggle(p.id)}>
                    <span className="pill">Draft</span>
                    <span className="dg-name">{p.name}</span>
                    <span className="dg-goal">{p.goal}</span>
                    <span className="dg-exit">{p.exit_check}</span>
                  </button>
                )
              })}
              {g.order.flat().map((id) => {
                const it = items.get(id)!
                const b = g.pos.get(id)!
                return (
                  <button key={it.id} type="button" className={`dg-node${cls(it.id)}`} data-draft-id={it.id} aria-pressed={sel === it.id}
                    style={{ left: b.x, top: b.y, width: COL_W, height: NODE_H, borderColor: statusToken('draft') }} onClick={() => toggle(it.id)}>
                    <span className="dg-t">{it.title}</span>
                    <span className="chip dg-size" aria-label={`Size ${it.size}`}>{it.size}</span>
                  </button>
                )
              })}
            </div>
          </div>
        )}
      {sel && view === 'graph' && <Detail id={sel} items={items} phases={phases} names={g.names} up={up} down={down} />}
    </div>
  )
}

function Detail({ id, items, phases, names, up, down }: {
  id: string; items: Map<string, ItemInfo>; phases: Map<string, RoadmapDraftPhase>; names: Map<string, string>
  up: Set<string>; down: Set<string>
}) {
  const it = items.get(id), ph = phases.get(id)
  const list = (s: Set<string>) => [...s].map((x) => names.get(x) ?? x).join(', ') || 'nothing'
  return (
    <section className="card dg-detail" aria-label="Details">
      {it && (<>
        <h3>{it.title}</h3>
        <p className="detail">Size {it.size}</p>
        <p className="detail">Exit check: {it.exit_check}</p>
        <p className="detail">Epics: {it.epics.length ? it.epics.join(', ') : 'none'}</p>
      </>)}
      {ph && (<>
        <h3>{ph.name}</h3>
        <p className="detail">Goal: {ph.goal}</p>
        <p className="detail">Exit check: {ph.exit_check}</p>
      </>)}
      <p className="detail">Waits on: {list(up)}</p>
      <p className="detail">Needed by: {list(down)}</p>
    </section>
  )
}

/** The same content as plain DOM, for screen readers and for anyone who prefers a list. */
function List({ phases, names }: { phases: RoadmapDraftPhase[]; names: Map<string, string> }) {
  const after = (l: string[]) => l.map((a) => `after ${names.get(a) ?? a}`).join(', ')
  return (
    <ol className="dg-list" aria-label="Roadmap draft">
      {phases.map((p) => (
        <li key={p.id}>
          <h2 className="t"><span className="pill">Draft</span> {p.name}</h2>
          <p className="detail">{p.goal}</p>
          <p className="detail">Exit check: {p.exit_check}</p>
          {p.after.length > 0 && <p className="detail">{after(p.after)}</p>}
          <ul>{p.items.map((it) => (
            <li key={it.id}>
              <b>{it.title}</b> ({it.size}){it.after.length > 0 && <>, {after(it.after)}</>}
              <div className="detail">Exit check: {it.exit_check}</div>
              {it.epics.length > 0 && <div className="detail">Epics: {it.epics.join(', ')}</div>}
            </li>
          ))}</ul>
        </li>
      ))}
    </ol>
  )
}
