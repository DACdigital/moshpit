import type { OverviewProject } from '../api'

const OTHERS = ['waiting', 'paused', 'idle', 'queued'] as const

/** What the agents of these projects are doing, as the crew cards say it: "2 running, 1 waiting". */
export function agentWords(projects: Partial<OverviewProject>[], inARun = false): string {
  const sum = (kind: 'running' | (typeof OTHERS)[number]) => projects.reduce((n, p) => n + (p[`agents_${kind}`] ?? 0), 0)
  return [`${sum('running')} running`, ...OTHERS.filter((kind) => sum(kind) && !(inARun && kind === 'idle')).map((kind) => `${sum(kind)} ${kind}`)].join(', ')
}

/** What waits for the person in this project: "2 approvals and 1 question wait for you". */
export function waitingWords(p: OverviewProject): string {
  const counted: [number, string][] = [
    [p.waiting_approvals ?? p.pending_approvals, 'approval'], [p.waiting_questions ?? 0, 'question'], [p.waiting_proposals ?? 0, 'proposal'],
  ]
  const parts = counted.filter(([n]) => n).map(([n, word]) => `${n} ${word}${n === 1 ? '' : 's'}`)
  if (!parts.length) return 'nothing waits for you'
  const list = parts.length === 1 ? parts[0] : `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}`
  return `${list} ${parts.length === 1 && parts[0].startsWith('1 ') ? 'waits' : 'wait'} for you`
}
