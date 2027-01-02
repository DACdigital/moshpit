import { useState } from 'react'
import { Navigate } from 'react-router-dom'
import { api, type Approval, type Decision, type ProjectDetail } from '../api'
import { waitLine } from '../lib/waits'
import { AgentWords, Choices, Options, reading } from '../lib/question'
import { ChangesDialog, sendsBack } from '../lib/sendBack'
import { Avatar, Icon, RoleTag, specFor, stateOf } from '../lib/avatar'
import { useAsync } from '../hooks'
import { useProject } from '../Shell'
import { reasonLine } from './Pass'
import { Empty, ErrorBox, Guard, NoteDialog, PageHead, Time, useAction } from '../ui'
import { ChatCard } from './ChatCard'

const KIND: Record<string, string> = { change: 'Change', add: 'Add', cut: 'Cut', pivot: 'Pivot' }

/** The label for an "Answered by" line, "<who>, <time>". No name there: nobody is named. */
function decidedBy(by?: string) {
  const who = by?.includes(',') ? by.split(',')[0].trim() : ''
  return who === 'human' ? 'Decided by you' : who ? `Decided by ${who}` : 'Decided'
}

function Who({ a, d }: { a: Approval; d: ProjectDetail | null }) {
  const agent = d?.agents.find((x) => x.id === a.agent_id)
  const role = d?.roles.find((r) => r.id === (agent?.role_id || a.payload?.role))
  if (!agent) return null
  return (
    <>
      <Avatar spec={specFor(role, agent)} size={28} state={stateOf(agent.status, agent.started_at, agent.step)} />
      <span>{agent.stage_name}</span>
      {role && <RoleTag role={role} />}
    </>
  )
}

/** A step after the decision failed. From the approval itself, so it shows after a reload and to another person. */
function Warning({ a }: { a: Approval }) {
  return a.status === 'open' || !a.decision_warning ? null : <div className="note warn-note" role="alert">{a.decision_warning}</div>
}

function QuestionCard({ a, d, pid, onDone }: { a: Approval; d: ProjectDetail | null; pid: string; onDone: () => void }) {
  const p = a.payload || {}
  const r = reading(a) // the version written for this person, or the agent's own fields
  const open = a.status === 'open'
  const blocking = !!p.blocking
  const waits = waitLine(a, d)
  const act = useAction()
  const [sent, setSent] = useState(false) // a decided card takes no second call while the list reloads
  const busy = act.busy || sent
  const [answer, setAnswer] = useState('')
  const [dlg, setDlg] = useState(false)
  const go = async (fn: () => Promise<unknown>) => { await act.run(async () => { await fn(); setSent(true) }); onDone() }
  return (
    <article className={`pass ${open ? '' : 'done'} ${blocking && open ? 'g-pyro' : 'g-mic'}`} aria-label={`Question: ${r.question || a.title}`}>
      <div className="strip"><span className="hole" /><Icon name={blocking && open ? 'hourglass' : 'mic'} /><span className="vt">{blocking && open ? 'Blocking' : 'Question'}</span><span className="hole" /></div>
      <div className="body">
        <div className="top2"><Who a={a} d={d} /><span className="age"><Time ts={open ? a.created_at : a.decided_at} /></span></div>
        {waits && <p className="detail" style={blocking ? { color: 'var(--danger)', fontWeight: 700, margin: '6px 0 0' } : undefined}>{waits}</p>}
        <div className="t">{r.question || a.title}</div>
        {open && p.human_reason && <p className="detail">Needs you because: {String(p.human_reason)}</p>}
        {r.why && <p className="detail">Why it matters: {r.why}</p>}
        {!r.plain && p.context && <p className="detail">{String(p.context)}</p>}
        {r.plain && <AgentWords a={a} />}
        {!r.plain && r.rec && (
          <p className="detail">Agent suggests: <b>{r.rec}</b>{open && <> <button className="btn btn-no btn-sm" onClick={() => setAnswer(r.rec)}>Use this</button></>}</p>
        )}
        {!open && (
          <div className="row wrap">
            <span className={`verdict ${a.status}`}><Icon name={a.status === 'rejected' || a.status === 'expired' ? 'x' : a.status === 'withdrawn' ? 'undo' : 'check'} />{a.status}</span>
            <span className="detail" style={{ margin: 0, whiteSpace: 'pre-line' }}>
              by {a.decider_kind === 'human' ? 'you' : a.decider_kind || 'moshpit'}
              {reasonLine(a)}
            </span>
          </div>
        )}
        <Warning a={a} />
        {open && (
          <>
            <div className="stack" style={{ marginBottom: 8 }}>
              {r.items.length > 0 && <Options a={a} answer={answer} onPick={setAnswer} />}
              <textarea value={answer} onChange={(e) => setAnswer(e.target.value)} placeholder="Your answer" rows={2} aria-label="Your answer" style={{ background: 'var(--card-2)', color: 'var(--card-text)' }} />
            </div>
            <div className="acts">
              <button className="btn btn-go" disabled={busy || !answer.trim()} onClick={() => go(() => api.decide(pid, a.id, 'answer', undefined, answer.trim()))}><Icon name="send" />Answer</button>
              <button className="btn btn-no" disabled={busy} onClick={() => setDlg(true)}><Icon name="x" />Reject</button>
            </div>
          </>
        )}
        {act.error && <ErrorBox error={act.error} />}
      </div>
      {dlg && <NoteDialog title="Reject this question" text="The agent gets your note. Say why it does not need an answer." ok="Reject" required onCancel={() => setDlg(false)} onOk={(n) => { setDlg(false); go(() => api.decide(pid, a.id, 'reject', n)) }} />}
    </article>
  )
}

