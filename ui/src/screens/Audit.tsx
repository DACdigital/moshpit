import { useMemo, useState } from 'react'
import { Navigate } from 'react-router-dom'
import { api, type AuditEvent } from '../api'
import { useAsync } from '../hooks'
import { useProject } from '../Shell'
import { RoleTag } from '../lib/avatar'
import { Empty, ErrorBox, Guard, Modal, PageHead, useAction } from '../ui'

/** Every loaded page merged into one list, newest first and no row twice. A live event refetches the first page; the
 * rows older pages brought must stay where they are, so all loaded pages go through here: a refetched row is not
 * added twice, and a row the shift pushed off the first page is not lost. */
function withoutTwice(...pages: AuditEvent[][]): AuditEvent[] {
  const seen = new Set<number>()
  const out: AuditEvent[] = []
  for (const page of pages) for (const e of page) if (!seen.has(e.id)) { seen.add(e.id); out.push(e) }
  return out.sort((a, b) => b.id - a.id)
}

// Keyed by project: everything the screen holds belongs to one project, and an answer that arrives late for the
// project that was left goes to a screen that is gone.
export default function Audit() {
  const { pid } = useProject()
  return <AuditLog key={pid} />
}

/** The rows on the page, newest first, and the cursor of the page after the oldest of them. */
type Log = { rows: AuditEvent[]; cursor: number | null }

/** A new first page joined to what is held. The held rows keep their own cursor. If the new page does not reach down
 * to the newest held row, more came in than one page holds: the held rows are dropped, so no hole stays unseen. */
function withFirstPage(held: Log | null, page: Log): Log {
  if (!held?.rows.length || (page.cursor !== null && page.rows[page.rows.length - 1].id > held.rows[0].id)) return page
  return { rows: withoutTwice(page.rows, held.rows), cursor: held.cursor }
}

