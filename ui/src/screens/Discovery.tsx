import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, Navigate } from 'react-router-dom'
import { Md } from '../lib/md'
import { useStickToBottom } from '../useStickToBottom'
import { isOpenQuestion } from './Questions'
import { api, ApiError, type Challenge, type Discovery as Disc, type DiscoveryMessage, type DocBlock, type Estimate, type Section } from '../api'
import { useAsync } from '../hooks'
import { Avatar, Icon, RoleTag, specFor, stateOf } from '../lib/avatar'
import { SourcesCard } from './Sources'
import { useProject } from '../Shell'
import { Bar, Confirm, Empty, ErrorBox, Guard, Loading, NoteDialog, PageHead, Time, useAction } from '../ui'

type Tab = 'brief' | 'architecture' | 'estimate' | 'challenge' | 'verdict'
const TABS: [Tab, string][] = [['brief', 'Brief'], ['architecture', 'Architecture'], ['estimate', 'Estimate'], ['challenge', 'Challenge'], ['verdict', 'Verdict']]

/** Copy with a fallback: navigator.clipboard is missing when the app is served over plain HTTP. */
export async function copy(text: string) {
  if (navigator.clipboard) return navigator.clipboard.writeText(text).then(() => true)
  const box = document.body.appendChild(document.createElement('textarea'))
  box.value = text
  box.select()
  const ok = document.execCommand('copy')
  box.remove()
  if (!ok) throw new Error('The browser did not copy the text. Select it and copy it by hand.')
  return true
}

/** Under a message an agent has not taken: who, and for a lost one, copy and resend. Nothing is resent by itself. */
function Delivery({ msg, pid, closed, onSent }: { msg: DiscoveryMessage; pid: string; closed: boolean; onSent: () => void }) {
  const act = useAction()
  const sending = useRef(false)
  const [copied, setCopied] = useState(false)
  const roles = Object.entries(msg.delivery ?? {}) as ['analyst' | 'architect', string][]
  if (roles.length === 0) return null
  const queued = roles.filter(([, s]) => s === 'queued').map(([r]) => r)
  const lost = roles.filter(([, s]) => s === 'not_delivered').map(([r]) => r)
  const resend = async () => {
    if (sending.current) return  // two presses in one tick can beat act.busy
    sending.current = true
    if (await act.run(() => api.discoverySend(pid, msg.text, lost.length === 1 ? lost[0] : 'both', msg.id))) onSent()
    sending.current = false
  }
  return (
    <div className="delivery">
      {queued.length > 0 && <div className="muted">Queued for the {queued.join(' and the ')}: not delivered yet.</div>}
      {lost.length > 0 && <>
        <div className="lost"><Icon name="alert" />Not delivered to the {lost.join(' or the ')}.</div>
        {!msg.attachment && <>
          <div className="muted">The agent may already have it.</div>
          <div className="row wrap">
            <button className="btn btn-line btn-sm" onClick={() => act.run(() => copy(msg.text)).then((done) => setCopied(!!done))}>{copied ? 'Copied' : 'Copy text'}</button>
            {!closed && <button className="btn btn-line btn-sm" disabled={act.busy} onClick={resend}>Send again</button>}
          </div>
        </>}
      </>}
      {act.error && <ErrorBox error={act.error} />}
    </div>
  )
}

function Tick({ ok }: { ok: boolean }) { return <span className={`tick ${ok ? 'ok' : 'no'}`} title={ok ? 'complete' : 'open'}><Icon name={ok ? 'check' : 'clock'} /></span> }

type Print = Record<string, string>
type Saved = (print?: Print) => void

/** The parts of the fingerprint each tab shows. The other tabs show nothing that is signed. */
const signedKeys = (d: Disc): Partial<Record<Tab, string[]>> => ({ brief: d.brief.sections.map((s) => s.section), architecture: d.architecture.sections.map((s) => s.section), estimate: ['estimate'] })
const pick = (print: Print, keys: string[]): Print => Object.fromEntries(keys.filter((k) => print[k]).map((k) => [k, print[k]]))