function Changes({ v }: { v: unknown }) {
  if (!v || (Array.isArray(v) && !v.length)) return null
  const items = Array.isArray(v) ? v : [v]
  const txt = (x: unknown) => (typeof x === 'string' ? x : JSON.stringify(x))
  return <ul className="detail" style={{ margin: '0 0 8px', paddingLeft: 18 }}>{items.map((x, i) => <li key={i}>{txt(x)}</li>)}</ul>
}

function ProposalCard({ a, d, pid, onDone, applied }: { a: Approval; d: ProjectDetail | null; pid: string; onDone: () => void; applied?: boolean }) {
  const p = a.payload || {}
  const open = a.status === 'open'
  const r = reading(a)
  const back = sendsBack(a, d?.autonomy)  // a milestone round goes back to be written again
  const act = useAction()
  const [sent, setSent] = useState(false) // as in QuestionCard: a decided card takes no second call while the list reloads
  const busy = act.busy || sent
  const [dlg, setDlg] = useState<null | 'approve' | 'reject'>(null)
  const go = async (fn: () => Promise<unknown>) => { await act.run(async () => { await fn(); setSent(true) }); onDone() }
  const eff: [string, string, unknown][] = [['Goal', 'target', p.effect_goal], ['Cost', 'coins', p.effect_cost], ['Risk', 'flame', p.effect_risk]]
  return (
    <article className={`pass ${open ? '' : 'done'} g-pass`} aria-label={`Proposal: ${p.title || a.title}`}>
      <div className="strip"><span className="hole" /><Icon name="scroll" /><span className="vt">Proposal</span><span className="hole" /></div>
      <div className="body">
        <div className="top2">
          <Who a={a} d={d} />
          <span className="rl" style={{ ['--c' as string]: 'var(--cyan)' }}>{KIND[p.kind] || p.kind || 'Change'}</span>
          {p.confidence ? <span className="rl" style={{ ['--c' as string]: 'var(--amber)' }}>{String(p.confidence)} confidence</span> : null}
          <span className="age"><Time ts={open ? a.created_at : a.decided_at} /></span>
        </div>
        <div className="t">{String(p.title || a.title)}</div>
        {p.why && <p className="detail">{String(p.why)}</p>}
        <div style={{ display: 'grid', gridTemplateColumns: 'auto 1fr', gap: '4px 12px', margin: '0 0 8px', fontSize: 13 }}>
          {eff.map(([k, ic, v]) => (
            <div key={k} style={{ display: 'contents' }}>
              <span className="plain" style={{ color: 'var(--card-text-2)', display: 'flex', alignItems: 'center', gap: 6 }}><Icon name={ic} />{k}</span>
              <span>{v ? String(v) : 'Not given'}</span>
            </div>
          ))}
        </div>
        <Changes v={p.changes} />
        {r.plain && <><p className="detail"><b>{r.question}</b></p><p className="detail">Why it matters: {r.why}</p><Choices a={a} /></>}
        {open && p.human_reason && <p className="detail">Needs you because: {String(p.human_reason)}{a.decision_note ? `. ${a.decision_note}` : ''}</p>}
        {open && a.mode === 'lead' && <p className="detail">The lead agent is deciding. You can still decide it yourself.</p>}
        {!open && (
          <div className="row wrap">
            <span className={`verdict ${a.status}`}><Icon name={a.status === 'rejected' || a.status === 'expired' ? 'x' : a.status === 'withdrawn' ? 'undo' : 'check'} />{a.status}</span>
            {a.status === 'approved' && applied !== undefined && <span className="rl" style={{ ['--c' as string]: applied ? 'var(--acid)' : 'var(--amber)' }}>{applied ? 'Applied' : 'Not applied yet'}</span>}
            <span className="detail" style={{ margin: 0 }}>decided by {a.decider_kind === 'human' ? 'you' : a.decider_kind === 'lead' ? 'the lead agent' : a.decider_kind || 'moshpit'}{a.decision_note ? `. Why: ${a.decision_note}` : ''}</span>
          </div>
        )}
        <Warning a={a} />
        {open && (
          <div className="acts">
            <button className="btn btn-go" disabled={busy} onClick={() => setDlg('approve')}><Icon name="check" />Approve</button>
            <button className="btn btn-no" disabled={busy} onClick={() => setDlg('reject')}><Icon name={back ? 'pen' : 'x'} />{back ? 'Ask for changes' : 'Reject'}</button>
          </div>
        )}
        {act.error && <ErrorBox error={act.error} />}
      </div>
      {dlg === 'approve' && <NoteDialog title="Approve this proposal" text="Add a note if you want. It goes in the record." ok="Approve" onCancel={() => setDlg(null)} onOk={(n) => { setDlg(null); go(() => api.decide(pid, a.id, 'approve', n || undefined)) }} />}
      {dlg === 'reject' && back && <ChangesDialog text={back} onCancel={() => setDlg(null)} onOk={(n) => { setDlg(null); go(() => api.decide(pid, a.id, 'reject', n)) }} />}
      {dlg === 'reject' && !back && <NoteDialog title="Reject this proposal" text="Say why. The advisor reads your note." ok="Reject" required onCancel={() => setDlg(null)} onOk={(n) => { setDlg(null); go(() => api.decide(pid, a.id, 'reject', n)) }} />}
    </article>
  )
}

