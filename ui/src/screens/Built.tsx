import { useEffect, useState, type ReactNode } from 'react'
import { Link, Navigate, useNavigate, useParams } from 'react-router-dom'
import { api, type BuiltLine, type BuiltPage } from '../api'
import { useAsync } from '../hooks'
import { Icon } from '../lib/avatar'
import { useStore } from '../store'
import { ErrorBox, Loading, PageHead, useAction } from '../ui'
import './built.css'

const QUESTIONS = 'Questions for you'
const SOURCE = { reader: 'read from the code', person: 'your words' }
const WORD: Record<string, string> = { reading: 'Reading', waiting: 'Waiting', not_read: 'Not read', failed: 'Failed' }
const STEPS = ['Read', 'What’s built', 'Where next', 'Milestone', 'Build']
const POLL_MS = 2000

/** "What's built" of an attached folder before its signature: a person corrects lines, answers the questions, asks for
 * areas that were not read and signs. While the project is read nothing is corrected or signed, as the runs that join
 * and check the page may replace lines. A text that is typed and not saved holds the signature back. */
export default function Built() {
  const { aid } = useParams()
  const navigate = useNavigate()
  const { refresh } = useStore()
  const q = useAsync(() => api.built(aid!), [aid])
  const run = useAction()
  const [where, setWhere] = useState('')  // the box whose action failed: the error shows where the person pressed
  const [editing, setEditing] = useState<string[]>([])
  const [drafts, setDrafts] = useState<Record<string, string>>({})  // typed and not saved, by line id
  const d = q.data
  const running = d?.reading.state === 'running'
  const reload = q.reload

  useEffect(() => {
    if (!running) return
    const t = setInterval(() => { reload(); refresh() }, POLL_MS)
    return () => clearInterval(t)
  }, [running, reload, refresh])

  if (q.loading && !d) return <><PageHead title="What’s built" /><Loading /></>
  if (!d) return <><PageHead title="What’s built" /><ErrorBox error={q.error} action={<Link to={`/attach/${aid}`}>Back to your project</Link>} /></>
  if (d.signed) return <Navigate to={`/p/${aid}`} replace />

  const all = [...d.page.flatMap((g) => g.lines), ...d.areas.flatMap((a) => a.lines)]
  const unsaved = all.some((l) => l.id in drafts)
  const act = (box: string, fn: () => Promise<unknown>) => {
    setWhere(box)
    return run.run(async () => { await fn(); reload(); refresh() })
  }
  const drop = (id: string) => setDrafts((x) => { const { [id]: _, ...rest } = x; return rest })
  const type = (id: string, value: string, saved: string) => value === saved ? drop(id) : setDrafts((x) => ({ ...x, [id]: value }))
  const failed = (box: string) => run.error && where === box && (
    <div className="errbox" role="alert">
      <div>{run.error}<div><button className="btn btn-line btn-sm" onClick={() => { run.clear(); reload() }}>Load the page again</button></div></div>
    </div>
  )

  const line = (box: string, l: BuiltLine) => {
    if (!editing.includes(box) || running) {
      return <li key={l.id}>
        <span>{l.text}</span><small>{SOURCE[l.by]}</small>
        {l.was && !l.question && <small className="built-was">Before: {l.was}</small>}
      </li>
    }
    return <li key={l.id}>
      <textarea aria-label={`Line: ${l.text}`} rows={3} maxLength={500} value={drafts[l.id] ?? l.text} disabled={run.busy}
        onChange={(e) => type(l.id, e.target.value, l.text)} />
      {l.id in drafts && <div className="built-acts">
        <button className="btn btn-go btn-sm" disabled={run.busy || !drafts[l.id].trim()}
          onClick={() => act(box, async () => { await api.correctBuilt(aid!, l.id, drafts[l.id]); drop(l.id) })}>Save</button>
        <button className="btn btn-line btn-sm" disabled={run.busy} onClick={() => drop(l.id)}>Discard</button>
      </div>}
    </li>
  }

  // "Done" waits for Save or Discard: closed, the box would hide the text that holds the signature back
  const correct = (box: string, lines: BuiltLine[]) => !running && (
    <button className="btn btn-line btn-sm" aria-pressed={editing.includes(box)}
      disabled={editing.includes(box) && lines.some((l) => l.id in drafts)}
      onClick={() => setEditing((x) => x.includes(box) ? x.filter((n) => n !== box) : [...x, box])}>
      {editing.includes(box) ? 'Done' : 'Correct'}</button>
  )

  const section = (name: string) => {
    const lines = d.page.find((g) => g.section === name)?.lines ?? []
    if (lines.length === 0) return null
    return <Box name={name} button={correct(name, lines)}>
      <ul className="built-lines">{lines.map((l) => line(name, l))}</ul>
      {failed(name)}
    </Box>
  }

  const questions = d.page.find((g) => g.section === QUESTIONS)?.lines ?? []
  const answer = (l: BuiltLine, text: string) => act(QUESTIONS, async () => { await api.answerBuilt(aid!, l.id, text); drop(l.id) })
  const inAreas = 'Areas of the code'
  const unread = d.areas.filter((a) => (a.state === 'not_read' || a.state === 'failed') && a.files > 0)
  const count = (areas: BuiltPage['areas']) => areas.reduce((n, a) => n + a.files, 0)
  const empty = all.length === 0

  return (
    <>
      <PageHead title="What’s built" sub="First version: correct what is wrong, then sign" />
      <ol className="built-steps">
        {STEPS.map((s, i) => <li key={s} className={i === 0 ? 'ok' : i === 1 ? 'on' : ''} aria-current={i === 1 ? 'step' : undefined}>{s}</li>)}
      </ol>
      {q.error && <ErrorBox error={q.error} />}
      {running && <div className="built-running">
        <p role="status">Your project is being read. You can correct, answer and sign when that is done.</p>
        <button className="btn btn-line btn-sm" disabled={run.busy} onClick={() => act('running', () => api.stopReading(aid!))}>
          Stop and use what is read</button>
        {failed('running')}
      </div>}

      <div className="built">
        <div className="built-col">
          {section('What it is')}
          {section('What works today')}
          {section('Parts')}
          {section('Run and test')}
          {d.areas.length > 0 && <Box name={inAreas} button={d.areas.some((a) => a.lines.length > 0) && correct(inAreas, d.areas.flatMap((a) => a.lines))}>
            {d.areas.map((a) => (
              <details key={a.name} open={editing.includes(inAreas) || undefined}>
                <summary><b>{a.name}</b><small>{a.state === 'read' ? `Opened ${a.opened} of ${a.files} files` : WORD[a.state] ?? a.state}</small></summary>
                <ul className="built-lines">{a.lines.map((l) => line(inAreas, l))}</ul>
              </details>
            ))}
            {failed(inAreas)}
          </Box>}
        </div>

        <div className="built-col">
          {questions.length > 0 && <Box name={QUESTIONS} kind="built-questions">
            <ul className="built-lines">
              {questions.map((l) => {
                const question = l.question ?? l.text
                const off = run.busy || running
                return <li key={l.id}>
                  <b>{question}</b>
                  {l.answer && <span>Your answer: {l.answer}</span>}
                  <div className="built-acts">
                    {['Yes', 'No', 'I do not know'].map((a) =>
                      <button key={a} className="btn btn-line btn-sm" disabled={off} aria-pressed={l.answer === a} onClick={() => answer(l, a)}>{a}</button>)}
                  </div>
                  <div className="built-own">
                    <input type="text" aria-label={`Your own answer to: ${question}`} placeholder="Or write your answer" maxLength={200}
                      value={drafts[l.id] ?? ''} disabled={off} onChange={(e) => type(l.id, e.target.value, '')} />
                    <button className="btn btn-line btn-sm" disabled={off || !drafts[l.id]?.trim()} onClick={() => answer(l, drafts[l.id])}>Answer</button>
                  </div>
                </li>
              })}
            </ul>
            {failed(QUESTIONS)}
          </Box>}

          <div className="built-rest">
            {section('Weak spots')}
            {unread.length > 0 && <Box name="Not read">
              <p><b>{count(unread)} of {count(d.areas)} files</b> of the code were not read: {unread.map((a) => a.name).join(', ')}.</p>
              {d.reading.on && <>
                <p>Cost so far: ${d.reading.spent_usd.toFixed(2)}, estimated at API prices. A press starts no new reader after $10 more.</p>
                <div className="built-acts">
                  {unread.map((a) => <button key={a.name} className="btn btn-line btn-sm" disabled={run.busy || running}
                    onClick={() => act('Not read', () => api.readBuiltToo(aid!, [a.name]))}>Read {a.name} too</button>)}
                </div>
              </>}
              {failed('Not read')}
            </Box>}
          </div>

          <section className="built-box built-sign" aria-label="Sign the first version">
            <h2>Sign the first version</h2>
            <p>All agents work from it. Signing adds a .moshpit folder to your project and commits it; your code stays as
              it is. If the project has no git name yet, moshpit sets one for it.</p>
            {unsaved && <p className="built-hold">Save or discard your change before you sign.</p>}
            {empty && <p className="built-hold">Nothing was read, so there is nothing to sign.</p>}
            {failed('sign')}
            <button className="btn btn-go" disabled={run.busy || running || unsaved || empty}
              onClick={() => { setWhere('sign'); run.run(async () => {
                await api.signBuilt(aid!, d.version)
                refresh()
                navigate(`/p/${aid}`)
              }) }}><Icon name="check" />Sign it</button>
          </section>
        </div>
      </div>
    </>
  )
}

function Box({ name, button, kind, children }: { name: string; button?: ReactNode; kind?: string; children: ReactNode }) {
  return (
    <section className={`built-box ${kind ?? ''}`} aria-label={name}>
      <div className="built-head"><h2>{name}</h2>{button}</div>
      {children}
    </section>
  )
}