function SectionView({ s, pid, onSaved }: { s: Section; pid: string; onSaved: Saved }) {
  const [edit, setEdit] = useState(false)
  const [text, setText] = useState(s.text)
  const act = useAction()
  useEffect(() => { if (!edit) setText(s.text) }, [s.text, edit])
  const save = async (complete?: boolean) => { const r = await act.run(() => api.discoverySection(pid, s.section, { text, ...(complete === undefined ? {} : { complete }) })); if (r !== undefined) { setEdit(false); onSaved(r.fingerprint) } }
  return (
    <div className="sec">
      <h4><Tick ok={s.complete} />{s.title}{s.required && <span className="plain" title="Required before signing">required</span>}<span className="grow" style={{ flex: 1 }} />
        {!edit && <button className="btn btn-line btn-sm" onClick={() => setEdit(true)}>Edit</button>}</h4>
      {edit ? (
        <div className="stack">
          <textarea value={text} onChange={(e) => setText(e.target.value)} rows={6} aria-label={`Edit ${s.title}`} />
          <div className="row"><button className="btn btn-go btn-sm" disabled={act.busy} onClick={() => save()}>Save</button>
            <button className="btn btn-line btn-sm" disabled={act.busy} onClick={() => save(!s.complete)}>{s.complete ? 'Save and mark open' : 'Save and mark complete'}</button>
            <button className="btn btn-line btn-sm" onClick={() => setEdit(false)}>Cancel</button></div>
          {act.error && <ErrorBox error={act.error} />}
        </div>
      ) : s.text ? <Md className="txt" text={s.text} /> : <div className="txt empty-t">Nothing written yet. The {s.required ? 'agent fills this in as you chat' : 'agent may add this'}.</div>}
    </div>
  )
}

function DocView({ doc, pid, onSaved, who }: { doc: DocBlock; pid: string; onSaved: Saved; who: string }) {
  return (
    <div className="doc">
      <div className="row" style={{ marginBottom: 6 }}><span className="plain">{doc.required_complete} of {doc.required_total} required sections complete</span><span className="grow" /><span className="plain">written by the {who}</span></div>
      <Bar value={doc.required_complete} total={doc.required_total} />
      {doc.sections.map((s) => <SectionView key={s.section} s={s} pid={pid} onSaved={onSaved} />)}
    </div>
  )
}

function EstimateView({ est }: { est: Estimate | null }) {
  const calc = useMemo(() => {
    const byRole: Record<string, number> = {}, byPrio: Record<string, number> = {}
    let total = 0
    for (const e of est?.epics ?? []) for (const t of e.tasks) { byRole[t.role] = (byRole[t.role] ?? 0) + t.hours; byPrio[t.priority] = (byPrio[t.priority] ?? 0) + t.hours; total += t.hours }
    return { byRole, byPrio, total }
  }, [est])
  if (!est || est.epics.length === 0) return <Empty icon="list" title="No estimate yet">The architect writes the estimate: epics and tasks with a role, hours and a priority. It appears here once the architect has a first version.</Empty>
  return (
    <div className="stack">
      {est.problems && est.problems.length > 0 && <div className="errbox"><Icon name="alert" /><div><b>Problems in the estimate</b><ul style={{ margin: '4px 0 0', paddingLeft: 18 }}>{est.problems.map((p, i) => <li key={i}>{p}</li>)}</ul></div></div>}
      <div style={{ overflowX: 'auto' }}>
        <table className="t">
          <thead><tr><th>Id</th><th>Task</th><th>Role</th><th className="num">Hours</th><th>Priority</th><th>Notes</th></tr></thead>
          <tbody>
            {est.epics.map((e) => (
              <FragmentRows key={e.id} e={e} />
            ))}
          </tbody>
          <tfoot><tr><td colSpan={3}>Total tasks</td><td className="num">{calc.total} h</td><td colSpan={2} /></tr></tfoot>
        </table>
      </div>
      <div className="grid" style={{ gridTemplateColumns: '1fr 1fr' }}>
        <div><h4 className="lbl" style={{ margin: '0 0 6px' }}>Hours by role</h4><dl className="kv">{Object.entries(calc.byRole).map(([k, v]) => <><dt key={k}>{k}</dt><dd key={k + 'v'}>{v} h</dd></>)}</dl></div>
        <div><h4 className="lbl" style={{ margin: '0 0 6px' }}>Hours by priority</h4><dl className="kv">{Object.entries(calc.byPrio).map(([k, v]) => <><dt key={k}>{k}</dt><dd key={k + 'v'}>{v} h</dd></>)}</dl></div>
      </div>
      {est.totals && Object.keys(est.totals).length > 0 && (
        <div><h4 className="lbl" style={{ margin: '0 0 6px' }}>Totals with overhead (from moshpit)</h4>
          <dl className="kv">{Object.entries(est.totals).map(([k, v]) => <><dt key={k}>{k.replace(/_/g, ' ')}</dt><dd key={k + 'v'}>{typeof v === 'object' ? JSON.stringify(v) : String(v)}</dd></>)}</dl></div>
      )}
    </div>
  )
}

