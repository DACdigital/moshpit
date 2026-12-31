import { useEffect, useState } from 'react'
import { Link, Navigate, useParams, useSearchParams } from 'react-router-dom'
import { api, type Mvp, type Review, type ReviewFigures, type ReviewItem, type ReviewListed, type ReviewPeriod, type ReviewProposal, type ReviewSection } from '../api'
import { useAsync } from '../hooks'
import { useProject } from '../Shell'
import { Diff, Empty, ErrorBox, Guard, PageHead, Time, useAction } from '../ui'

const PERIODS: [ReviewPeriod, string][] = [['7d', 'Last 7 days'], ['30d', 'Last 30 days'], ['since', 'Since the last review'], ['all', 'All time']]
const periodName = (p: ReviewPeriod) => PERIODS.find(([v]) => v === p)?.[1] ?? p
const STATE = { running: 'Being written', done: 'Done', too_few: 'Too few done tasks: nothing was written', failed: 'Failed' }
const KIND = { role_text: 'Add to the role text', agent_text: 'Add to the extra instructions', model: 'Change the model', task_mix: 'Change the mix of tasks', none: 'No change' }
const GATE = { waiting: 'waiting at gate', applied: 'applied by gate', refused: 'refused at gate', undone: 'undone, gate' }
export const WRITER = 'appraiser'

type Name = (subject: string) => string | null
const pct = (v: number) => `${Math.round(v * 100)}%`
const NUMBERS: [keyof ReviewFigures, string, (v: number) => string][] = [
  ['tasks_done', 'Done', String], ['first_pass', 'First pass', pct], ['review_rounds', 'Review rounds', (v) => v.toFixed(1)],
  ['test_fail_rate', 'Test fails', pct], ['stuck', 'Stuck', String],
  ['merge_fails', 'Merge fails', String], ['stopped', 'Stopped', String],
]

const mvpText = (m: Mvp, name: Name): string | null => ('none' in m ? `No MVP: ${m.none}` : name(m.agent) ? `MVP: ${name(m.agent)}` : null)

function Evidence({ ids, review }: { ids: string[]; review: Review }) {
  return (
    <ul aria-label="Evidence">
      {ids.map((id) => {
        const e = review.evidence.find((x) => x.id === id)
        return <li key={id}>{e ? <Link to={e.link}>{e.text}</Link> : id}</li>
      })}
    </ul>
  )
}

interface Where { pid: string; rid: string; section: ReviewSection; item: number; reload: () => void }

const modelName = (m: string): string => {
  const [, endpoint, model] = /^local:([^/]+)\/(.+)$/.exec(m) ?? []
  return endpoint ? `${model} (local, on ${endpoint})` : m
}

/** The person's change of a proposed text. For a text of an agent or a role it shows the difference to the one in use. */
function Change({ p, pid, text, setText }: { p: ReviewProposal; pid: string; text: string; setText: (t: string) => void }) {
  const { detail } = useProject()
  const [diff, setDiff] = useState<string | null>(null)
  const act = useAction()
  const kind = p.kind === 'role_text' ? 'role' : p.kind === 'agent_text' ? 'agent' : null
  const show = () => act.run(async () => {
    const id = kind === 'agent' ? p.agent : detail!.agents.find((a) => a.id === p.agent)!.role_id
    const now = (await api.prompt(pid, kind!, id)).text ?? ''
    setDiff((await api.previewPrompt(pid, kind!, id, `${now}\n${text}`)).diff)
  })
  useEffect(() => { if (kind) show() }, []) // eslint-disable-line react-hooks/exhaustive-deps -- the proposed text, once
  return (
    <>
      <textarea aria-label={kind ? 'Text to add' : p.kind === 'model' ? 'New model' : 'Decision'} rows={p.kind === 'model' ? 1 : 4} value={text} readOnly={act.busy}
        onChange={(e) => { setText(e.target.value); setDiff(null) }} />
      {diff !== null && (diff ? <Diff text={diff} /> : <p>No difference to the current text.</p>)}
      {kind && diff === null && <button type="button" className="btn btn-line" disabled={act.busy} onClick={show}>Show the difference</button>}
      {act.error ? <ErrorBox error={act.error} what="No difference to show." /> : null}
    </>
  )
}

