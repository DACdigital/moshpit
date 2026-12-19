import { useState } from 'react'
import { Navigate } from 'react-router-dom'
import { api, type Approval, type ProjectDetail } from '../api'
import { Avatar, Icon, RoleTag, specFor, stateOf } from '../lib/avatar'
import { useAsync } from '../hooks'
import { useProject } from '../Shell'
import { Empty, ErrorBox, Guard, NoteDialog, PageHead, ago, useAction } from '../ui'

/** An agent question that waits for the human: a stuck gate with a question text, decided by a person. */
export function isOpenQuestion(a: Approval): boolean {
  return a.gate === 'stuck' && a.status === 'open' && a.mode === 'human' && !!a.payload?.question
}

function Who({ a, d }: { a: Approval; d: ProjectDetail | null }) {
  const agent = d?.agents.find((x) => x.id === a.agent_id)
  const role = d?.roles.find((r) => r.id === (agent?.role_id || a.payload?.asked_by))
  if (!agent) return a.payload?.asked_by ? <span>{String(a.payload.asked_by)}</span> : null
  return (
    <>
      <Avatar spec={specFor(role, agent)} size={28} state={stateOf(agent.status, agent.started_at, agent.step)} />
      <span>{agent.stage_name}</span>
      {role && <RoleTag role={role} />}
    </>
  )
}

function QuestionRow({ a, d, pid, onDone }: { a: Approval; d: ProjectDetail | null; pid: string; onDone: () => void }) {
  const p = a.payload || {}
  const suggested = String(p.suggested_answer ?? p.recommendation ?? '')
  const opts: string[] = Array.isArray(p.options) ? p.options.map(String) : []
  const label = p.number ? `Q-${p.number}` : 'Question'
  const act = useAction()
  const [answer, setAnswer] = useState('')
  const [dlg, setDlg] = useState(false)
  const go = async (fn: () => Promise<unknown>) => { if (await act.run(fn) !== undefined) onDone() }
  return (
    <article className="pass g-mic" aria-label={`${label}: ${p.question}`}>
      <div className="strip"><span className="hole" /><Icon name="mic" /><span className="vt">{label}</span><span className="hole" /></div>
      <div className="body">
        <div className="top2"><Who a={a} d={d} /><span className="age">{ago(a.created_at)}</span></div>
        <div className="t">{p.number ? <span className="plain">{label} </span> : null}{String(p.question)}</div>
        {p.why && <p className="detail">Why it matters: {String(p.why)}</p>}
        {suggested && <p className="detail">Suggested answer: <b>{suggested}</b></p>}
        {opts.length > 0 && (
          <div className="row wrap">{opts.map((o) => <button key={o} className={`btn btn-sm ${answer === o ? 'btn-go' : 'btn-no'}`} aria-pressed={answer === o} onClick={() => setAnswer(o)}>{o}</button>)}</div>
        )}
        <div className="stack" style={{ marginBottom: 8 }}>
          <textarea value={answer} onChange={(e) => setAnswer(e.target.value)} placeholder="Your answer" rows={2} aria-label={`Your answer to ${label}`} style={{ background: 'var(--card-2)', color: 'var(--card-text)' }} />
        </div>
        <div className="acts">
          <button className="btn btn-go" disabled={act.busy || !answer.trim()} onClick={() => go(() => api.decide(pid, a.id, 'answer', undefined, answer.trim()))}><Icon name="send" />Answer</button>
          {suggested && <button className="btn btn-no" disabled={act.busy} onClick={() => setAnswer(suggested)}>Use suggested</button>}
          <button className="btn btn-no" disabled={act.busy} onClick={() => setDlg(true)}><Icon name="x" />Reject</button>
        </div>
        {act.error && <ErrorBox error={act.error} />}
      </div>
      {dlg && <NoteDialog title="Reject this question" text="The agent gets your note and goes on with its suggested answer." ok="Reject" required onCancel={() => setDlg(false)} onOk={(n) => { setDlg(false); go(() => api.decide(pid, a.id, 'reject', n)) }} />}
    </article>
  )
}

export default function Questions() {
  const { pid, detail, tick } = useProject()
  const q = useAsync(() => api.approvals(pid!, 'open', false), [pid], tick)
  if (!pid) return <Navigate to="/" replace />
  const items = (q.data?.items ?? []).filter(isOpenQuestion).sort((x, y) => (Number(x.payload?.number) || 1e9) - (Number(y.payload?.number) || 1e9))
  return (
    <>
      <PageHead title="Open questions" sub="Your answers"><span className="plain">{items.length} waiting for you</span></PageHead>
      <Guard loading={q.loading} error={q.error} what="the open questions">
        {items.length === 0
          ? <Empty icon="mic" title="No open questions">When an agent needs an answer from you, it shows up here, one box per question. Answered questions leave the list.</Empty>
          : <div className="stack">{items.map((a) => <QuestionRow key={a.id} a={a} d={detail} pid={pid} onDone={q.reload} />)}</div>}
      </Guard>
    </>
  )
}
