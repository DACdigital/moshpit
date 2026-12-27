import { useState } from 'react'
import { api, type Finding, type RunEvent } from '../api'
import { useAsync } from '../hooks'
import { ErrorBox, Time, useAction } from '../ui'

const PILL: Record<Finding['state'], string> = { active: 'ok', 'not merged': 'cyan', stale: 'warn', 'not checked': 'warn', dropped: 'bad' }

/** The shared findings of a project, read when the page opens and after a drop. Their text was written by agents: it is shown as plain text, never as markup. */
export function FindingsList({ pid }: { pid: string }) {
  const q = useAsync(() => api.findings(pid), [pid]) // not on every project event: each read runs git
  if (q.error) return <ErrorBox error={q.error} what="Could not load the shared findings." />
  const d = q.data
  if (!d?.total) return null
  return (
    <>
      <h2 className="sec">Shared findings <small>{d.on ? 'on' : 'switched off'}</small></h2>
      <p className="note">Short facts builders left for later builders. A builder gets one only while it is active and about its files. Drop one that is wrong.</p>
      <div className="stack">{d.findings.map((f) => <FindingCard key={f.id} f={f} pid={pid} onDone={q.reload} />)}</div>
      {d.total > d.findings.length && <p className="note">{d.total - d.findings.length} older not shown.</p>}
    </>
  )
}

function FindingCard({ f, pid, onDone }: { f: Finding; pid: string; onDone: () => void }) {
  const [asking, setAsking] = useState(false)
  const [reason, setReason] = useState('')
  const act = useAction()
  const drop = async () => { if (await act.run(() => api.dropFinding(pid, f.id, reason.trim())) !== undefined) { setAsking(false); onDone() } }
  return (
    <section className="card" aria-label={`Finding ${f.id}`} style={{ overflowWrap: 'anywhere' }}>
      <div className="row wrap">
        <b>{f.id}</b><span className={`pill ${PILL[f.state]}`}>{f.state}</span>
        <span className="plain">{f.task_id}, <Time ts={f.created_at} /></span>
        <span className="grow" />
        {f.state !== 'dropped' && !asking && <button className="btn btn-line btn-sm" onClick={() => setAsking(true)}>Drop</button>}
      </div>
      <p style={{ margin: '8px 0 4px' }}>{f.fact}</p>
      <div style={{ fontSize: 13 }}><span className="plain">How it was checked</span> {f.checked}</div>
      <div style={{ fontSize: 13 }}><span className="plain">Files</span> {f.files.join(', ')}</div>
      {f.state === 'dropped' && <div className="note" style={{ marginTop: 8 }}>Dropped by {f.dropped_by}: {f.reason}</div>}
      {asking && (
        <div className="row wrap" style={{ marginTop: 8 }}>
          <input type="text" aria-label="Why drop it" placeholder="Why drop it" maxLength={150} value={reason} onChange={(e) => setReason(e.target.value)} />
          <button className="btn btn-go btn-sm" disabled={act.busy || !reason.trim()} onClick={drop}>Drop finding</button>
          <button className="btn btn-no btn-sm" onClick={() => setAsking(false)}>Keep</button>
        </div>
      )}
      {act.error && <p className="detail" role="alert">{act.error}</p>}
    </section>
  )
}

/** The findings a builder run got in its prompt, with their text and the state they have now. */
export function ShownFindings({ pid, events }: { pid: string; events: RunEvent[] }) {
  const ids = events.filter((e) => e.kind === 'system' && e.payload?.event === 'team_findings_shown').flatMap((e) => (e.payload.ids as string[]) ?? [])
  const key = ids.join(',')
  const q = useAsync(() => (key ? api.findings(pid, key.split(',')) : Promise.resolve(null)), [pid, key])
  if (!ids.length) return null
  return (
    <section className="card" aria-label="Findings shown to this builder" style={{ overflowWrap: 'anywhere' }}>
      <div className="lbl" style={{ marginBottom: 6 }}>Findings shown to this builder</div>
      {q.error != null && <ErrorBox error={q.error} what="Could not load their text." />}
      {ids.map((id) => {
        const f = q.data?.findings.find((x) => x.id === id)
        return (
          <p key={id} style={{ fontSize: 13, margin: '6px 0 0' }}>
            <b>{id}</b> {f ? <><span className={`pill ${PILL[f.state]}`}>now {f.state}</span> {f.fact}</> : q.data ? 'no longer listed' : ''}
          </p>
        )
      })}
    </section>
  )
}