function FragmentRows({ e }: { e: Estimate['epics'][number] }) {
  const h = e.tasks.reduce((n, t) => n + t.hours, 0)
  return (
    <>
      <tr className="epic"><td>{e.id}</td><td colSpan={2}>{e.title}{e.conditional && <span className="pill warn" style={{ marginLeft: 8 }} title="Depends on an open PoC or decision">conditional</span>}</td><td className="num">{h} h</td><td colSpan={2} /></tr>
      {e.tasks.map((t) => (
        <tr key={t.id}>
          <td><code>{t.id}</code></td><td>{t.title}{t.output && <div className="muted" style={{ fontSize: 12.5 }}>Output: {t.output}</div>}</td>
          <td>{t.role}</td><td className="num">{t.hours}</td><td><span className={`prio ${t.priority}`}>{t.priority}</span></td>
          <td className="muted" style={{ fontSize: 12.5 }}>{[t.blocker && `Blocked by ${t.blocker}`, t.assumption && `Assumes: ${t.assumption}`, t.refs?.length ? t.refs.join(', ') : ''].filter(Boolean).join('. ')}</td>
        </tr>
      ))}
    </>
  )
}

// A challenge is {verdict, text} from the API (older rows may be plain text).
function ChallengeNote({ title, c }: { title: string; c?: Challenge | string | null }) {
  const note = typeof c === 'string' ? { text: c } : c ?? null
  return (
    <div className="sec">
      <h4>{title}{note?.verdict && <span className={`pill ${note.verdict === 'ok' ? 'ok' : 'warn'}`} style={{ marginLeft: 8 }}>{note.verdict}</span>}</h4>
      {note?.text ? <Md className="txt" text={note.text} /> : <div className="txt">Not written yet.</div>}
    </div>
  )
}