function DecisionRow({ x, pid, onDone }: { x: Decision; pid: string; onDone: () => void }) {
  const act = useAction()
  const [edit, setEdit] = useState(false)
  const [answer, setAnswer] = useState('')
  const [note, setNote] = useState('')
  const replaced = !!x.replaced_by
  const save = async () => { const r = await act.run(() => api.overrideDecision(pid, x.id, answer.trim(), note.trim())); if (r !== undefined) { setEdit(false); setAnswer(''); setNote(''); onDone() } }
  return (
    <div className="card" style={replaced ? { opacity: .7 } : undefined}>
      <div className="row wrap">
        <span className="rl" style={{ ['--c' as string]: 'var(--gold)' }}>{x.id}</span>
        <span className="rl" style={{ ['--c' as string]: x.lead ? 'var(--violet)' : 'var(--acid)' }}>{x.lead ? 'Decided by the lead' : decidedBy(x.by)}</span>
        {replaced && <span className="plain">Replaced by {x.replaced_by}</span>}
        {x.replaces && <span className="plain">Replaces {x.replaces}</span>}
        <span className="grow" />
        {x.replan && <span className="plain">Replan running for {x.replan}</span>}
        {!replaced && !edit && !x.replan && <button className="btn btn-line btn-sm" onClick={() => setEdit(true)}><Icon name="shuffle" />Override</button>}
      </div>
      <div style={{ fontWeight: 700, margin: '8px 0 4px' }}>{x.question}</div>
      <div><span className="plain">Answer</span> {x.answer}</div>
      {x.context && <p style={{ color: 'var(--text-2)', fontSize: 13, margin: '4px 0 0' }}>{x.context}</p>}
      {x.note && <p style={{ color: 'var(--text-2)', fontSize: 13, margin: '4px 0 0' }}>Note: {x.note}</p>}
      {x.followup && <p style={{ color: 'var(--text-2)', fontSize: 13, margin: '4px 0 0' }}>{x.followup}</p>}
      {edit && (
        <div className="stack" style={{ marginTop: 10 }}>
          <div className="field" style={{ marginBottom: 0 }}><label htmlFor={`ov-${x.id}`}>New answer</label><textarea id={`ov-${x.id}`} rows={2} value={answer} onChange={(e) => setAnswer(e.target.value)} /></div>
          <div className="field" style={{ marginBottom: 0 }}><label htmlFor={`ovn-${x.id}`}>Why (optional)</label><input id={`ovn-${x.id}`} value={note} onChange={(e) => setNote(e.target.value)} /></div>
          <div className="row">
            <button className="btn btn-go btn-sm" disabled={act.busy || !answer.trim()} onClick={save}><Icon name="check" />Replace answer</button>
            <button className="btn btn-line btn-sm" onClick={() => setEdit(false)}>Cancel</button>
          </div>
          <span className="plain">The old answer stays in the file, marked as replaced.</span>
        </div>
      )}
      {act.error && <ErrorBox error={act.error} />}
    </div>
  )
}

