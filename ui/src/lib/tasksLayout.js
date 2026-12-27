/** The Tasks level of the roadmap timeline: one row per functionality, its tasks under the step they build. */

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

export function layout(view) {
  const rows = view.phases.flatMap((p) => p.items.map((it) => {
    const steps = stepsOf(it.tasks)
    const boxes = it.tasks.map((t, i) => {
      const n = steps[i].covers
      return {
        id: t.id, title: t.title, status: t.status, state: stateOf(t, it, view.acceptance_on),
        step: n.length ? `${n.length > 1 ? 'steps' : 'step'} ${n.join(', ')}` : '', under: steps[i].under, item: it.id,
      }
    })
    const named = it.criteria.map((c) => ({ n: c.n, name: c.name, text: c.text, tasks: boxes.filter((b) => b.under === c.n) }))
    const loose = boxes.filter((b) => !it.criteria.some((c) => c.n === b.under))
    if (loose.length) named.push({ n: null, name: null, text: '', tasks: loose })
    return { id: it.id, title: it.title, phase: p.id, boxes, steps: named.filter((s) => s.tasks.length) }
  }))
  return { rows }
}
