import { useState } from 'react'
import { Link, Navigate } from 'react-router-dom'
import { api, type Approval, type SpecReviewItem } from '../api'
import { useAsync } from '../hooks'
import { Icon } from '../lib/avatar'
import { useProject } from '../Shell'
import { Choices, reading } from '../lib/question'
import { ChangesDialog, sendsBack } from '../lib/sendBack'
import { Diff, Empty, ErrorBox, Guard, PageHead, useAction } from '../ui'

/** Every open spec gate with its diff on one page. Each spec is still its own decision. */
export default function SpecReview() {
  const { pid, detail, tick } = useProject()
  const q = useAsync(() => api.specReview(pid!), [pid], tick)
  if (!pid) return <Navigate to="/" replace />
  const items = q.data?.items ?? []
  return (
    <>
      <PageHead title="Review specs" sub="All changed specs in one sitting"><Link to={`/p/${pid}/approvals`} className="btn btn-line btn-sm"><Icon name="ticket" />All approvals</Link></PageHead>
      <Guard loading={q.loading} error={q.error} what="specs">
        {items.length === 0
          ? <Empty icon="check" title="No specs waiting">When the planner writes or changes specs, they show up here with what changed.</Empty>
          : <div className="stack">{items.map((it) => <SpecCard key={it.approval_id} it={it} pid={pid} autonomy={detail?.autonomy} onDone={q.reload} />)}</div>}
      </Guard>
    </>
  )
}

function SpecCard({ it, pid, autonomy, onDone }: { it: SpecReviewItem; pid: string; autonomy?: string; onDone: () => void }) {
  const act = useAction()
  const [dlg, setDlg] = useState(false)
  const [sent, setSent] = useState(false) // a decided spec takes no second call while the list reloads
  const busy = act.busy || sent
  const go = async (fn: () => Promise<unknown>) => { await act.run(async () => { await fn(); setSent(true) }); onDone() }
  // the parts of the approval that the lead's question and the words about a rejection are read from
  const a = { gate: 'spec', payload: { kind: it.kind, plain: it.plain }, configured_mode: it.configured_mode } as unknown as Approval
  const r = reading(a)
  const picks = it.mode === 'human' && !!r.asProposed
  const pick = (option: string, approves: boolean) => go(() => approves
    ? api.decide(pid, it.approval_id, 'approve')
    : api.decide(pid, it.approval_id, 'reject', option))
  return (
    <article className="card spec-review" aria-label={it.title}>
      <div className="t">{r.plain ? r.question : it.title}</div>
      {r.plain && <p className="detail">{it.title}</p>}
      <p className="detail">
        {it.approval_id}{it.item_id ? ` · ${it.item_id}` : ''}{it.held_tasks.length ? ` · holds ${it.held_tasks.join(', ')}` : ''}
      </p>
      {r.why && <p className="detail">Why it matters: {r.why}</p>}
      {r.plain && <Choices a={a} autonomy={autonomy} busy={busy} pick={picks ? pick : undefined} />}
      {it.diff
        ? <Diff text={it.diff} />
        : <p className="note">No diff found for {it.spec_path || 'this spec'}.</p>}
      <div className="acts">
        {!picks && <button className="btn btn-go" disabled={busy} onClick={() => go(() => api.decide(pid, it.approval_id, 'approve'))}><Icon name="check" />Approve</button>}
        <button className="btn btn-no" disabled={busy} onClick={() => setDlg(true)}><Icon name="pen" />Ask for changes</button>
      </div>
      {act.error && <ErrorBox error={act.error} />}
      {dlg && <ChangesDialog text={sendsBack(a, autonomy)} onCancel={() => setDlg(false)} onOk={(n) => { setDlg(false); go(() => api.decide(pid, it.approval_id, 'reject', n)) }} />}
    </article>
  )
}
