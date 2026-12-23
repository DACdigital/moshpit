import { useState } from 'react'
import { Navigate } from 'react-router-dom'
import { api, errText, type Approval, type ProjectDetail } from '../api'
import { Avatar, Icon, RoleTag, specFor, stateOf } from '../lib/avatar'
import { useAsync } from '../hooks'
import { useProject } from '../Shell'
import { Empty, ErrorBox, Guard, NoteDialog, PageHead, Time, useAction } from '../ui'

/** True when the approval carries a non-empty questions list (the AskUserQuestion shape): `questions` is an array
 *  of `{ text, multi, options }`. An empty array is no questions, the same as the server reads it. */
function hasQuestions(a: Approval): boolean {
  return Array.isArray(a.payload?.questions) && a.payload.questions.length > 0
}

/** An agent question that waits for the human: a stuck gate with a question text or a questions list, decided by
 *  a person. Both shapes are answered in this one screen, so no other screen lists them. */
export function isOpenQuestion(a: Approval): boolean {
  return a.gate === 'stuck' && a.status === 'open' && a.mode === 'human' && (!!a.payload?.question || hasQuestions(a))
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

/** `onDone` runs after every Answer or Reject, whether it worked or not, so a card decided elsewhere leaves the list.
 *  `failed` is the error text of a refused call. */
function QuestionRow({ a, d, pid, onDone }: { a: Approval; d: ProjectDetail | null; pid: string; onDone: (failed?: string) => void }) {
  const p = a.payload || {}
  const suggested = String(p.suggested_answer ?? p.recommendation ?? '')
  const opts: string[] = Array.isArray(p.options) ? p.options.map(String) : []
  const label = p.number ? `Q-${p.number}` : 'Question'
  const act = useAction()
  const [answer, setAnswer] = useState('')
  const [dlg, setDlg] = useState(false)
  const go = async (fn: () => Promise<unknown>) => {
    const out: { err?: string } = {}
    await act.run(async () => { try { return await fn() } catch (e) { out.err = errText(e); throw e } })
    onDone(out.err)
  }
  return (
    <article className="pass g-mic" aria-label={`${label}: ${p.question}`}>
      <div className="strip"><span className="hole" /><Icon name="mic" /><span className="vt">{label}</span><span className="hole" /></div>
      <div className="body" style={{ overflowWrap: 'anywhere' }}>
        <div className="top2"><Who a={a} d={d} /><span className="age"><Time ts={a.created_at} /></span></div>
        <div className="t">{p.number ? <span className="plain">{label} </span> : null}{String(p.question)}</div>
        {p.human_reason && <p className="detail">Needs you because: {String(p.human_reason)}</p>}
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
      </div>
      {dlg && <NoteDialog title="Reject this question" text="The agent gets your note and goes on with its suggested answer." ok="Reject" required onCancel={() => setDlg(false)} onOk={(n) => { setDlg(false); go(() => api.decide(pid, a.id, 'reject', n)) }} />}
    </article>
  )
}

/** One approval that carries a questions list: every question with its options and one answer box each. Answer
 *  sends one dict of question text to answer through the existing decide call; the server records one decision
 *  per question, so the agent gets both. A question without options is answered by typing. */
function QuestionListRow({ a, d, pid, onDone }: { a: Approval; d: ProjectDetail | null; pid: string; onDone: (failed?: string) => void }) {
  const p = a.payload || {}
  const qs: { text: string; options: string[] }[] = (p.questions as any[]) // the list shape is decided by hasQuestions, above
    .map((q: any) => ({ text: String(q?.question || q?.text || ''), options: Array.isArray(q?.options) ? q.options.map(String) : [] }))
    .filter((q) => q.text)
  const act = useAction()
  const [answers, setAnswers] = useState<string[]>(() => qs.map(() => ''))
  const [dlg, setDlg] = useState(false)
  const go = async (fn: () => Promise<unknown>) => {
    const out: { err?: string } = {}
    await act.run(async () => { try { return await fn() } catch (e) { out.err = errText(e); throw e } })
    onDone(out.err)
  }
  const ready = qs.length > 0 && qs.every((_, i) => (answers[i] ?? '').trim() !== '')
  const setAt = (i: number, v: string) => setAnswers((prev) => prev.map((x, j) => (j === i ? v : x)))
  const answerMap = Object.fromEntries(qs.map((q, i) => [q.text, (answers[i] ?? '').trim()]))
  return (
    <article className="pass g-mic" aria-label={qs.length ? `Questions: ${qs.map((q) => q.text).join('; ')}` : 'Questions'}>
      <div className="strip"><span className="hole" /><Icon name="mic" /><span className="vt">Questions</span><span className="hole" /></div>
      <div className="body" style={{ overflowWrap: 'anywhere' }}>
        <div className="top2"><Who a={a} d={d} /><span className="age"><Time ts={a.created_at} /></span></div>
        {p.human_reason && <p className="detail">Needs you because: {String(p.human_reason)}</p>}
        {qs.map((q, i) => (
          <div key={`${i}:${q.text}`} className="stack" style={{ marginBottom: 10 }}>
            <div className="t">{q.text}</div>
            {q.options.length > 0 && (
              <div className="row wrap">{q.options.map((o) => <button key={o} className={`btn btn-sm ${answers[i] === o ? 'btn-go' : 'btn-no'}`} aria-pressed={answers[i] === o} onClick={() => setAt(i, o)}>{o}</button>)}</div>
            )}
            <textarea value={answers[i] ?? ''} onChange={(e) => setAt(i, e.target.value)} placeholder="Your answer" rows={2} aria-label={`Your answer to question ${i + 1}`} style={{ background: 'var(--card-2)', color: 'var(--card-text)' }} />
          </div>
        ))}
        <div className="acts">
          <button className="btn btn-go" disabled={act.busy || !ready} onClick={() => go(() => api.decide(pid, a.id, 'answer', undefined, answerMap))}><Icon name="send" />Answer</button>
          <button className="btn btn-no" disabled={act.busy} onClick={() => setDlg(true)}><Icon name="x" />Reject</button>
        </div>
      </div>
      {dlg && <NoteDialog title="Reject this question" text="The agent gets your note and goes on with its suggested answer." ok="Reject" required onCancel={() => setDlg(false)} onOk={(n) => { setDlg(false); go(() => api.decide(pid, a.id, 'reject', n)) }} />}
    </article>
  )
}

export default function Questions() {
  const { pid, detail, tick } = useProject()
  const q = useAsync(() => api.approvals(pid!, 'open', false), [pid], tick)
  const [failed, setFailed] = useState<string | null>(null)
  if (!pid) return <Navigate to="/" replace />
  // Always reload: a question decided in another tab leaves the list, and the refusal stays on the screen.
  const done = (err?: string) => { setFailed(err ? `${err.replace(/[.\s]+$/, '')}. The list is refreshed.` : null); q.reload() }
  const items = (q.data?.items ?? []).filter(isOpenQuestion).sort((x, y) => (Number(x.payload?.number) || 1e9) - (Number(y.payload?.number) || 1e9))
  return (
    <>
      <PageHead title="Open questions" sub="Your answers"><span className="plain">{items.length} waiting for you · {q.data?.crew_answered ?? 0} answered by the crew</span></PageHead>
      <Guard loading={q.loading} error={q.error} what="the open questions">
        {failed && <ErrorBox error={failed} />}
        {items.length === 0
          ? <Empty icon="mic" title="No open questions">When an agent needs an answer from you, it shows up here, one box per question. Answered questions leave the list.</Empty>
          : <div className="stack">{items.map((a) => (hasQuestions(a) // the questions list answers in one card, the single question as before
              ? <QuestionListRow key={a.id} a={a} d={detail} pid={pid} onDone={done} />
              : <QuestionRow key={a.id} a={a} d={detail} pid={pid} onDone={done} />))}</div>}
      </Guard>
    </>
  )
}