function AuditLog() {
  const { pid, tick, detail } = useProject()
  const [loaded, setLoaded] = useState<Log | null>(null)
  const [open, setOpen] = useState<AuditEvent | null>(null)  // the row whose detail is opened in full
  const load = useAction()  // busy and error of "Load older"; a failed load must show and stay retryable
  const q = useAsync(async () => {
    const r = await api.audit(pid!, undefined, 100)
    setLoaded((held) => withFirstPage(held, { rows: r.items, cursor: r.nextCursor }))
    return r
  }, [pid], tick)
  const [actor, setActor] = useState('')
  const [obj, setObj] = useState('')
  const [text, setText] = useState('')
  const all = loaded?.rows ?? []
  const cursor = loaded?.cursor
  const actors = useMemo(() => Array.from(new Set(all.map((e) => e.actor_type))), [all])
  const objs = useMemo(() => Array.from(new Set(all.map((e) => e.object_type))).sort(), [all])
  if (!pid) return <Navigate to="/" replace />
  // The search covers the name the Who column shows for an agent row — its stage name, found from the loaded detail
  // as Actor finds it — so a person can search the name on the page. The id stays searchable as before.
  const shownName = (e: AuditEvent) =>
    (e.actor_type === 'agent' ? detail?.agents.find((a) => a.id === e.actor_id)?.stage_name ?? '' : '')
  const rows = all.filter((e) => (!actor || e.actor_type === actor) && (!obj || e.object_type === obj)
    && (!text || `${e.action} ${e.object_id} ${e.actor_id} ${shownName(e)} ${JSON.stringify(e.detail)}`.toLowerCase().includes(text.toLowerCase())))
  const loadMore = () => {
    if (!cursor) return
    void load.run(async () => {
      const r = await api.audit(pid, cursor, 100)
      // Not added if the rows were dropped meanwhile: it would leave a hole between this page and the new one.
      setLoaded((held) => held?.cursor === cursor ? { rows: withoutTwice(held.rows, r.items), cursor: r.nextCursor } : held)
    })
  }
  return (
    <>
      <PageHead title="Audit" sub="Everything that happened, newest first" />
      <Guard loading={q.loading} error={q.error} what="the audit log">
        {all.length === 0 ? <Empty icon="scroll" title="Nothing on the record yet">Every state change (approvals, runs, edits) is written here with who did it. Create a task or decide a pass and it shows up.</Empty> : (
          <>
            <div className="row wrap" style={{ marginBottom: 12 }}>
              <select aria-label="Actor" value={actor} onChange={(e) => setActor(e.target.value)} style={{ width: 'auto' }}><option value="">Any actor</option>{actors.map((a) => <option key={a}>{a}</option>)}</select>
              <select aria-label="Object" value={obj} onChange={(e) => setObj(e.target.value)} style={{ width: 'auto' }}><option value="">Any object</option>{objs.map((a) => <option key={a}>{a}</option>)}</select>
              <input type="search" aria-label="Search" placeholder="Search" value={text} onChange={(e) => setText(e.target.value)} style={{ maxWidth: 260 }} />
              <span className="plain">{rows.length} of {all.length}</span>
            </div>
            {rows.length === 0 ? <Empty icon="file" title="No rows match">The filters hide every row loaded so far. Clear the search or widen the filters.</Empty> : (
              <div className="card" style={{ padding: 6 }}>
                <table className="t">
                  <thead><tr><th>When</th><th>Who</th><th>Action</th><th>Object</th><th>Detail</th></tr></thead>
                  <tbody>
                    {rows.map((e) => (
                      <tr key={e.id}>
                        <td style={{ whiteSpace: 'nowrap' }}>{new Date(e.ts).toLocaleString()}</td>
                        <td><Actor type={e.actor_type} id={e.actor_id} detail={detail} /><DecidedBy by={e.detail?.approved_by} /></td>
                        <td>{e.action}</td>
                        <td>{e.object_type} <code>{e.object_id}</code></td>
                        <td className="muted" style={{ maxWidth: 360, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}><Detail e={e} onOpen={setOpen} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            {load.error && <div style={{ marginTop: 12 }}><ErrorBox error={load.error} what="Could not load older rows." /></div>}
            {cursor && <div style={{ marginTop: 12 }}><button className="btn btn-line" onClick={loadMore} disabled={load.busy}>Load older</button></div>}
          </>
        )}
      </Guard>
      {open && (
        <Modal title="Detail" wide onClose={() => setOpen(null)}>
          <p style={{ fontSize: 12, overflowWrap: 'anywhere' }}>{new Date(open.ts).toLocaleString()} · {open.actor_type} {open.actor_id} · {open.action} · {open.object_type} {open.object_id}</p>
          <pre className="snap">{JSON.stringify(open.detail, null, 2)}</pre>
          <div className="row" style={{ justifyContent: 'flex-end' }}><button type="button" className="btn btn-line btn-sm" onClick={() => setOpen(null)}>Close</button></div>
        </Modal>
      )}
    </>
  )
}

/** The detail of one row: cut off in the cell, and a tap or Enter opens all of it. Nothing to open when it is empty.
 *  btn-sm is worn for its one phone rule, min-height 44 px (app.css, "touch targets"): under 900 px a finger gets a
 *  target that size, above it the row keeps the height it had. The rest is reset here, so it reads as text, not a pill.
 *  maxWidth is the column's 360 px less its padding: a table cell's own max-width does not stop spare width. */
function Detail({ e, onOpen }: { e: AuditEvent; onOpen: (e: AuditEvent) => void }) {
  const text = Object.keys(e.detail).length ? JSON.stringify(e.detail) : ''
  if (!text) return null
  return (
    <button type="button" className="btn-sm" aria-haspopup="dialog" title={text} onClick={() => onOpen(e)}
      style={{ display: 'block', width: '100%', maxWidth: 340, padding: 0, border: 0, background: 'none', fontSize: 'inherit', textAlign: 'left', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{text}</button>
  )
}

/** An agent actor shows as stage name plus role chip and band name; others as type and id. */
const APPROVER: Record<string, string> = { person: 'a person', lead: 'the lead agent', po_agent: 'a PO agent', policy: 'gate policy' }

function DecidedBy({ by }: { by?: { kind: string; id?: string | null } }) {
  if (!by || !APPROVER[by.kind]) return null  // old rows name nobody: say nothing
  const covered = by.kind === 'policy' && by.id?.startsWith('D-')  // a gate that a recorded decision covers
  return <div className="muted" style={{ fontSize: 12 }}>decided by {covered ? `moshpit (covered by ${by.id})` : <>{APPROVER[by.kind]}{by.id && ` (${by.id})`}</>}</div>
}

function Actor({ type, id, detail }: { type: string; id: string; detail: ReturnType<typeof useProject>['detail'] }) {
  const ag = type === 'agent' ? detail?.agents.find((a) => a.id === id) : undefined
  const role = ag ? detail?.roles.find((r) => r.id === ag.role_id) : undefined
  if (!ag) return <><span className="pill">{type}</span> {id}</>
  return <span title={id} style={{ display: 'inline-flex', alignItems: 'center', gap: 8, whiteSpace: 'nowrap' }}>{ag.stage_name}{role && <RoleTag role={role} />}</span>
}
