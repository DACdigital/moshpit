import { useEffect, useState } from 'react'
import { Link, Navigate, useParams, useSearchParams } from 'react-router-dom'
import { api, type Mvp, type Review, type ReviewFigures, type ReviewItem, type ReviewListed, type ReviewPeriod } from '../api'
import { useAsync } from '../hooks'
import { useProject } from '../Shell'
import { Empty, ErrorBox, Guard, PageHead, Time, useAction } from '../ui'

const PERIODS: [ReviewPeriod, string][] = [['7d', 'Last 7 days'], ['30d', 'Last 30 days'], ['since', 'Since the last review'], ['all', 'All time']]
const periodName = (p: ReviewPeriod) => PERIODS.find(([v]) => v === p)?.[1] ?? p
const STATE = { running: 'Being written', done: 'Done', too_few: 'Too few done tasks: nothing was written', failed: 'Failed' }
const KIND = { role_text: 'Add to the role text', agent_text: 'Add to the extra instructions', model: 'Change the model', task_mix: 'Change the mix of tasks', none: 'No change' }
const GATE = { waiting: 'waiting at gate', applied: 'applied by gate', refused: 'refused at gate', undone: 'undone, gate' }
export const WRITER = 'appraiser'

type Name = (subject: string) => string
const pct = (v: number) => `${Math.round(v * 100)}%`
const NUMBERS: [keyof ReviewFigures, string, (v: number) => string][] = [
  ['tasks_done', 'Done', String], ['first_pass', 'First pass', pct], ['review_rounds', 'Review rounds', (v) => v.toFixed(1)],
  ['test_fail_rate', 'Test fails', pct], ['stuck', 'Stuck', String],
]

const mvpText = (m: Mvp, name: Name) => ('none' in m ? `No MVP: ${m.none}` : `MVP: ${name(m.agent)}`)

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

function Item({ item, review, pid, name }: { item: ReviewItem; review: Review; pid: string; name: Name }) {
  const p = item.proposal
  return (
    <div className="card">
      <h3>{item.title}</h3>
      <p className="sub">{name(item.agent)}</p>
      <p>{item.text ?? item.why}</p>
      <Evidence ids={item.evidence} review={review} />
      {p && (
        <>
          <p><b>{p.kind === 'none' ? KIND.none : `Proposal for ${name(p.agent)}: ${KIND[p.kind]}`}</b></p>
          {p.text && <pre>{p.text}</pre>}
          <p>{p.reason}</p>
          {p.kind !== 'none' && (
            <p className="sub">
              {p.state}
              {p.gate && p.approval_id && <>, <Link to={`/p/${pid}/approvals`}>{GATE[p.gate]} {p.approval_id}</Link></>}
            </p>
          )}
        </>
      )}
    </div>
  )
}

function One({ pid, rid, name }: { pid: string; rid: string; name: Name }) {
  const { tick } = useProject()
  const q = useAsync(() => api.review(pid, rid), [pid, rid], tick)
  const d = q.data
  const r = d?.report
  const items = (list: ReviewItem[], empty: string) => (list.length ? list.map((i, n) => <Item key={n} item={i} review={d!} pid={pid} name={name} />) : <p>{empty}</p>)
  const figure = (now: ReviewFigures, before: ReviewFigures | undefined, key: keyof ReviewFigures, fmt: (v: number) => string) => {
    const text = (v: number | null | undefined) => (v === null || v === undefined ? 'n/a' : fmt(v))
    return d!.numbers.before ? `${text(now[key])} (${text(before?.[key])})` : text(now[key])
  }
  return (
    <>
      <PageHead title="Review" sub={d ? `${name(d.subject)}, ${periodName(d.period)}` : undefined}>
        <Link to={`/p/${pid}/reviews`}>All reviews</Link>
      </PageHead>
      <Guard loading={q.loading} error={q.error} what="the review">
        {d && (
          <div className="reviews">
            {!r && <div className="note">{STATE[d.state]}</div>}
            {r && (
              <>
                <p>{r.summary}</p>
                {r.mvp && (
                  <>
                    <h2>Most valuable agent</h2>
                    <div className="card">
                      <h3>{mvpText(r.mvp, name)}</h3>
                      {'reasons' in r.mvp && r.mvp.reasons.map((x, n) => <div key={n}><p>{x.text}</p><Evidence ids={x.evidence} review={d} /></div>)}
                    </div>
                  </>
                )}
                <h2>What was great</h2>
                {items(r.great, 'Nothing stood out.')}
                <h2>Problems</h2>
                {items(r.problems, 'No problem found.')}
              </>
            )}
            <h2>Numbers</h2>
            {d.numbers.before && <p className="sub">In brackets: the period before.</p>}
            <div className="box">
              <table className="t" aria-label="Numbers">
                <thead><tr><th>Agent</th>{NUMBERS.map(([k, label]) => <th key={k} className="num">{label}</th>)}</tr></thead>
                <tbody>
                  {Object.entries(d.numbers.now.agents).sort(([a], [b]) => Number(b === d.subject) - Number(a === d.subject)).map(([aid, f]) => (
                    <tr key={aid}>
                      <td><b>{name(aid)}</b>{aid === d.subject && ' (reviewed)'}</td>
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
  return (
    <li className="card">
      <p><Link to={`/p/${pid}/reviews/${v.id}`}><b>{v.subject === 'crew' ? 'Whole crew' : name(v.subject)}</b>, {periodName(v.period)}</Link> <Time ts={v.created_at} /></p>
      {v.state !== 'done' && <p>{STATE[v.state]}</p>}
      {v.summary && <p>{v.summary}</p>}
      {v.mvp && <p>{mvpText(v.mvp, name)}</p>}
      {v.state === 'done' && <p className="sub">{v.open} open, {v.accepted} accepted, {v.rejected} rejected</p>}
    </li>
  )
}

export default function Reviews() {
  const { pid, detail, tick } = useProject()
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
  const name: Name = (s) => (s === 'crew' ? 'the whole crew' : detail?.agents.find((a) => a.id === s)?.stage_name ?? s)
  if (rv) return <One pid={pid} rid={rv} name={name} />
  const running = q.data?.items.find((v) => v.state === 'running')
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
              {running ? `A review is running: ${name(running.subject)}` : 'Start review'}
            </button>
          </div>
          {running && (
            <p>Writing the review of {name(running.subject)}{running.run_id && <>. <Link to={`/p/${pid}/runs/${running.run_id}`}>Watch the run</Link></>}</p>
          )}
          {act.error ? <ErrorBox error={act.error} what="The review did not start." /> : null}
        </div>
        <Guard loading={q.loading} error={q.error} what="the reviews">
          {q.data?.items.length === 0 && <Empty icon="activity" title="No review yet">A review you start shows here.</Empty>}
          <ul aria-label="Reviews">{q.data?.items.map((v) => <Listed key={v.id} pid={pid} v={v} name={name} />)}</ul>
        </Guard>
      </div>
    </>
  )
}
