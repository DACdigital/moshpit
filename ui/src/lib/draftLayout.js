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
 * The lane (0, 1, 2 ...) of each arrow that starts and ends in the same column, so they run side by side in the
 * gap instead of on top of each other. Stable: the lane follows the order of the arrows given.
 * @param {{ from: string, to: string, col: number }[]} edges the same-column arrows, with their column
 * @returns {number[]} one lane per arrow, counted per column
 */
export function sameColumnLanes(edges) {
  const next = new Map()
  return edges.map((e) => {
    const k = next.get(e.col) ?? 0
    next.set(e.col, k + 1)
    return k
  })
}
