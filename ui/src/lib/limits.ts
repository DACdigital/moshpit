// Agent limits in words. One place for the priority choices, the text of the global limit and the live split.

/** Same number as DEFAULT_MAX_AGENTS in loader.py. The server sends its own in /v1/queue; this is the fallback. */
export const DEFAULT_MAX_AGENTS = 6

/** The priority choices. The API field is `share`; only these two numbers are offered. */
export const PRIORITIES = [{ label: 'Normal', share: 1 }, { label: 'High', share: 2 }] as const

/** "normal", "high", or "custom (N)" for any other value that is already set. Never changes the value. */
export function priorityName(share: number): string {
  const p = PRIORITIES.find((x) => x.share === share)
  return p ? p.label.toLowerCase() : `custom (${share})`
}

export const PRIORITY_HELP =
  'Only matters when several projects are being built at the same time and there are not enough agent slots for all of them. ' +
  'A high-priority project then gets about twice as many agents as a normal one. With one project running, this setting does nothing.'

/** The global limit across projects (cap from /v1/queue). null: MOSHPIT_MAX_AGENTS is not set. undefined: not loaded yet, say nothing. */
export function globalLimitText(cap: number | null | undefined): string {
  if (cap === undefined) return ''
  return cap === null ? 'No global limit across projects.' : `Global limit across all projects: ${cap} agents at once.`
}

export interface SplitRow { project_id: string; running: number; of: number; share: number }

/** "4 of 6 slots (high)" for one project, or null when the split is hidden (fewer than two busy projects). */
export function splitText(split: SplitRow[] | undefined, projectId: string): string | null {
  const row = split?.find((s) => s.project_id === projectId)
  return row ? `${row.running} of ${row.of} slots (${priorityName(row.share)})` : null
}
