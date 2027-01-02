import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from 'react'
import { Link } from 'react-router-dom'
import type { OrderList, RoadmapView } from '../api'
import { arrows, type layout, type Placed, type TaskBox, type TaskRow } from '../lib/tasksLayout.js'
import { cls, taskPath } from './taskTimelineShared'

export function Selected({ pid, rows, id, order }: { pid: string; rows: TaskRow[]; id: string; order: OrderList | null }) {
  const all = rows.flatMap((r) => r.boxes)
  const t = all.find((b) => b.id === id)
  const row = rows.find((r) => r.id === t?.item)
  if (!t || !row) return null
  const step = row.steps.find((s) => s.n !== null && s.n === t.under)
  const before = t.waits.map((w) => all.find((b) => b.id === w)?.title ?? w)
  const after = all.filter((b) => b.waits.includes(id)).map((b) => b.title)
  const why = order?.tasks.find((o) => o.id === id)?.why
  return (
    <p className="tl-selected" role="status">
      <b>{t.id} {t.title}</b> ({row.title}{step ? `, ${t.step ? `${t.step} ` : ''}${step.name ?? step.text}` : ''}): {t.state}.
      {before.length > 0 && ` Waits for: ${before.join(', ')}.`}
      {after.length > 0 && ` Waited for by: ${after.join(', ')}.`}
      {why && ` Cannot start yet: ${why}.`} <Link to={taskPath(pid, t.id)}>Open task</Link>
    </p>
  )
}

const G = 16 // the gap between columns: waits run in it
const PAD = 8
const LANE_GAP = 6
const BOX = 54
const HEAD = 30
const MAX_W = 200 // the widest a column grows when the columns fill a wide screen

type RowsProps = {
  view: RoadmapView; rows: TaskRow[]; shown: Set<string>; phone: boolean; milestones: ReturnType<typeof layout>['milestones']; now: number
  selected: string | null; select: (id: string) => void
}

