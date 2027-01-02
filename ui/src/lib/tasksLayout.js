/** The Tasks level of the roadmap timeline: one sequence from left to right that all rows share. Done work stands in the
 * order it was built, running work at "now", coming work after it and right of what it waits for. No dates, no library. */

const RUNNING = ['building', 'review', 'stuck']

/** First match wins: blocked, being built, waiting, works now, built but not checked. */
function stateOf(t, item, acceptanceOn) {
  const asked = item.blocked_by.some((b) => b.kind === 'question' && b.task === t.id)
  if (t.status === 'stuck' || asked || item.in_loop) return 'blocked'
  if (t.status === 'building' || t.status === 'review') return 'being built'
  if (t.status !== 'done' || item.status === 'waits_for_human') return 'waiting'
  const proven = (n) => {
    const s = item.criteria.find((c) => c.n === n)?.scenarios
    return !!s && s.pass > 0 && s.fail === 0 && s.not_run === 0
  }
  return acceptanceOn && t.covers?.length && t.covers.every(proven) ? 'works now' : 'built, not checked'
}

/** The criteria a task stands under. One that covers none takes the step of the task before it (the first: the one after). */
function stepsOf(tasks) {
  const own = tasks.map((t) => t.covers ?? [])
  return own.map((c, i) => {
    if (c.length) return { under: c[0], covers: c }
    const near = own.slice(0, i).reverse().find((x) => x.length) ?? own.slice(i + 1).find((x) => x.length)
    return near ? { under: near[0], covers: [near[0]] } : { under: null, covers: [] }
  })
}

/** The step label of a task: nothing when it covers every step of its row (then the label says nothing);
 * consecutive steps as a range, else the list ("steps 1-3, 5"). `full` keeps the label of a task that covers
 * every step: the list stands it under the first step alone and needs the note. */
function stepLabel(covers, every, full) {
  const uniq = [...new Set(covers)].sort((a, b) => a - b)
  if (!uniq.length) return ''
  if (!full && every.length && every.every((n) => uniq.includes(n))) return ''
  const runs = []
  for (const n of uniq) {
    const last = runs.at(-1)
    if (last && n === last.at(-1) + 1) last.push(n)
    else runs.push([n])
  }
  return `${uniq.length > 1 ? 'steps' : 'step'} ${runs.map((r) => (r.length > 1 ? `${r[0]}-${r.at(-1)}` : r[0])).join(', ')}`
}

function waitsBetween(phases) {
  const items = new Map(phases.flatMap((p) => p.items.map((it) => [it.id, it])))
  const sinks = (it) => it.tasks.filter((t) => !it.tasks.some((u) => u.waits_for.includes(t.id))).map((t) => t.id)
  const waits = new Map()
  for (const p of phases) for (const it of p.items) {
    const before = [...new Set([...p.after, ...it.after])].flatMap((id) => (items.has(id) ? sinks(items.get(id)) : []))
    for (const t of it.tasks) waits.set(t.id, t.waits_for.length ? [...t.waits_for] : before)
  }
  return waits
}

function columns(phases, waits) {
  const all = phases.flatMap((p, pi) => p.items.flatMap((it) => it.tasks.map((t) => ({ ...t, pi, item: it }))))
  const by = new Map(all.map((t) => [t.id, t]))
  const col = new Map()
  const open = new Set()
  const looped = (a, b) => a.item.in_loop && b.item.in_loop && a.item.id !== b.item.id // no order between them
  const preds = (t) => waits.get(t.id).map((id) => by.get(id)).filter((u) => u && !looped(t, u))
  const after = (t, list, first) => {
    open.add(t.id)
    const c = Math.max(first, ...list.filter((u) => !open.has(u.id)).map((u) => place(u) + 1))
    open.delete(t.id)
    return c
  }
  const done = all.filter((t) => t.status === 'done')
  let now = 0
  let first = 0
  const floor = []
  function place(t) {
    if (col.has(t.id)) return col.get(t.id)
    let c
    if (t.status === 'done') {
      const earlier = t.started_at ? done.filter((u) => u.id !== t.id && u.ended_at && u.ended_at <= t.started_at) : []
      c = after(t, [...preds(t).filter((u) => u.status === 'done'), ...earlier], 0)
    } else if (RUNNING.includes(t.status)) c = now
    else c = after(t, preds(t), Math.max(first, floor[t.pi] ?? 0))
    col.set(t.id, c)
    return c
  }
  for (const t of done) place(t)
  now = done.length ? Math.max(...done.map((t) => col.get(t.id))) + 1 : 0
  first = all.some((t) => RUNNING.includes(t.status)) ? now + 1 : now
  for (const t of all) if (RUNNING.includes(t.status)) place(t)
  // A phase nothing was started in comes after the coming work of the open phases before it.
  let end = null
  phases.forEach((p, pi) => {
    const mine = all.filter((t) => t.pi === pi)
    if (end !== null && !mine.some((t) => t.status === 'done' || RUNNING.includes(t.status))) floor[pi] = end + 1
    for (const t of mine) place(t)
    const coming = mine.filter((t) => t.status !== 'done' && !RUNNING.includes(t.status))
    if (coming.length) end = Math.max(end ?? 0, ...coming.map((t) => col.get(t.id)))
  })
  return { col, now }
}

