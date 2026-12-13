import { useState } from 'react'
import { Link, Navigate } from 'react-router-dom'
import { api, type SpecReviewItem } from '../api'
import { useAsync } from '../hooks'
import { Icon } from '../lib/avatar'
import { useProject } from '../Shell'
import { Empty, ErrorBox, Guard, NoteDialog, PageHead, useAction } from '../ui'

/** MOSH-62, L-45: every open spec gate with its diff on one page. Each spec is still its own decision. */
export default function SpecReview() {
  const { pid, tick } = useProject()
  const q = useAsync(() => api.specReview(pid!), [pid], tick)
  if (!pid) return <Navigate to="/" replace />
  const items = q.data?.items ?? []
  return (
    <>
      <PageHead title="Review specs" sub="All changed specs in one sitting"><Link to={`/p/${pid}/approvals`} className="btn btn-line btn-sm"><Icon name="ticket" />All approvals</Link></PageHead>
      <Guard loading={q.loading} error={q.error} what="specs">
        {items.length === 0
          ? <Empty icon="check" title="No specs waiting">When the planner writes or changes specs, they show up here with what changed.</Empty>
          : <div className="stack">{items.map((it) => <SpecCard key={it.approval_id} it={it} pid={pid} onDone={q.reload} />)}</div>}
      </Guard>
    </>
  )
}

function SpecCard({ it, pid, onDone }: { it: SpecReviewItem; pid: string; onDone: () => void }) {
  const act = useAction()
  const [dlg, setDlg] = useState(false)
  const go = async (fn: () => Promise<unknown>) => { await act.run(fn); onDone() }
  return (
    <article className="card spec-review" aria-label={it.title}>
      <div className="t">{it.title}</div>
      <p className="detail">
        {it.approval_id}{it.item_id ? ` · ${it.item_id}` : ''}{it.held_tasks.length ? ` · holds ${it.held_tasks.join(', ')}` : ''}
      </p>
      {it.diff
        ? <pre className="diff">{it.diff.split('\n').map((l, i) => <span key={i} className={l.startsWith('+') && !l.startsWith('+++') ? 'add' : l.startsWith('-') && !l.startsWith('---') ? 'del' : ''}>{l}{'\n'}</span>)}</pre>
        : <p className="note">No diff found for {it.spec_path || 'this spec'}.</p>}
      <div className="acts">
        <button className="btn btn-go" disabled={act.busy} onClick={() => go(() => api.decide(pid, it.approval_id, 'approve'))}><Icon name="check" />Approve</button>
        <button className="btn btn-no" disabled={act.busy} onClick={() => setDlg(true)}><Icon name="x" />Reject</button>
      </div>
      {act.error && <ErrorBox error={act.error} />}
      {dlg && <NoteDialog title="Reject this spec" text="The planner gets your note." ok="Reject" required onCancel={() => setDlg(false)} onOk={(n) => { setDlg(false); go(() => api.decide(pid, it.approval_id, 'reject', n)) }} />}
    </article>
  )
}
