import { useState } from 'react'
import { Navigate } from 'react-router-dom'
import { api, type RoadmapDraft } from '../api'
import { useAsync } from '../hooks'
import { useProject } from '../Shell'
import '../roadmap.css'
import { RoadmapViews } from './OrderView'
import StructuredDraft from './RoadmapDraft'
import TaskTimeline from './TaskTimeline'
import { Empty, Guard, PageHead } from '../ui'

/** The roadmap. While the planner has no plan: the architect's draft. Then the timeline, the tasks of each
 * functionality in one shared sequence. No calendar. The order of the open tasks is the Order view's. */
export default function Roadmap() {
  const { pid, tick } = useProject()
  const [rev, setRev] = useState(0)
  const [done, setDone] = useState('')
  const q = useAsync(() => (pid ? api.roadmapView(pid) : Promise.resolve({ phases: [] })), [pid, rev], tick)
  // Only for why a task cannot start: the timeline is shown without it too.
  const order = useAsync(() => (pid ? api.taskOrder(pid) : Promise.resolve({ version: 0, tasks: [] })), [pid, rev], tick)
  if (!pid) return <Navigate to="/" replace />
  const phases = q.data?.phases ?? []
  const draft = q.data?.draft ?? null
  const structured = q.data?.draft_structured ?? null

  return (
    <>
      <PageHead title="Roadmap" sub="Order, not dates" />
      <RoadmapViews pid={pid} on="timeline" />
      {done && <div className="note" role="status">{done}</div>}
      <Guard loading={q.loading} error={q.error} what="the roadmap">
        {phases.length === 0
          ? (structured && structured.phases.length > 0
            ? <StructuredDraft draft={structured} />
            : draft
            ? <Draft draft={draft} />
            : <Empty icon="list" title="No roadmap yet">When the planner has written the plan, its phases and their order show up here.</Empty>)
          : <TaskTimeline key={pid} pid={pid} view={q.data!} order={order.data} moved={(m) => { setDone(m); if (m) setRev((n) => n + 1) }} />}
      </Guard>
    </>
  )
}

/** The architect's draft. The server sends plain-text blocks; they are shown as text nodes, never as markup. */
function Draft({ draft }: { draft: RoadmapDraft }) {
  const items = draft.blocks.reduce<(typeof draft.blocks)[]>((groups, b) => {
    const last = groups[groups.length - 1]
    if (b.kind === 'bullet' && last && last[0].kind === 'bullet') last.push(b)
    else groups.push([b])
    return groups
  }, [])
  return (
    <section className="card draft" aria-label="Draft roadmap">
      <div className="phase-h"><h2>Roadmap</h2><span className="pill">Draft</span></div>
      <p className="muted">From discovery. The planner replaces it when the roadmap is written.</p>
      {items.map((g, i) => g[0].kind === 'bullet'
        ? <ul key={i}>{g.map((b, j) => <li key={j}>{b.text}</li>)}</ul>
        : g[0].kind === 'heading' ? <h3 key={i}>{g[0].text}</h3> : <p key={i}>{g[0].text}</p>)}
    </section>
  )
}