export function Rows({ view, rows, shown, phone, milestones, now, selected, select }: RowsProps) {
  const [viewW, setViewW] = useState(0) // the width of the frame, measured; 0 before the first paint
  const fixed = phone ? 112 : 124 // the column width when the columns do not fill the frame
  const cols = Math.max(now + 1, ...rows.flatMap((r) => r.boxes.map((b) => b.col + 1)), 1)
  // When every column fits, they share the full width of the frame and the row lines run to its edge; a desktop
  // column stops growing at MAX_W. More columns than fit: the fixed width and sideways scroll, as before.
  const natural = G / 2 + cols * (fixed + G)
  const fits = viewW > 0 && natural <= viewW
  const w = fits ? Math.min(phone ? Infinity : MAX_W, fixed + Math.floor((viewW - natural) / cols)) : fixed
  const step = w + G
  const x = (col: number) => G / 2 + col * step
  const width = fits ? Math.max(G / 2 + cols * step, viewW) : G / 2 + cols * step
  const hidden = new Set(view.phases.filter((p) => p.lane === 'done' && !shown.has(p.id)).map((p) => p.id))
  const open = rows.filter((r) => !hidden.has(r.phase))

  // Names are never cut, so a box and a row name take the height their text needs.
  const scroller = useRef<HTMLDivElement>(null)
  const root = useRef<HTMLDivElement>(null)
  const [heights, setHeights] = useState<Record<string, number>>({})
  useLayoutEffect(() => {
    const measure = () => {
      const next: Record<string, number> = {}
      root.current?.querySelectorAll<HTMLElement>('[data-measure]').forEach((e) => { next[e.dataset.measure!] = e.offsetHeight })
      setHeights((old) => (JSON.stringify(old) === JSON.stringify(next) ? old : next))
    }
    measure()
    document.fonts.ready.then(measure)
  })

  // A milestone's words wrap, so its bar (rows) or its pinned lines (phone) take the height the text needs.
  const barH = Math.max(BOX, ...milestones.map((m) => (heights[`mile ${m.id}`] ?? 0) + 4))
  const mileHeight = phone ? (heights.miles ?? milestones.length * 18) + 18 : barH + 2 * PAD
  let y = HEAD + mileHeight
  const pos: Record<string, Placed> = {}
  const bands = open.map((r, i) => {
    const name = heights[`name ${r.id}`] ?? 20
    const nameH = phone ? name : 0
    const lanes = Array.from({ length: r.lanes }, (_, lane) =>
      Math.max(BOX, ...r.boxes.filter((b) => b.lane === lane).map((b) => heights[b.id] ?? BOX)))
    const tops = lanes.map((_, n) => y + nameH + PAD + lanes.slice(0, n).reduce((a, h) => a + h + LANE_GAP, 0))
    const inner = lanes.reduce((a, h) => a + h, 0) + LANE_GAP * (lanes.length - 1) + 2 * PAD
    const height = phone ? nameH + inner : Math.max(inner, name + 2 * PAD)
    for (const b of r.boxes) pos[b.id] = { col: b.col, row: i, x: x(b.col), y: tops[b.lane], h: heights[b.id] ?? BOX }
    const band = { row: r, top: y, bottom: y + height, nameH }
    y += height
    return band
  })
  const height = y + 6
  const nowX = x(now) + w / 2

  // Lines run in the gap under a row's name, so each row needs its own name height.
  const edges = open.flatMap((r) => r.boxes.flatMap((b) => b.waits.map((from) => ({ from, to: b.id }))))
  const paths = bands.flatMap((band, i) => arrows(edges.filter((e) => pos[e.to]?.row === i), pos, bands, { w, g: G, nameH: band.nameH }))
  const hot = (e: { from: string; to: string }) => e.from === selected || e.to === selected

  // The box opens at "now".
  const opened = useRef<string | null>(null)
  const [onScreen, setOnScreen] = useState('')
  const past = useRef<HTMLSpanElement>(null)
  const scrolled = () => {
    const el = scroller.current
    if (!el) return
    root.current?.style.setProperty('--sx', `${el.scrollLeft}px`)
    root.current?.style.setProperty('--view', `${el.clientWidth}px`)
    const head = past.current // half a heading says nothing: it goes when "Now" leaves it no room
    if (head) head.style.visibility = head.scrollWidth > head.clientWidth + 1 ? 'hidden' : 'visible'
    setOnScreen(milestones.filter((m) => x(m.from) < el.scrollLeft + el.clientWidth && x(m.to) + w > el.scrollLeft).map((m) => m.id).join())
  }
  useLayoutEffect(() => {
    const el = scroller.current
    const key = `${phone}`
    // Scroll only when the measured width matches the frame: a window narrowed to a phone renders one frame with
    // the old width, and a scroll from that geometry lands past "Now" and keeps it off screen for ever.
    if (el && viewW === el.clientWidth && opened.current !== key && Object.keys(heights).length) {
      opened.current = key
      el.scrollLeft = Math.max(0, nowX - el.clientWidth * (phone ? 0.3 : 0.5))
    }
    scrolled()
  }, [heights, phone, width, viewW])

  // The pinned names are as wide as the box, also after a resize or a turned phone.
  const onResize = useRef(scrolled)
  onResize.current = scrolled
  useEffect(() => {
    const el = scroller.current
    if (!el) return
    const watch = new ResizeObserver(() => { onResize.current(); setViewW(el.clientWidth) })
    watch.observe(el)
    return () => watch.disconnect()
  }, [])

  const lines = [HEAD, ...bands.map((b) => b.top)]
  return (
    <div ref={root} className={`tl-wrap${phone ? ' phone' : ''}`} style={{ '--w': `${w}px` } as CSSProperties}>
      {!phone && (
        <div className="tl-names" style={{ height }}>
          {lines.map((top) => <div key={top} className="tl-line" style={{ top }} />)}
          <div className="tl-name mile" style={{ top: HEAD, height: mileHeight }}><span>Milestones</span></div>
          {bands.map((b) => (
            <div key={b.row.id} className="tl-name" style={{ top: b.top, height: b.bottom - b.top }}>
              <span data-measure={`name ${b.row.id}`}>{b.row.title}{b.row.boxes.length === 0 && <small>no tasks yet</small>}</span>
            </div>
          ))}
        </div>
      )}
      <div ref={scroller} className="tl-box" onScroll={scrolled}>
        <div className="tl" style={{ width, height }}>
          {lines.map((top) => <div key={top} className="tl-line" style={{ top, width }} />)}
          <div className="tl-now" style={{ left: nowX, top: HEAD - 6, height: height - HEAD }} />
          <svg className="tl-waits" width={width} height={height} aria-hidden="true">
            <defs>
              {(['a', 'hot'] as const).map((k) => (
                <marker key={k} id={`tl-tip-${k}`} className={k} viewBox="0 0 8 8" refX="6" refY="4" markerUnits="userSpaceOnUse"
                  markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L8 4L0 8z" /></marker>
              ))}
            </defs>
            {[...paths.filter((e) => !hot(e)), ...paths.filter(hot)].map((e) => {
              const k = hot(e) ? 'hot' : 'a'
              return <path key={`${e.from} ${e.to}`} className={k} d={e.d} markerEnd={`url(#tl-tip-${k})`} />
            })}
          </svg>
          {now > 0 && (
            <span ref={past} className="tl-head past" style={{ '--from': `${x(0)}px`, '--to': `${nowX - 20}px` } as CSSProperties}>
              Done, in the order it was built
            </span>
          )}
          <span className="tl-head now" style={{ left: nowX - 12 }}>Now</span>
          {cols > now + 1 && <span className="tl-head" style={{ left: x(now + 1) }}>Coming, in order</span>}
          {milestones.map((m) => (
            <div key={m.id} className={`tl-mbar ${cls(m.state)}`}
              style={{ left: x(m.from), width: (m.to - m.from) * step + w, top: phone ? HEAD + mileHeight - 8 : HEAD + PAD, height: phone ? 4 : barH }}>
              {!phone && (
                <span data-measure={`mile ${m.id}`}><b>{m.name}</b><small>{m.sub}</small></span>
              )}
            </div>
          ))}
          {phone && (
            <div className="tl-mile" style={{ top: HEAD + 3 }}>
              {milestones.filter((m) => onScreen.split(',').includes(m.id)).map((m) => (
                <div key={m.id}><b>{m.name}</b> <span>{m.sub}</span></div>
              ))}
            </div>
          )}
          {phone && ( // room for every milestone's lines, so that scrolling does not move the rows
            <div className="tl-mile tl-sizer" data-measure="miles" aria-hidden="true">
              {milestones.map((m) => <div key={m.id}><b>{m.name}</b> <span>{m.sub}</span></div>)}
            </div>
          )}
          {bands.map((b) => (
            <div key={b.row.id}>
              {phone && (
                <span className="tl-name" data-measure={`name ${b.row.id}`} style={{ top: b.top + 1 }}>
                  {b.row.title}{b.row.boxes.length === 0 && <small> no tasks yet</small>}
                </span>
              )}
              {[...b.row.boxes].sort((p, q) => p.col - q.col || p.lane - q.lane).map((t) => (
                <Box key={t.id} t={t} at={pos[t.id]} selected={t.id === selected} select={select} />
              ))}
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}

function Box({ t, at, selected, select }: { t: TaskBox; at: Placed; selected: boolean; select: (id: string) => void }) {
  return (
    <button type="button" className={`tl-task ${cls(t.state)}`} data-measure={t.id} aria-pressed={selected}
      style={{ left: at.x, top: at.y }} onClick={() => select(t.id)}>
      <b>{t.title}</b><small>{t.state}{t.step && ` · ${t.step}`}</small>
    </button>
  )
}