export default function Inbox() {
  const { pid, detail, tick } = useProject()
  const q = useAsync(() => api.inbox(pid!), [pid], tick)
  const adv = useAsync(() => api.advisor(pid!), [pid], tick)
  if (!pid) return <Navigate to="/" replace />
  const data = q.data
  const isOpen = (a: Approval) => a.status === 'open'
  const qs = data?.questions ?? []
  const blocking = qs.filter((a) => isOpen(a) && a.payload?.blocking)
  const otherQ = qs.filter((a) => isOpen(a) && !a.payload?.blocking)
  const props = (data?.proposals ?? []).filter(isOpen)
  const doneAll = [...qs, ...(data?.proposals ?? [])].filter((a) => !isOpen(a))
  const applied = (id: string) => adv.data?.proposals.find((x) => x.id === id)?.applied
  const decisions = data?.decisions ?? []
  const proposal = (a: Approval) => a.card
    ? <ChatCard key={a.id} card={a.card} pid={pid} warning={<Warning a={a} />} onDone={q.reload} />
    : <ProposalCard key={a.id} a={a} d={detail} pid={pid} onDone={q.reload} applied={applied(a.id)} />
  const stack = (items: Approval[], isQ: boolean) => (
    <div className="stack">{items.map((a) => isQ
      ? <QuestionCard key={a.id} a={a} d={detail} pid={pid} onDone={q.reload} />
      : proposal(a))}</div>
  )
  return (
    <>
      <PageHead title="PO inbox" sub="Setlist questions"><span className="plain">Product owner questions and proposals</span></PageHead>
      <Guard loading={q.loading} error={q.error} what="the inbox">
        <h2 className="sec">Blocking <small>{blocking.length}</small></h2>
        {blocking.length === 0
          ? <div className="note">No agent is waiting on you. A blocking question pauses the agent's task until you answer.</div>
          : stack(blocking, true)}
        <h2 className="sec">Questions <small>{otherQ.length}</small></h2>
        {otherQ.length === 0
          ? <Empty icon="mic" title="No open questions">When an agent has a business question that does not stop its work, it lands here.</Empty>
          : stack(otherQ, true)}
        <h2 className="sec">Proposals <small>{props.length}</small></h2>
        {props.length === 0
          ? <div className="note">No open proposals. The advisor sends one when the plan should change.</div>
          : stack(props, false)}
        <h2 className="sec">Decisions <small>{decisions.length}</small></h2>
        {decisions.length === 0
          ? <div className="note">Answers you give are written down here as D-1, D-2 and so on. You can replace an answer later.</div>
          : <div className="stack">{decisions.map((x) => <DecisionRow key={x.id} x={x} pid={pid} onDone={q.reload} />)}</div>}
        <details style={{ marginTop: 8 }} open={doneAll.some((a) => a.decision_warning) || undefined}>
          <summary style={{ cursor: "pointer" }}><h2 className="sec" style={{ display: "inline-flex", margin: "24px 0 10px" }}>Decided <small>{doneAll.length}</small></h2></summary>
          {doneAll.length === 0
            ? <div className="note">Decided questions and proposals show here.</div>
            : <div className="stack">{doneAll.map((a) => a.gate === 'proposal'
                ? proposal(a)
                : <QuestionCard key={a.id} a={a} d={detail} pid={pid} onDone={q.reload} />)}</div>}
        </details>
      </Guard>
    </>
  )
}
