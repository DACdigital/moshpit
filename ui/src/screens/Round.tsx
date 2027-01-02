import { useState } from 'react'
import { Link, Navigate } from 'react-router-dom'
import { api, errText, type Approval, type Round as RoundData } from '../api'
import { useAsync } from '../hooks'
import { ChangesDialog, sendsBack } from '../lib/sendBack'
import { useProject } from '../Shell'
import { Confirm, Diff, ErrorBox, Guard, PageHead, screenPath, useAction } from '../ui'
import { hasQuestions, isOpenQuestion, QuestionListRow, QuestionRow } from './Questions'

const STEPS = ['Questions', 'You sign', 'Design', 'Plan', 'Build']
const AT = { questions: 0, sign: 1, design: 2, plan: 3, closed: 4 }

/** The old and the new text of a section, line by line: kept lines, removed ones and added ones. */
function lineDiff(was: string, now: string): string {
  const a = was ? was.split('\n') : []
  const b = now ? now.split('\n') : []
  const same = Array.from({ length: a.length + 1 }, () => new Array<number>(b.length + 1).fill(0))
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) same[i][j] = a[i] === b[j] ? same[i + 1][j + 1] + 1 : Math.max(same[i + 1][j], same[i][j + 1])
  }
  const out: string[] = []
  let i = 0
  let j = 0
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) { out.push(`  ${a[i]}`); i++; j++ }
    else if (i < a.length && (j >= b.length || same[i + 1][j] >= same[i][j + 1])) out.push(`- ${a[i++]}`)
    else out.push(`+ ${b[j++]}`)
  }
  return out.join('\n')
}

/** The round of one milestone: what was asked for, then the step that is on. */
export default function Round() {
  const { pid, detail, tick } = useProject()
  const q = useAsync(() => (pid ? api.round(pid) : Promise.resolve({ round: null })), [pid], tick)
  const asked = useAsync(() => (pid ? api.approvals(pid, 'open', false) : Promise.resolve({ items: [] as Approval[] })), [pid], tick)
  const act = useAction()
  const [dropping, setDropping] = useState(false)
  const [sendingBack, setSendingBack] = useState(false)
  const [failed, setFailed] = useState<string | undefined>()
  if (!pid) return <Navigate to="/" replace />
  const r = q.data?.round
  const run = async (call: () => Promise<unknown>) => {
    setFailed(undefined)
    await act.run(call)
    q.reload()
    asked.reload()
  }
  const writers = new Set(detail?.agents.filter((a) => a.role_id === 'analyst' || a.role_id === 'architect').map((a) => a.id))
  const questions = (asked.data?.items ?? []).filter((a) => isOpenQuestion(a) && writers.has(a.agent_id ?? ''))
  const answered = (err?: string) => { setFailed(err); q.reload(); asked.reload() }
  return (
    <div className="round">
      <PageHead title={r ? `${r.mid} ${r.name}` : 'Milestone'} sub="Short Discovery, only about this change" />
      <Guard loading={q.loading && !q.data} error={q.data ? null : q.error} what="the milestone">
        {!r ? <p>No milestone is being prepared. <Link to={screenPath(pid, 'roadmap')}>Open the roadmap</Link></p> : (
          <div className="stack">
            <ol className="steps">{STEPS.map((s, i) => <li key={s} className={i < AT[r.status] ? 'done' : i === AT[r.status] ? 'on' : ''} aria-current={i === AT[r.status] ? 'step' : undefined}>{s}</li>)}</ol>
            {act.error && <ErrorBox error={act.error} />}
            {failed && <ErrorBox error={failed} />}
            {r.stopped && (
              <section className="card" aria-label="Stopped">
                <h2>The {r.stopped} stopped</h2>
                {r.why && <p>Reason: {r.why}.</p>}
                <p>Nothing goes on until it starts again.</p>
                <button className="btn btn-go" disabled={act.busy} onClick={() => run(() => api.retryRound(pid))}>Start it again</button>
              </section>
            )}
            {r.working && <p className="muted" role="status">The {r.working} is at work.</p>}
            {r.status === 'questions' && questions.length > 0 && (
              <p className="waiting">
                Waiting for you: {questions.length} {questions.length === 1 ? 'question' : 'questions'}. {r.meanwhile ? `The crew goes on with ${r.meanwhile} meanwhile, and the` : 'The'} signed brief stays as it is until you sign the change.
              </p>
            )}
            <div className={r.status === 'questions' || r.status === 'sign' ? 'cols' : 'stack'}>
              <div className="stack">
                <section className="card" aria-label="What you asked for">
                  <h2>What you asked for</h2>
                  <p>{r.goal}</p>
                  <div className="row wrap">{r.features.map((f, i) => <span key={i} className="pill">{f}</span>)}</div>
                </section>
                {r.status === 'questions' && (
                  <section className="card" aria-label="What the analyst already knows">
                    <h2>What the analyst already knows</h2>
                    <ul>
                      <li>The signed brief</li>
                      {r.built.map((b) => <li key={b}>Built: {b}</li>)}
                    </ul>
                  </section>
                )}
                {r.status === 'sign' && r.card && <Delivers r={r} />}
              </div>
              <div className="stack">
                {r.status === 'questions' && (
                  <>
                    {questions.map((a) => (hasQuestions(a)
                      ? <QuestionListRow key={a.id} a={a} d={detail} pid={pid} onDone={answered} />
                      : <QuestionRow key={a.id} a={a} d={detail} pid={pid} onDone={answered} />))}
                    <div className="row"><button className="btn btn-line" disabled={act.busy} onClick={() => setDropping(true)}>Drop this round</button></div>
                  </>
                )}
                {r.status === 'sign' && (r.card
                  ? <Sign pid={pid} r={r} card={r.card} busy={act.busy} sign={(id) => run(() => api.decide(pid, id, 'approve'))} back={() => setSendingBack(true)} />
                  : <p role="status">The signature is being written.</p>)}
                {r.status === 'design' && <p>The change is signed. <Link to={screenPath(pid, 'design')}>Its screens are designed on the Design page.</Link></p>}
                {r.status === 'plan' && <p>The change is signed. {r.mid} is planned next.</p>}
                {r.status === 'closed' && <p>{r.mid} is in the plan. <Link to={screenPath(pid, 'roadmap')}>Open the roadmap</Link></p>}
              </div>
            </div>
          </div>
        )}
      </Guard>
      {dropping && <Confirm title="Drop this round?" text={`The crew stops working on ${r?.mid}, and ${r?.mid} stays on the roadmap for later. Nothing of the brief changes. Questions already asked stay open until you answer or reject them.`} ok="Drop it" danger onCancel={() => setDropping(false)} onOk={() => { setDropping(false); run(() => api.dropRound(pid)) }} />}
      {sendingBack && r?.card && <ChangesDialog text={sendsBack({ gate: 'proposal', payload: { milestone_round: true } } as unknown as Approval, detail?.autonomy)} onCancel={() => setSendingBack(false)}
        onOk={(n) => { setSendingBack(false); run(() => api.decide(pid, r.card!.id, 'reject', n).catch((e) => { setFailed(errText(e)) })) }} />}
    </div>
  )
}