/** `said`: the text of the problem above it, so a reason that repeats it is shown once. */
function Proposal({ p, where, name, said }: { p: ReviewProposal; where: Where; name: Name; said?: string }) {
  const { pid, rid, section, item, reload } = where
  const [text, setText] = useState<string | null>(null) // not null while the person changes it
  const [sent, setSent] = useState(false) // decided: the buttons stay off until the review is read again
  const act = useAction()
  const who = name(p.agent)
  const { detail } = useProject()
  const old = detail?.agents.find((a) => a.id === p.agent)?.model
  const off = act.busy || sent || !who // the proposal names nobody yet (the detail has not loaded): the buttons wait
  // a refusal reads the review again: it says how the proposal stands now
  const decide = (action: 'accept' | 'reject') => act.run(async () => {
    try {
      await api.decideProposal(pid, rid, section, item, action === 'accept' && text !== null ? { action, text } : { action })
      setSent(true)
      setText(null)
    } finally { reload() }
  })
  return (
    <>
      <p><b>{p.kind === 'none' ? KIND.none : `Proposal${who ? ` for ${who}` : ''}: ${KIND[p.kind]}`}</b></p>
      {p.kind === 'model'
        ? <p>{p.state === 'open' && old ? `Model: ${modelName(old)} -> ${modelName(text ?? p.text ?? '')}` : `Proposed model: ${modelName(p.text ?? '')}`}</p>
        : p.text && <pre>{p.text}</pre>}
      {p.reason !== said && <p>{p.reason}</p>}
      {p.state !== 'open' && ( // while it is open, the buttons say so
        <p className="sub">
          {p.state === 'accepted' && p.kind === 'task_mix' ? 'accepted, recorded for the planner'
            : p.state === 'accepted' && p.kind === 'model' ? 'accepted, the model is changed' : p.state}
          {p.gate && p.approval_id && <>, <Link to={`/p/${pid}/approvals`}>{GATE[p.gate]} {p.approval_id}</Link></>}
        </p>
      )}
      {p.kind !== 'none' && p.state === 'open' && (
        <>
          {text !== null && <Change p={p} pid={pid} text={text} setText={setText} />}
          <div className="row">
            <button type="button" className="btn btn-go" disabled={off} onClick={() => decide('accept')}>Accept</button>
            {text === null
              ? <button type="button" className="btn btn-line" disabled={off} onClick={() => setText(p.text ?? '')}>Change</button>
              : <button type="button" className="btn btn-line" disabled={off} onClick={() => setText(null)}>Cancel</button>}
            <button type="button" className="btn btn-line" disabled={off} onClick={() => decide('reject')}>Reject</button>
          </div>
        </>
      )}
      {act.error ? <ErrorBox error={act.error} what="Nothing was decided." /> : null}
    </>
  )
}

function Item({ item, review, where, name }: { item: ReviewItem; review: Review; where: Where; name: Name }) {
  const who = name(item.agent)
  return (
    <div className="card">
      <h3>{item.title}</h3>
      {/* a no-break space holds the line open until the name arrives, so the arriving name does not push what is below it down */}
      <p className="sub">{who ?? '\u00A0'}</p>
      <p>{item.text ?? item.why}</p>
      <Evidence ids={item.evidence} review={review} />
      {item.proposal && <Proposal p={item.proposal} where={where} name={name} said={item.text ?? item.why} />}
    </div>
  )
}