export default function Discovery() {
  const { pid, detail, tick } = useProject()
  const d = useAsync(() => api.discovery(pid!), [pid], tick)
  const m = useAsync(() => api.discoveryMessages(pid!), [pid], tick)
  const c = useAsync(() => api.discoveryChecks(pid!), [pid], tick)
  const waiting = useAsync(() => api.approvals(pid!, 'open'), [pid], tick)
  const kinds = useAsync(() => api.sources(pid!), [pid])
  const [tab, setTab] = useState<Tab>('brief')
  const [text, setText] = useState('')
  const [to, setTo] = useState<'both' | 'analyst' | 'architect'>('both')
  const [signAsk, setSignAsk] = useState(false)
  const [backAsk, setBackAsk] = useState(false)
  const send = useAction(), sign = useAction(), attach = useAction(), back = useAction(), approve = useAction()
  // The signature covers what each tab showed when it was first shown here, not the latest load: the page loads new
  // text by itself. `read`: that fingerprint, by tab. `refused`: the load the server found outdated.
  const [read, setRead] = useState<Partial<Record<Tab, Print>>>({})
  const [refused, setRefused] = useState<Disc | null>(null)
  const file = useRef<HTMLInputElement>(null)
  const log = useRef<HTMLDivElement>(null)
  const sending = useRef(false)
  const items = m.data?.items ?? []
  const own = items.filter((i) => i.from === 'human').length
  const openAsks = (m.data?.pending_questions ?? []).filter(isOpenQuestion).length  // answered in Open questions, one list
  // What can make the chat taller: a new last message, the note about your questions, the names and role tags in the
  // rows, the delivery lines under your messages. By content, not by object: every project event loads the data again,
  // and a reload that brings nothing new must not move the reader. Not the number of messages: it stops at 200.
  const grows = JSON.stringify([items[items.length - 1]?.id, openAsks, items.map((i) => i.delivery),
    detail?.roles, detail?.agents.map((a) => [a.id, a.role_id, a.stage_name])])
  const stick = useStickToBottom(log, [grows, own], own)
  useEffect(() => { setRead({}); setRefused(null) }, [pid])
  useEffect(() => {
    if (!d.data?.fingerprint || d.data === refused) return
    const keys = signedKeys(d.data)
    if (refused) {  // a tab with another text now has to be opened again
      const now = d.data.fingerprint
      setRead((r) => Object.fromEntries(Object.entries(r).filter(([t, print]) => keys[t as Tab]?.every((k) => print[k] === now[k]))))
      setRefused(null)
    } else if (keys[tab] && !read[tab]) {
      setRead({ ...read, [tab]: pick(d.data.fingerprint, keys[tab]) })
    }
  }, [d.data, tab, read, refused])
  if (!pid) return <Navigate to="/" replace />

  const disc: Disc | null = d.data
  const stage = disc?.stage ?? 'not_started'
  const reload = () => { d.reload(); m.reload(); c.reload(); waiting.reload() }
  const sendMsg = async () => {
    if (sending.current) return  // a send is in flight. A ref, not send.busy: two presses in one tick can beat the state update
    const t = text.trim(); if (!t) return
    sending.current = true
    stick.armJump(own)  // before the POST: the event stream can draw your message before the POST returns
    if (await send.run(() => api.discoverySend(pid, t, to))) { setText(''); reload() } else stick.cancelJump()
    sending.current = false  // a failed send stays retryable: send.run catches its own errors and returns undefined
  }
  const sections = [...(disc?.brief.sections ?? []), ...(disc?.architecture.sections ?? [])]
  const bothReady = sections.filter((s) => s.required).every((s) => s.complete)
  const failing = (c.data?.checks ?? []).filter((x) => !x.ok && !x.warning)
  const warnings = (c.data?.checks ?? []).filter((x) => !x.ok && x.warning)
  const notBest = stage === 'ready' && disc?.verdict?.best === false
  // why a signature now would be an override (the server marks the pass with the same words)
  const override = stage === 'ready' && disc?.verdict?.best ? '' : disc?.verdict?.best === false ? 'the last verdict is not yet' : 'no verdict yet'
  const signed = disc?.next.actor === 'signed' && !!disc.signed  // signed: who and when come from the approved gate
  const closed = signed || disc?.next.actor === 'nobody'  // the phase is past Discovery: read-only, nothing to send or sign
  const phaseId = detail?.current_phase ?? ''
  const phaseName = detail?.phases.find((p) => p.id === phaseId)?.name ?? (phaseId || 'the next phase')
  const ordered = [...(detail?.phases ?? [])].sort((a, b) => a.position - b.position)
  const afterDiscovery = ordered[ordered.findIndex((p) => p.id === 'discovery') + 1]?.name ?? 'the next phase'  // the template decides
  const phaseScreen: Record<string, string> = { design: 'design', build: 'roadmap' }  // where each later phase is worked on
  const doBack = async (note: string) => { setBackAsk(false); if (await back.run(() => api.discoverySendBack(pid, note)) !== undefined) reload() }
  const doSign = async () => { setSignAsk(false); if (await sign.run(() => api.discoverySign(pid)) !== undefined) reload() }
  const gate = waiting.data?.items.find((a) => a.gate === 'phase' && a.payload?.phase_id === 'discovery')  // raised, not yet signed
  const unread = TABS.find(([k]) => (k === 'brief' || k === 'architecture' || (k === 'estimate' && !!disc?.estimate?.epics.length)) && !read[k])
  const doApprove = async () => {
    await approve.run(async () => {
      try {
        await api.decide(pid, gate!.id, 'approve', undefined, undefined, undefined, Object.assign({}, ...Object.values(read)))
      } catch (e) {
        if (e instanceof ApiError && e.code === 'TEXT_CHANGED') setRefused(disc)
        throw e
      }
    })
    reload()
  }
  // the person's own save changes only the section they saved, in what they sign
  const saved: Saved = (print) => { setRead((r) => r[tab] ? { ...r, [tab]: { ...r[tab], ...print } } : r); reload() }
  const who = (msg: DiscoveryMessage) => {
    const ag = detail?.agents.find((a) => a.id === msg.agent_id) ?? detail?.agents.find((a) => a.role_id === msg.role)
    const role = detail?.roles.find((r) => r.id === (ag?.role_id ?? msg.role))
    return { ag, role }
  }

  return (
    <>
      <PageHead title="Discovery" sub="Soundcheck: find out what to build">
        <span className="plain">Stage: {stage.replace('_', ' ')}</span>
      </PageHead>
      <div className="note" style={{ marginBottom: 14 }} aria-label="Who acts next">{disc?.next.text ?? ''}</div>
      <Guard loading={d.loading && !disc} error={d.error} what="Discovery">
        <div className={`disc ${gate?.mode === 'human' ? 'signing' : ''}`}>
          <section className="card chat" aria-label="Discovery chat">
            <div className="log" ref={log} aria-live="polite">
              {!m.data && (m.error
                ? <ErrorBox error={m.error} what="Could not load the chat." action={<button className="btn btn-line btn-sm" onClick={reload}><Icon name="refresh" />Try again</button>} />
                : m.loading && <Loading />)}
              {m.data && items.length === 0 && m.data.pending_questions.length === 0 && (
                <Empty icon="msg" title="Say what you want to build">The analyst and the architect answer here and ask you questions. Write a few lines below and press Send. That starts both of them.</Empty>
              )}
              {items.map((msg) => {
                const { ag, role } = who(msg)
                const me = msg.from === 'human'
                return (
                  <div key={msg.id} className={`msg ${me ? 'me' : ''}`}>
                    {!me && <Avatar spec={specFor(role, ag)} size={40} state={ag ? stateOf(ag.status, ag.started_at, ag.step) : undefined} />}
                    <div>
                      <div className="who">{me ? 'You' : <>{ag?.stage_name ?? msg.role ?? 'Agent'}{role && <RoleTag role={role} />}</>}<span className="when"><Time ts={msg.ts} /></span></div>
                      <div className="bub">{msg.type === 'question' && msg.questions?.length ? msg.questions.map((q, i) => <div key={i}>{q.text}</div>) : <Md text={msg.text} />}{msg.attachment && <div className="plain" style={{ marginTop: 4 }}>Attached: {msg.attachment.name}</div>}</div>
                      {me && <Delivery msg={msg} pid={pid} closed={closed} onSent={reload} />}
                    </div>
                  </div>
                )
              })}
              {openAsks > 0 && <div className="note"><Link to={`/p/${pid}/questions`}>{openAsks} {openAsks === 1 ? 'question waits' : 'questions wait'} in Open questions</Link></div>}
            </div>
            {closed ? <div className="compose"><div className="note">Discovery is closed: the chat is read-only and the crew works in {phaseName} now.</div></div> : <div className="compose">
              <textarea value={text} onChange={(e) => setText(e.target.value)} placeholder="Write to the crew. Ctrl+Enter sends." aria-label="Message"
                onKeyDown={(e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) sendMsg() }} />
              <div className="row wrap">
                <label className="plain" htmlFor="to">To</label>
                <select id="to" value={to} onChange={(e) => setTo(e.target.value as typeof to)} style={{ width: 'auto' }}>
                  <option value="both">Both</option><option value="analyst">Analyst</option><option value="architect">Architect</option>
                </select>
                <input ref={file} type="file" hidden onChange={async (e) => { const f = e.target.files?.[0]; if (f) { await attach.run(() => api.discoveryMaterial(pid, f)); e.target.value = ''; reload() } }} />
                <button className="btn btn-line btn-sm" onClick={() => file.current?.click()} disabled={attach.busy}><Icon name="paperclip" />Attach file</button>
                <span className="grow" />
                <button className="btn btn-go" disabled={send.busy || !text.trim()} onClick={sendMsg}><Icon name="send" />Send</button>
              </div>
              {(send.error || attach.error) && <ErrorBox error={send.error || attach.error} />}
              {(disc?.material?.length ?? 0) > 0 && <div className="plain">Material: {disc!.material!.map((x) => x.name).join(', ')}</div>}
            </div>}
          </section>

          <div className="stack">
            <SourcesCard key={pid} pid={pid!} items={disc?.sources ?? []} kinds={kinds.data?.kinds ?? []} fetching={!!disc?.runs?.fetcher} onChange={reload} />
            <section className="card">
              <div className="tabs" role="tablist">
                {TABS.map(([k, label]) => <button key={k} role="tab" aria-selected={tab === k} onClick={() => setTab(k)}>{label}</button>)}
              </div>
              {disc && tab === 'brief' && <DocView doc={disc.brief} pid={pid} onSaved={saved} who="analyst" />}
              {disc && tab === 'architecture' && <DocView doc={disc.architecture} pid={pid} onSaved={saved} who="architect" />}
              {disc && tab === 'estimate' && <EstimateView est={disc.estimate} />}
              {disc && tab === 'challenge' && (
                disc.challenge && (disc.challenge.ba_on_architecture || disc.challenge.architect_on_brief) ? (
                  <div className="doc">
                    <ChallengeNote title="Analyst on the architecture" c={disc.challenge.ba_on_architecture} />
                    <ChallengeNote title="Architect on the brief" c={disc.challenge.architect_on_brief} />
                  </div>
                ) : <Empty icon="swords" title="No challenge yet">When both documents are ready, each agent reviews the other against your goal. Their notes show here.</Empty>
              )}
              {disc && tab === 'verdict' && (
                disc.verdict ? (
                  <div className="doc">
                    <div className="sec"><h4><span className={`pill ${disc.verdict.best ? 'ok' : 'warn'}`}>{disc.verdict.best ? 'Best we can ship: yes' : 'Best we can ship: no'}</span></h4><Md className="txt" text={disc.verdict.summary} /></div>
                    {(disc.verdict.tradeoffs?.length ?? 0) > 0 && <div className="sec"><h4>Open trade-offs</h4><ul style={{ margin: 0, paddingLeft: 18 }}>{disc.verdict.tradeoffs!.map((t, i) => <li key={i}>{t}</li>)}</ul></div>}
                  </div>
                ) : <Empty icon="crown" title="No verdict yet">After the challenge round the lead agent says whether this is the best we can ship, with the trade-offs still open.</Empty>
              )}
            </section>

            <section className="card">
              <h4 className="lbl" style={{ margin: '0 0 10px' }}>Checks</h4>
              {c.error ? <ErrorBox error={c.error} /> : c.loading ? <Loading /> : (c.data?.checks.length ?? 0) === 0
                ? <div className="muted">Checks run on the brief, the architecture and the estimate. They show here once there is something to check.</div>
                : <div className="checks">{c.data!.checks.map((x) => <div key={x.id} className="c"><span className={`tick ${x.ok ? 'ok' : x.warning ? 'warn' : 'bad'}`} title={x.ok ? 'passes' : x.warning ? 'warning: does not block signing' : 'failing'}><Icon name={x.ok ? 'check' : x.warning ? 'alert' : 'x'} /></span><div>{x.id.replace(/_/g, ' ')}{x.warning && !x.ok && ' (warning)'}{x.detail && <small>{x.detail}</small>}</div></div>)}</div>}
            </section>

            {closed ? (
              <section className="card hi" aria-label={signed ? 'Signed' : 'Closed'}>
                <b>{signed ? 'Signed' : 'Closed'}</b>
                <div className="muted" style={{ fontSize: 13 }}>{signed
                  ? <>Signed by {disc?.signed?.by ?? disc?.signed?.kind}{disc?.signed?.at && <> on <Time ts={disc.signed.at} /></>}. The brief and the architecture are final.</>
                  : disc?.next.text}</div>
                <div style={{ marginTop: 8 }}><Link className="btn btn-go" to={`/p/${pid}/${phaseScreen[phaseId] ?? ''}`}>Go to {phaseName}</Link></div>
              </section>
            ) : <section className="card hi">
              <div className="row wrap">
                <div style={{ flex: 1, minWidth: 220 }}>
                  <b>Sign the brief, architecture and estimate</b>
                  <div className="muted" style={{ fontSize: 13 }}>{bothReady ? 'Both documents have their required sections.' : 'Some required sections are still open. Signing then is possible once both documents are complete.'}{warnings.length > 0 && ` ${warnings.length} warning${warnings.length > 1 ? 's' : ''}.`}{stage !== 'ready' && stage !== 'not_started' && bothReady ? ' The challenge or verdict step is not finished and will be skipped.' : ''}</div>
                  {failing.length > 0 && <>
                    <div className="muted" style={{ marginTop: 6, fontSize: 13 }}>{failing.length} check{failing.length > 1 ? 's' : ''} failing before you sign:</div>
                    <ul style={{ margin: '2px 0 0', paddingLeft: 18, fontSize: 13 }}>
                      {failing.map((f) => <li key={f.id}>{f.id.replace(/_/g, ' ')}{f.detail ? `: ${f.detail}` : ''}</li>)}
                    </ul>
                  </>}
                </div>
                {stage !== 'not_started' && <button className={`btn ${notBest ? 'btn-go btn-big' : 'btn-line'}`} disabled={back.busy} onClick={() => setBackAsk(true)}><Icon name="undo" />Send back to fix</button>}
                {!gate ? <button className={`btn ${notBest ? 'btn-line' : 'btn-go btn-big'}`} disabled={!bothReady || sign.busy} onClick={() => setSignAsk(true)}><Icon name="pen" />{disc?.verdict?.best === false ? 'Sign anyway' : 'Sign it'}</button>
                  : gate.mode === 'human' && <button className="btn btn-go btn-big" disabled={!!unread || approve.busy || !!refused} onClick={doApprove}><Icon name="check" />{unread ? `Open ${unread[1]} first` : 'Approve'}</button>}
              </div>
              {notBest && <div className="note" style={{ marginTop: 8 }}>The lead says not yet: {disc!.verdict!.summary?.slice(0, 300)} Send it back with what to fix: the analyst and the architect update their documents and challenge each other again.</div>}
              {sign.error && <div style={{ marginTop: 8 }}><ErrorBox error={sign.error} /></div>}
              {approve.error && <div style={{ marginTop: 8 }}><ErrorBox error={approve.error} /></div>}
              {back.error && <div style={{ marginTop: 8 }}><ErrorBox error={back.error} /></div>}
              <div className="plain" style={{ marginTop: 6 }}>{!gate ? <>Signing raises a backstage pass. You approve it here, after you read the brief, the architecture and the estimate. Approving it moves the project to {afterDiscovery}.</>
                : gate.mode === 'human' ? <>Read the brief, the architecture and the estimate, then approve. Approving it moves the project to {afterDiscovery}. To reject the pass, open <Link to={`/p/${pid}/approvals`}>Approvals</Link>.</>
                : <>The lead agent is deciding on the pass in <Link to={`/p/${pid}/approvals`}>Approvals</Link>.</>}</div>
            </section>}
          </div>
        </div>
      </Guard>
      {backAsk && <NoteDialog title="Send Discovery back to fix" ok="Send back" required text="Both roles get your note, update their documents and run the challenge again. Nothing is signed." onCancel={() => setBackAsk(false)} onOk={doBack} />}
      {signAsk && <Confirm title="Sign the brief, architecture and estimate?" ok="Raise the pass" text={`This raises the phase approval. ${override ? `It is an override: ${override}. ` : ''}${failing.length ? `${failing.length} check${failing.length > 1 ? 's are' : ' is'} failing — ${failing.map((f) => `${f.id.replace(/_/g, ' ')}${f.detail ? `: ${f.detail}` : ''}`).join('; ')}. ` : ''}You approve it on this page.`} onCancel={() => setSignAsk(false)} onOk={doSign} />}
    </>
  )
}