function Delivers({ r }: { r: RoundData }) {
  return (
    <>
      <section className="card" aria-label={`What ${r.mid} delivers`}>
        <h2>What {r.mid} delivers</h2>
        <p style={{ whiteSpace: 'pre-wrap' }}>{r.delivers}</p>
      </section>
      <section className="card" aria-label="After you sign">
        <h2>After you sign</h2>
        <ul>
          {r.screens && <li><b>Screens change:</b> the designer changes them. You approve them.</li>}
          <li><b>Then the plan of {r.mid}.</b> The rest of the plan stays as it is.</li>
        </ul>
      </section>
    </>
  )
}

function Sign({ pid, r, card, busy, sign, back }: { pid: string; r: RoundData; card: NonNullable<RoundData['card']>; busy: boolean; sign: (id: string) => void; back: () => void }) {
  const n = r.changes.length
  const sections = n === 1 ? 'this section' : `these ${n} sections`
  return (
    <>
      <section className="card" aria-label="What changes">
        <h2>What changes in the brief and the architecture</h2>
        <p className="muted">{n} of {r.sections} sections. The others stay word for word.</p>
        {r.changes.map((c) => (
          <div key={c.section}>
            <h3>{c.title} <span className="pill">{c.doc}</span></h3>
            <Diff text={lineDiff(c.was, c.text)} />
          </div>
        ))}
      </section>
      {card.mode === 'lead'
        ? <p>The lead decides this one. <Link to={screenPath(pid, 'approvals')}>See Approvals</Link></p>
        : (
          <section className="card hi sign" aria-label="Sign this change">
            <h2>Sign this change</h2>
            <p>{n ? `Your signature writes ${sections}` : 'Your signature changes no text'} and starts the {r.screens ? 'design' : 'plan'}. Until then nothing has changed.</p>
            <div className="row wrap">
              <button className="btn btn-line" disabled={busy} onClick={back}>Ask for changes</button>
              <button className="btn btn-go" disabled={busy} onClick={() => sign(card.id)}>Sign it</button>
            </div>
          </section>
        )}
    </>
  )
}