function One({ pid, rid, name }: { pid: string; rid: string; name: Name }) {
  const { tick, detail, detailError } = useProject()
  const q = useAsync(() => api.review(pid, rid), [pid, rid], tick)
  const d = q.data
  const r = d?.report
  const asked = d?.numbers.now.questions
  const who = d ? name(d.subject) : null
  // the line waits for the project's detail to name the agent: the `name` closure would keep a left agent's id
  const changeLines = (d?.last_change ?? []).map((ch) => {
    const named = detail?.agents.find((a) => a.id === ch.agent)?.stage_name
    const [, label, fmt] = NUMBERS.find(([k]) => k === ch.target)!
    const shown = (v: number | null) => (v === null ? 'n/a' : fmt(v))
    const tail = ch.early ? ' Too early to say.' : ` ${label}: ${shown(ch.before)} before, ${shown(ch.after)} after.`
    return named ? <p className="sub" key={ch.agent}>{`Last change for ${named}: ${KIND[ch.kind]}.${tail}`}</p> : null
  })
  const items = (section: ReviewSection, empty: string) => (r![section].length
    ? r![section].map((i, n) => <Item key={n} item={i} review={d!} where={{ pid, rid, section, item: n, reload: q.reload }} name={name} />)
    : <p>{empty}</p>)
  const figure = (now: ReviewFigures, before: ReviewFigures | undefined, key: keyof ReviewFigures, fmt: (v: number) => string) => {
    const text = (v: number | null | undefined) => (v === null || v === undefined ? 'n/a' : fmt(v))
    return d!.numbers.before ? `${text(now[key])} (${text(before?.[key])})` : text(now[key])
  }
  return (
    <>
      <PageHead title="Review" sub={d ? (who ? `${who}, ${periodName(d.period)}` : periodName(d.period)) : undefined}>
        <Link to={`/p/${pid}/reviews`}>All reviews</Link>
      </PageHead>
      {detailError ? <ErrorBox error={detailError} what="Could not load the project." /> : null}
      <Guard loading={q.loading} error={q.error} what="the review">
        {d && (
          <div className="reviews">
            {!r && <div className="note">{STATE[d.state]}</div>}
            {r && (
              <>
                <p>{r.summary}</p>
                {changeLines.some(Boolean) && (
                  <>
                    <h2>Did the last change help?</h2>
                    <div className="changes">{changeLines}</div>
                  </>
                )}
                {r.mvp && (
                  <>
                    <h2>Most valuable agent</h2>
                    <div className="card">
                      {/* as above: the heading's line is held open until the name arrives */}
                      <h3>{mvpText(r.mvp, name) ?? '\u00A0'}</h3>
                      {'reasons' in r.mvp && r.mvp.reasons.map((x, n) => <div key={n}><p>{x.text}</p><Evidence ids={x.evidence} review={d} /></div>)}
                    </div>
                  </>
                )}
                <h2>What was great</h2>
                {items('great', 'Nothing stood out.')}
                <h2>Problems</h2>
                {items('problems', 'No problem found.')}
              </>
            )}
            <h2>Numbers</h2>
            {asked && <p>Questions to a person: {asked.to_person}, the project waited {Math.floor(asked.waited_seconds / 60)} min</p>}
            {d.numbers.before && <p className="sub">In brackets: the period before.</p>}
            <div className="box">
              <table className="t" aria-label="Numbers">
                <thead><tr><th>Agent</th>{NUMBERS.map(([k, label]) => <th key={k} className="num">{label}</th>)}</tr></thead>
                <tbody>
                  {Object.entries(d.numbers.now.agents).sort(([a], [b]) => Number(b === d.subject) - Number(a === d.subject)).map(([aid, f]) => (
                    <tr key={aid}>
                      <td>{name(aid) && <><b>{name(aid)}</b>{aid === d.subject && ' (reviewed)'}</>}</td>
                      {NUMBERS.map(([k, , fmt]) => <td key={k} className="num">{figure(f, d.numbers.before?.agents[aid], k, fmt)}</td>)}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </Guard>
    </>
  )
}

function Listed({ pid, v, name }: { pid: string; v: ReviewListed; name: Name }) {
  const who = v.subject === 'crew' ? 'Whole crew' : name(v.subject)
  const mvp = v.mvp && mvpText(v.mvp, name)
  return (
    <li className="card">
      <p><Link to={`/p/${pid}/reviews/${v.id}`}>{who && <><b>{who}</b>, </>}{periodName(v.period)}</Link> <Time ts={v.created_at} /></p>
      {v.state !== 'done' && <p>{STATE[v.state]}</p>}
      {v.summary && <p>{v.summary}</p>}
      {mvp && <p>{mvp}</p>}
      {v.state === 'done' && <p className="sub">{v.open} open, {v.accepted} accepted, {v.rejected} rejected</p>}
    </li>
  )
}

export default function Reviews() {
  const { pid, detail, detailError, tick } = useProject()
  const { rv } = useParams()
  const [search] = useSearchParams()
  const [subject, setSubject] = useState(search.get('agent') ?? 'crew')
  const [period, setPeriod] = useState<ReviewPeriod>('7d')
  const q = useAsync(() => api.reviews(pid!), [pid, rv], tick)
  const act = useAction()
  useEffect(act.clear, [rv]) // eslint-disable-line react-hooks/exhaustive-deps -- a refusal is about the moment it was given
  if (!pid) return <Navigate to="/" replace />
  const agents = detail?.agents.filter((a) => a.role_id !== WRITER) ?? []
  // a link can name what cannot be picked: the writer, or an agent that left. What the box shows is what is sent.
  const who = agents.some((a) => a.id === subject) ? subject : 'crew'
  // An agent's name comes with the project's detail: until that is there, no name at all — never the id. A detail
  // that is there but does not list the agent keeps its id: the agent has left, and the id is all that is known.
  const name: Name = (s) => (s === 'crew' ? 'the whole crew' : detail ? detail.agents.find((a) => a.id === s)?.stage_name ?? s : null)
  if (rv) return <One pid={pid} rid={rv} name={name} />
  const running = q.data?.items.find((v) => v.state === 'running')
  const suggestions = q.data?.suggestions ?? []
  const whose = running ? name(running.subject) : null
  // a refused start reads the list again: somebody else's review may be the reason
  const start = () => act.run(async () => { try { await api.startReview(pid, who, period) } finally { q.reload() } })
  return (
    <>
      <PageHead title="Reviews" sub="How the crew did" />
      <div className="reviews">
        <div className="card">
          <div className="row">
            <label className="row" style={{ gap: 8 }}>
              <span className="sub">Who</span>
              <select value={who} onChange={(e) => setSubject(e.target.value)} aria-label="Who" style={{ width: 'auto' }}>
                <option value="crew">Whole crew</option>
                {agents.map((a) => <option key={a.id} value={a.id}>{a.stage_name}</option>)}
              </select>
            </label>
            <label className="row" style={{ gap: 8 }}>
              <span className="sub">Period</span>
              <select value={period} onChange={(e) => setPeriod(e.target.value as ReviewPeriod)} aria-label="Period" style={{ width: 'auto' }}>
                {PERIODS.map(([v, text]) => <option key={v} value={v}>{text}</option>)}
              </select>
            </label>
            <button type="button" className="btn btn-go" disabled={!!running || act.busy || !q.data || !detail} onClick={start}>
              {!running ? 'Start review' : whose ? `A review is running: ${whose}` : 'A review is running'}
            </button>
          </div>
          {running && (
            <p>Writing the review{whose && ` of ${whose}`}{running.run_id && <>. <Link to={`/p/${pid}/runs/${running.run_id}`}>Watch the run</Link></>}</p>
          )}
          {detailError ? <ErrorBox error={detailError} what="Could not load the project." /> : null}
          {act.error ? <ErrorBox error={act.error} what="The review did not start." /> : null}
          {suggestions.slice(0, 3).map((s) => {
            const named = name(s.agent)  // no line until the project's detail is there: never an id
            return named ? (
              <p className="sub" key={s.agent}>
                <button type="button" onClick={() => setSubject(s.agent)}>{named}</button>
                : {s.count} finished tasks{s.since_last ? ' since the last review' : ', not reviewed yet'}. Time for a review.
              </p>
            ) : null
          })}
          {detail && suggestions.length > 3 && <p className="sub">and {suggestions.length - 3} more</p>}
        </div>
        <Guard loading={q.loading} error={q.error} what="the reviews">
          {q.data?.items.length === 0 && <Empty icon="activity" title="No review yet">A review you start shows here.</Empty>}
          <ul aria-label="Reviews">{q.data?.items.map((v) => <Listed key={v.id} pid={pid} v={v} name={name} />)}</ul>
        </Guard>
      </div>
    </>
  )
}
