// Layout helpers for the roadmap draft graph. Pure functions: no DOM, no state.
// Plain JS with a .d.ts (like time.js), so a test can load it in a browser page without a build.

/**
 * The order of the items inside each phase column, so that arrows cross as little as possible.
 * An item's depth is 0 when it waits for nothing, else 1 + the deepest item it waits for (the draft format lists
 * what an item waits for earlier, so the depth is always known). A column is sorted by depth, then by id. The
 * result depends only on the ids and the "after" lists, not on the order the agent wrote the items in.
 * @param {{ items: { id: string, after: string[] }[] }[]} phases
 * @returns {string[][]} the item ids of each phase, in column order
 */
export function orderItems(phases) {
  const after = new Map()
  for (const p of phases) for (const it of p.items) after.set(it.id, it.after)
  const depth = new Map()
  const depthOf = (id, seen = new Set()) => {
    if (depth.has(id)) return depth.get(id)
    if (seen.has(id)) return 0 // a loop cannot come from a valid draft; never recurse forever on a bad one
    seen.add(id)
    let d = 0
    for (const a of after.get(id) ?? []) if (after.has(a)) d = Math.max(d, 1 + depthOf(a, seen))
    depth.set(id, d)
    return d
  }
  return phases.map((p) => p.items.map((it) => it.id)
    .sort((a, b) => depthOf(a) - depthOf(b) || (a < b ? -1 : a > b ? 1 : 0)))
}

/**
 * Drop repeated arrows (same kind, from and to), keeping the first of each. A draft can list the same "after" twice.
 * @template {{ kind: string, from: string, to: string }} E
 * @param {E[]} edges
 * @returns {E[]}
 */
export function dedupeEdges(edges) {
  const seen = new Set()
  return edges.filter((e) => {
    const key = `${e.kind}:${e.from}>${e.to}`
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
}

/**
 * How each arrow is routed, so that none of them runs behind a node:
 *  - "same": starts and ends in one column; it loops out through its own lane in the gap on the right (`lane`).
 *  - "next": goes to the next column; a short curve inside the gap.
 *  - "skip": goes two or more columns on; it leaves through its own lane in the gap on the right of its column
 *    (`outLane`, after the same-column lanes), runs down to its own corridor under all the nodes (`corridor`),
 *    along it, and up through its own lane in the gap in front of its target column (`inLane`).
 * Lanes and corridors are handed out in the order the arrows are given, so the result is stable.
 * @param {{ kind: string, from: string, to: string, fromCol: number, toCol: number }[]} edges
 * @returns {{ route: 'same' | 'next' | 'skip', lane: number, outLane: number, inLane: number, corridor: number }[]}
 */
export function routeEdges(edges) {
  const sameCount = new Map()
  for (const e of edges) if (e.fromCol === e.toCol) sameCount.set(e.fromCol, (sameCount.get(e.fromCol) ?? 0) + 1)
  const same = new Map(), out = new Map(), into = new Map()
  let corridor = 0
  return edges.map((e) => {
    const r = { route: 'next', lane: 0, outLane: 0, inLane: 0, corridor: 0 }
    if (e.fromCol === e.toCol) {
      r.route = 'same'
      r.lane = same.get(e.fromCol) ?? 0
      same.set(e.fromCol, r.lane + 1)
    } else if (e.toCol - e.fromCol >= 2) {
      r.route = 'skip'
      const o = out.get(e.fromCol) ?? 0, i = into.get(e.toCol) ?? 0
      r.outLane = (sameCount.get(e.fromCol) ?? 0) + o
      r.inLane = i
      r.corridor = corridor++
      out.set(e.fromCol, o + 1)
      into.set(e.toCol, i + 1)
    }
    return r
  })
}
