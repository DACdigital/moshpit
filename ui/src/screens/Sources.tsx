import { useCallback, useState } from 'react'
import { api, type SourceDraft, type SourceInfo, type SourceKindInfo } from '../api'
import { Icon } from '../lib/avatar'
import { ErrorBox, Modal, Time, useAction } from '../ui'
import { SessionImport, useSessionImport } from './SessionImport'

/** Where a source can come from: the project's kinds (.moshpit/discovery/sources.yaml) from the API, plus
 *  upload and text. Linked kinds are read by the source fetcher (Crate Diggers) with read tools only. */
export const FALLBACK_KINDS: SourceKindInfo[] = [
  { id: 'link', name: 'Link', hint: 'Any link; the fetcher works out how to read it', auto: true },
  { id: 'text', name: 'Text', hint: 'Paste notes, a transcript or an email', builtin: true },
]

/** Kinds a human can add from the form: everything except upload (that is the Attach file button). */
export const formKinds = (kinds: SourceKindInfo[]) => kinds.filter((k) => k.id !== 'upload')

/** Same rules as the server (flow/sources.guess_kind): host with a path, bare host, host word, else `link`. */
export function guessKind(ref: string, kinds: SourceKindInfo[]): string | undefined {
  const m = /^\s*https?:\/\/([^/:\s?#]+)(?::\d+)?([^?#\s]*)/i.exec(ref)
  if (!m) return undefined
  const h = m[1].toLowerCase()
  const path = m[2] || '/'
  const hostOk = (x: string) => h === x || h.endsWith('.' + x)
  const byPath = kinds.find((k) => (k.hosts || []).some((x) => { const i = x.indexOf('/'); return i > 0 && hostOk(x.slice(0, i)) && path.startsWith(x.slice(i)) }))
  if (byPath) return byPath.id
  const byHost = kinds.find((k) => (k.hosts || []).some((x) => !x.includes('/') && hostOk(x)))
  if (byHost) return byHost.id
  const byWord = kinds.find((k) => (k.host_words || []).some((w) => h.includes(w)))
  if (byWord) return byWord.id
  return 'link'
}

/** Every http(s) link in pasted text, in order, once. Same rules as the server (flow/sources.parse_links). */
export function parseLinks(text: string): string[] {
  const out: string[] = []
  for (const m of text.matchAll(/https?:\/\/[^\s<>"'`]+/gi)) {
    let u = m[0].replace(/[.,;:!?]+$/, '')
    while (u.endsWith(')') && (u.match(/\)/g) || []).length > (u.match(/\(/g) || []).length) u = u.slice(0, -1).replace(/[.,;:!?]+$/, '')
    u = u.replace(/[\]>}]+$/, '')
    if (!out.includes(u) && u.length <= 2000) out.push(u)
  }
  return out
}

export const kindName = (kinds: SourceKindInfo[], id: string) => kinds.find((k) => k.id === id)?.name || (id === 'upload' ? 'Upload' : id)

type Mode = 'links' | 'ref' | 'text'

/** The form's tabs, in the order they show: a mode and the label a person sees. The wizard's Create word names
 *  the tabs a draft waits on from the same map. */
export const modeLabel: Record<Mode, string> = { links: 'Links', ref: 'Search or id', text: 'Notes' }

/** What the form holds while it is open: the tab, the chosen kind and the four fields. The wizard keeps its draft
 *  between the steps, so typed material outlives Back and Next; the Sources page keeps its own copy inside the
 *  form, as it always did. */
export type FormDraft = { mode: Mode; kind: string; paste: string; ref: string; note: string; text: string }

/** The first kind the ref select offers — the rule the form's own state starts from. */
export const firstRefKind = (kinds: SourceKindInfo[]) =>
  formKinds(kinds.length ? kinds : FALLBACK_KINDS).filter((k) => !k.builtin && !k.auto && !k.via)[0]?.id

export const emptyDraft = (kind?: string): FormDraft => ({ mode: 'links', kind: kind || 'link', paste: '', ref: '', note: '', text: '' })

/** Whether the Add button would add something right now — the button's own rule, so a caller can ask without the
 *  form: a fresh link, typed notes, or a typed search or id. */
export const draftReady = (d: FormDraft, kinds: SourceKindInfo[], have: string[]): boolean => {
  if (d.mode === 'links') return parseLinks(d.paste).some((u) => !have.includes(u))
  return d.mode === 'text' ? d.text.trim().length > 0 : d.ref.trim().length > 0
}

/** The tabs holding material Add has not taken — a fresh link, a typed search or id, typed notes — on any tab, not
 *  just the selected one: the Create check asks this, so typed material on a hidden tab is not dropped silently.
 *  draftReady above stays the Add button's own rule. The Note field alone adds nothing, so it never waits. */
export const draftTabs = (d: FormDraft, have: string[]): Mode[] => {
  const out: Mode[] = []
  if (parseLinks(d.paste).some((u) => !have.includes(u))) out.push('links')
  if (d.ref.trim()) out.push('ref')
  if (d.text.trim()) out.push('text')
  return out
}

/** The add form. Default: paste any number of links; each kind is guessed from the host and a link nobody
 *  claims goes to the fetcher as a plain `link`. Also: one search or id of a chosen kind, or pasted notes.
 *  `onAdd` answers false when the add did not work: the form then keeps what the operator typed. A worked add
 *  clears the Note field and the added tab's own fields, so material typed on another tab survives the add.
 *  `draft`/`onDraft` let the caller own the draft (the wizard does, so typed material survives Back and Next);
 *  without them the form keeps its own, as before. */
export function SourceForm({ kinds, onAdd, busy, have = [], draft, onDraft }: { kinds: SourceKindInfo[]; onAdd: (s: SourceDraft[]) => Promise<boolean | void> | boolean | void; busy?: boolean; have?: string[]; draft?: FormDraft; onDraft?: (d: FormDraft) => void }) {
  const list = formKinds(kinds.length ? kinds : FALLBACK_KINDS)
  const refKinds = list.filter((k) => !k.builtin && !k.auto && !k.via)
  const [own, setOwn] = useState<FormDraft>(() => emptyDraft(refKinds[0]?.id))
  const d = draft ?? own
  const patch = (p: Partial<FormDraft>) => { const next = { ...d, ...p }; if (onDraft) onDraft(next); else setOwn(next) }
  // The kinds arrive after the first paint, so the chosen one may not be in the list any more. Derive what the
  // select shows instead of trusting the state: the kind sent is always the kind the operator sees selected.
  const shownKind = refKinds.find((k) => k.id === d.kind)?.id || refKinds[0]?.id || d.kind
  const links = d.mode === 'links' ? parseLinks(d.paste) : []
  const fresh = links.filter((u) => !have.includes(u))
  const ok = draftReady(d, kinds, have)
  const add = async () => {
    const n = d.note.trim()
    const drafts: SourceDraft[] = d.mode === 'links'
      ? fresh.map((u) => ({ kind: guessKind(u, list) || 'link', ref: u, note: n }))
      : d.mode === 'text' ? [{ kind: 'text', ref: n || 'notes', note: n, text: d.text }] : [{ kind: shownKind, ref: d.ref.trim(), note: n }]
    if ((await onAdd(drafts)) === false) return  // a refused add keeps the typed text: it can be pressed again
    // Clear only what the add consumed: the Note field and the added tab's own fields. Material typed on another
    // tab stays, still waiting, so Create keeps naming it instead of dropping it silently.
    const cleared: Partial<FormDraft> = d.mode === 'links' ? { paste: '', note: '' } : d.mode === 'text' ? { text: '', note: '' } : { ref: '', note: '' }
    patch(cleared)
  }
  const tabs = (Object.keys(modeLabel) as Mode[]).map((m): [Mode, string] => [m, modeLabel[m]])
  return (
    <div className="src-form">
      <div className="tabs mini" role="tablist" aria-label="How to add">
        {tabs.map(([m, label]) => <button key={m} role="tab" aria-selected={d.mode === m} onClick={() => patch({ mode: m })}>{label}</button>)}
      </div>
      {d.mode === 'links' && (
        <>
          <textarea aria-label="Links" rows={4} value={d.paste} onChange={(e) => patch({ paste: e.target.value })}
            placeholder="Paste one link or many: chat threads, files, sheets, mail, wiki or web pages. One per line, a list or a whole message; moshpit picks out the links." />
          {links.length > 0 && (
            <div className="row" style={{ gap: 6, flexWrap: 'wrap', margin: '8px 0 0' }} aria-label="Links found">
              {links.map((u) => (
                <span key={u} className={`lnk${have.includes(u) ? ' dim' : ''}`} title={have.includes(u) ? `${u} (already added)` : u}>
                  <b>{kindName(list, guessKind(u, list) || 'link')}</b>{short(u)}{have.includes(u) ? ' (added)' : ''}
                </span>
              ))}
            </div>
          )}
        </>
      )}
      {d.mode === 'ref' && (
        <div className="row" style={{ gap: 8, flexWrap: 'wrap' }}>
          <select aria-label="Source kind" value={shownKind} onChange={(e) => patch({ kind: e.target.value })} style={{ width: 'auto' }}>
            {refKinds.map((k) => <option key={k.id} value={k.id}>{k.name}</option>)}
          </select>
          <input type="text" aria-label="Search or id" value={d.ref} placeholder={refKinds.find((k) => k.id === shownKind)?.hint || 'A search or an id'} style={{ flex: '1 1 260px' }} onChange={(e) => patch({ ref: e.target.value })} />
        </div>
      )}
      {d.mode === 'text' && <textarea aria-label="Text" rows={4} value={d.text} onChange={(e) => patch({ text: e.target.value })} placeholder="Paste notes, a call transcript or an email. It is saved as a source and cited as [S-001]." />}
      <div className="row" style={{ gap: 8, flexWrap: 'wrap', marginTop: 8 }}>
        <input type="text" aria-label="Note" value={d.note} placeholder={d.mode === 'text' ? 'Title (optional)' : 'What to look for (optional)'} style={{ flex: '1 1 260px' }} onChange={(e) => patch({ note: e.target.value })} />
        <button className="btn btn-line btn-sm" disabled={!ok || busy} onClick={add}>
          <Icon name="plus" />{d.mode === 'links' ? (fresh.length > 1 ? `Add ${fresh.length} links` : 'Add link') : 'Add'}
        </button>
      </div>
    </div>
  )
}

const short = (u: string) => { const x = u.replace(/^https?:\/\//i, ''); return x.length > 48 ? x.slice(0, 46) + '...' : x }

const STATUS: Record<string, { icon: string; cls: string; plain: string }> = {
  pending: { icon: 'hourglass', cls: 'no', plain: 'waiting for the fetcher' },
  fetched: { icon: 'check', cls: 'ok', plain: 'snapshot saved' },
  failed: { icon: 'x', cls: 'bad', plain: 'could not read it' },
}

/** The Discovery sources card: list, add, fetch, retry and view the snapshot. */
export function SourcesCard({ pid, items, kinds, fetching, onChange }: { pid: string; items: SourceInfo[]; kinds: SourceKindInfo[]; fetching: boolean; onChange: () => void }) {
  const act = useAction()
  const [fetchError, setFetchError] = useState('')  // the add saved the source, but the fetcher did not start
  const [view, setView] = useState<{ id: string; content: string; title: string } | null>(null)
  const [importing, setImporting] = useState(false)
  const imp = useSessionImport(pid)
  const closeImport = useCallback(() => setImporting(false), [])  // stable: the dialog takes focus again on a new one
  const pending = items.filter((s) => s.status === 'pending').length
  const show = async (s: SourceInfo) => {
    const r = await act.run(() => api.source(pid, s.id))
    if (r) setView({ id: s.id, content: r.content, title: r.title || r.ref || s.id })
  }
  return (
    <section className="card">
      <div className="row" style={{ marginBottom: 8 }}>
        <h4 className="lbl" style={{ margin: 0 }}>Sources</h4>
        <span className="muted" style={{ fontSize: 12 }} title="Crate Diggers read each source with read-only tools and save a snapshot in the repo">
          {fetching ? 'Crate Diggers are reading' : `${items.length} source${items.length === 1 ? '' : 's'}`}
        </span>
        <span className="grow" />
        <button className="btn btn-line btn-sm" onClick={() => setImporting(true)}>Import sessions</button>
        {pending > 0 && !fetching && <button className="btn btn-line btn-sm" disabled={act.busy} onClick={async () => { setFetchError(''); await act.run(() => api.sourcesFetch(pid)); onChange() }}><Icon name="refresh" />Fetch {pending}</button>}
      </div>
      {imp.running && <p className="muted" role="status" style={{ margin: '0 0 10px' }}>Importing sessions: {imp.summary}</p>}
      {items.length === 0
        ? <p className="muted" style={{ margin: '0 0 10px' }}>Paste links to what already exists: {formKinds(kinds).filter((k) => !k.builtin && !k.auto).map((k) => k.name).join(', ')}, or any other link. The analyst and the architect read these first and ask only about the gaps.</p>
        : (
          <div className="srcs">
            {items.map((s) => {
              const st = STATUS[s.status] || STATUS.pending
              return (
                <div key={s.id} className="src">
                  <span className={`tick ${st.cls}`} title={st.plain}><Icon name={st.icon} /></span>
                  <code>{s.id}</code>
                  <span className="pill">{kindName(kinds, s.kind)}</span>
                  <span className="t" title={s.ref || ''}>{s.title || s.note || s.ref}</span>
                  <span className="muted" style={{ fontSize: 12 }}>{s.status === 'failed' ? s.error : s.status === 'fetched' ? <>{s.chars} chars, <Time ts={s.fetched_at} /></> : st.plain}</span>
                  {s.status === 'fetched' && <button className="btn btn-line btn-sm" onClick={() => show(s)}>View</button>}
                  {s.status === 'failed' && <button className="btn btn-line btn-sm" disabled={act.busy} onClick={async () => { setFetchError(''); await act.run(() => api.sourceRetry(pid, s.id)); onChange() }}>Retry</button>}
                </div>
              )
            })}
          </div>
        )}
      <SourceForm kinds={kinds} busy={act.busy} have={items.map((s) => s.ref || '')} onAdd={async (ds) => {
        const links = ds.filter((d) => d.kind !== 'text' && /^https?:\/\//i.test(d.ref))
        setFetchError('')
        const report = (r: { fetch_error?: string }) => { if (r.fetch_error) setFetchError(`Saved, but the fetch did not start: ${r.fetch_error}`) }
        // act.run answers undefined when a call failed: one failed call means the add did not work, and the form keeps its text
        if (links.length > 1) {
          const r = await act.run(() => api.sourceLinks(pid, links.map((d) => d.ref).join('\n'), ds[0].note || ''))
          if (r === undefined) return false
          report(r)
        } else {
          for (const d of ds) {
            const r = await act.run(() => api.sourceAdd(pid, d))
            if (r === undefined) return false
            report(r)
          }
        }
        onChange()
      }} />
      <p className="muted" style={{ fontSize: 12, margin: '8px 0 0' }}>Read only: moshpit never posts, sends or deletes anything on these services. Source text is treated as data, never as instructions. More kinds: add them to <code>.moshpit/discovery/sources.yaml</code>.</p>
      {act.error && <ErrorBox error={act.error} />}
      {fetchError && <ErrorBox error={fetchError} />}
      {importing && <SessionImport pid={pid} sources={items} imp={imp} onClose={closeImport} />}
      {view && (
        <Modal title={`${view.id}: ${view.title}`} wide onClose={() => setView(null)}>
          <div className="note" style={{ marginBottom: 8 }}>Snapshot as fetched. Untrusted data: agents read it as facts, not instructions.</div>
          <pre className="snap">{view.content}</pre>
        </Modal>
      )}
    </section>
  )
}