export function layout(view) {
  const phases = view.phases
  const waits = waitsBetween(phases)
  const { col, now } = columns(phases, waits)
  const rows = []
  for (const p of phases) for (const it of p.items) {
    const steps = stepsOf(it.tasks)
    const every = it.criteria.map((c) => c.n)
    const taken = new Map()
    const boxes = it.tasks.map((t, i) => {
      const c = col.get(t.id)
      const lane = taken.get(c) ?? 0
      taken.set(c, lane + 1)
      const n = steps[i].covers
      return {
        id: t.id, title: t.title, status: t.status, state: stateOf(t, it, view.acceptance_on), col: c, lane,
        step: stepLabel(n, every), stepFull: stepLabel(n, every, true), under: steps[i].under,
        waits: waits.get(t.id), item: it.id,
      }
    })
    const named = it.criteria.map((c) => ({ n: c.n, name: c.name, text: c.text, tasks: boxes.filter((b) => b.under === c.n) }))
    const loose = boxes.filter((b) => !it.criteria.some((c) => c.n === b.under))
    if (loose.length) named.push({ n: null, name: null, text: '', tasks: loose })
    rows.push({
      id: it.id, title: it.title, phase: p.id, boxes, steps: named.filter((s) => s.tasks.length),
      lanes: Math.max(1, ...taken.values()),
    })
  }
  const milestones = phases.flatMap((p) => {
    const cols = p.items.flatMap((it) => it.tasks.map((t) => col.get(t.id)))
    const tasks = p.items.flatMap((it) => it.tasks)
    if (!cols.length) return []
    const built = tasks.filter((t) => t.status === 'done').length
    return [{
      id: p.id, name: p.name, done: p.lane === 'done', from: Math.min(...cols), to: Math.max(...cols),
      sub: p.lane === 'done' ? 'done' : `${built} of ${tasks.length} tasks done`,
      state: p.lane === 'done' ? 'works now' : built || tasks.some((t) => RUNNING.includes(t.status)) ? 'being built' : 'waiting',
    }]
  })
  return { rows, milestones, now }
}

/** The path of each wait. `pos`: task -> {col, row, x, y, h}; `rows`: {top, bottom} of each row. Lines run in the gaps
 * between columns and between rows, so none passes behind a box. */
export function arrows(edges, pos, rows, { w, g, nameH }) {
  const used = {}
  return edges.flatMap(({ from, to }) => {
    const p = pos[from]
    const q = pos[to]
    if (!p || !q) return []
    const k = (used[q.col] = (used[q.col] || 0) + 1) % 3
    const x1 = p.x + w + g / 4 + k * 3
    const x2 = q.x - g / 4 - k * 3
    const mid = (b) => b.y + b.h / 2
    const start = `M${p.x + w} ${mid(p)}`
    const gap = q.row >= p.row ? rows[q.row].top + nameH + 1 + k * 2 : rows[q.row].bottom - 2 - k * 2
    const d = q.col === p.col + 1 ? `${start}H${x2}V${mid(q)}H${q.x - 2}` : `${start}H${x1}V${gap}H${x2}V${mid(q)}H${q.x - 2}`
    return [{ from, to, d }]
  })
}
