import type { OverviewProject } from '../api'

const OTHERS = ['waiting', 'paused', 'idle', 'queued'] as const

/** What the agents of these projects are doing, as the crew cards say it: "2 running, 1 waiting". */
export function agentWords(projects: Partial<OverviewProject>[], inARun = false): string {
  const sum = (kind: 'running' | (typeof OTHERS)[number]) => projects.reduce((n, p) => n + (p[`agents_${kind}`] ?? 0), 0)
  return [`${sum('running')} running`, ...OTHERS.filter((kind) => sum(kind) && !(inARun && kind === 'idle')).map((kind) => `${sum(kind)} ${kind}`)].join(', ')
}
