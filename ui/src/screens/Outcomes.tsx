import { Link, Navigate, useParams, useSearchParams } from 'react-router-dom'
import { api, type AcceptanceItem, type BrowserStep, type ScenarioView, type TaskEvidence, type TaskPictures } from '../api'
import { useAsync, type Async } from '../hooks'
import { Icon } from '../lib/avatar'
import { useProject } from '../Shell'
import { Empty, Guard, PageHead, Time, useAction } from '../ui'
import { TaskTime } from './TaskTime'
import { WaiveAcceptance } from '../lib/waive'

/** Outcomes, not code. Each roadmap item's acceptance scenarios with pass or fail and the evidence
 * (screenshot, video, trace). The same page works as the demo for the customer. Built for a phone first. */
export default function Outcomes() {
  const { pid, tick } = useProject()
  const { item } = useParams()
  const [sp] = useSearchParams()
  const task = sp.get('task')
  if (!pid) return <Navigate to="/" replace />
  if (task) return <TaskOutcome pid={pid} tid={task} tick={tick} />
  if (item) return <ItemOutcome pid={pid} item={item} tick={tick} />
  return <AllItems pid={pid} tick={tick} />
}

function AllItems({ pid, tick }: { pid: string; tick: number }) {
  const q = useAsync(() => api.acceptance(pid), [pid], tick)
  const items = q.data?.items ?? []
  return (
    <>
      <PageHead title="Outcomes" sub="What works, shown, not told" />
      <Guard loading={q.loading} error={q.error} what="outcomes">
        {q.data && !q.data.enabled && <div className="note">Acceptance scenarios are off for this project (acceptance: false).</div>}
        {items.length === 0
          ? (q.data && !q.data.enabled ? null
            : <Empty icon="play" title="No scenarios yet">When a spec is approved, the PO agent writes scenarios for it. You approve them, the test agent turns them into tests, and every build shows its result here.</Empty>)
          : <div className="stack">{items.map((it) => (
            <Link key={it.item_id} to={`/p/${pid}/outcomes/${encodeURIComponent(it.item_id)}`} className="card outcome-row">
              <span className="t">{it.item_id}</span>
              <Totals it={it} />
              <span className="detail">{it.warning?.replace(" Press Try again.", "") || statusText(it)}</span>
            </Link>
          ))}</div>}
      </Guard>
    </>
  )
}

function ItemOutcome({ pid, item, tick }: { pid: string; item: string; tick: number }) {
  const q = useAsync(() => api.acceptanceItem(pid, item), [pid, item], tick)
  return (
    <>
      <PageHead title={`Outcome ${item}`} sub="Scenarios and evidence"><Link to={`/p/${pid}/outcomes`} className="btn btn-line btn-sm"><Icon name="list" />All items</Link></PageHead>
      <Guard loading={q.loading} error={q.error} what="the scenarios">{q.data && <ItemBody pid={pid} it={q.data} />}</Guard>
    </>
  )
}

function TaskOutcome({ pid, tid, tick }: { pid: string; tid: string; tick: number }) {
  const q = useAsync(() => api.acceptanceTask(pid, tid), [pid, tid], tick)
  const pics = useAsync(() => api.taskPictures(pid, tid), [pid, tid], tick)
  const d = q.data
  return (
    <>
      <PageHead title={`Outcome of ${tid}`} sub={d?.task.title ?? ''}><Link to={`/p/${pid}/outcomes`} className="btn btn-line btn-sm"><Icon name="list" />All items</Link></PageHead>
      <TaskTime pid={pid} tid={tid} tick={tick} />
      <Guard loading={q.loading} error={q.error} what="the task outcome">
        {d && (
          <>
            {d.done_summary && <div className="card"><div className="t">What changed</div><p className="detail">{d.done_summary}</p></div>}
            <MoshpitPictures pid={pid} tid={tid} r={pics.data} />
            {d.evidence && <EvidenceCard e={d.evidence} pics={pics} />}
            <ItemBody pid={pid} it={d} />
          </>
        )}
      </Guard>
    </>
  )
}

function EvidenceCard({ e, pics }: { e: TaskEvidence; pics: Async<TaskPictures | null> }) {
  return (
    <section className="card" aria-label="What the builder ran">
      <div className="t">What the builder ran</div>
      <p className="detail">The builder's own report, compared with the run log. moshpit does not check that a scenario tests the goal.</p>
      {e.error && <p className="note warn-note">{e.error}</p>}
      {e.summary && <p className="detail ran-summary">{e.summary}</p>}
      {e.no_runtime_change !== undefined && <p className="detail">No runtime change: {e.no_runtime_change}</p>}
      {(e.scenarios ?? []).map((s, i) => (
        <article key={i} className="ran">
          <p><b>{s.title || s.command}</b> <span className="detail">says: {s.result || 'no result'}</span></p>
          {s.marks.map((m) => <span key={m} className="verdict open">{m}</span>)}
          {s.note && !s.marks.some((m) => m.includes(s.note)) && <p className="detail">Note: {s.note}</p>}
          {s.command && <pre>{s.command}</pre>}
          {s.output && <pre>{s.output}</pre>}
        </article>
      ))}
      {e.browser_mark && <p className="note warn-note">{e.browser_mark}</p>}
      {e.browser && <BrowserSteps steps={e.browser} left={e.browser_left_out} />}
      {/* "yet": the line stands only when no section shows pictures of its own, and not while that fetch is still running */}
      {e.no_pictures && !pics.loading && !pics.data && <p className="detail">No pictures yet.</p>}
    </section>
  )
}

const FOLD_STEPS = 8

/** The builder's browser calls as the run log holds them. What was typed into a field is not in it. */
function BrowserSteps({ steps, left = 0 }: { steps: BrowserStep[]; left?: number }) {
  const failed = steps.filter((s) => s.call === 'failed').length
  const title = <span className="detail">Browser steps: {steps.length + left}</span>
  const list = (
    <>
      <p className="detail">The builder's own browser, in order. These can be older than the last change.</p>
      {left > 0 && <p className="detail">{left} earlier steps are not shown.</p>}
      <ol className="bsteps">
        {steps.map((s, i) => (
          <li key={i}>
            <span className="rl">{s.action}</span>
            <span>
              {[s.path, s.target, s.size].filter(Boolean).map((v, j) => <span key={j} className="mono">{v} </span>)}
              {s.action === 'fill' && <span className="detail">text not kept </span>}
              {s.call !== 'worked' && <span className={`verdict ${s.call === 'failed' ? 'rejected' : 'open'}`}>{s.call}</span>}
            </span>
          </li>
        ))}
      </ol>
    </>
  )
  if (steps.length + left <= FOLD_STEPS) return <>{title}{list}</>
  return (
    <details className="scn">
      <summary>{title}{failed > 0 && <span className="verdict rejected">{failed} failed{left > 0 && ' of those shown'}</span>}</summary>
      {list}
    </details>
  )
}

/** The path of the address a page ended on: the record stores the full address, the reader wants the path, the query
 * holds what was typed in and the hash is the app's own routing, so it shows when there is one. A value that is no
 * address shows as it is, as text. */
function reachedPath(address: string): string {
  try {
    const u = new URL(address)
    return u.pathname + u.hash
  } catch {
    return address
  }
}

/** The path of a value, asked for or ended on: the query holds what was typed in and the hash is the app's own
 * routing, so the page and the address it ended on agree when their paths agree. */
function pathOf(value: string): string {
  try {
    return new URL(value, "http://app").pathname
  } catch {
    return value
  }
}

/** moshpit's own pictures of the commit, from the record of the latest result. No record, no section. */
function MoshpitPictures({ pid, tid, r }: { pid: string; tid: string; r: TaskPictures | null }) {
  if (!r) return null
  const pages: { page: string; ended: string; same: boolean; shots: typeof r.shots }[] = []
  for (const s of r.shots) {
    const p = pages.find((x) => x.page === s.page)
    if (p) p.shots.push(s)
    else pages.push({ page: s.page, ended: reachedPath(s.reached), same: pathOf(s.page) === pathOf(s.reached), shots: [s] })
  }
  return (
    <section className="card pics" aria-label="moshpit's pictures">
      <div className="t">moshpit's pictures</div>
      <p className="detail">Taken by moshpit from commit <span className="mono">{r.commit.slice(0, 7)}</span>, in a fresh copy and a new browser. A picture shows a page after it loads.</p>
      {r.old_packages && (
        <>
          <p className="verdict open">Packages are from main</p>
          <p className="detail">The pictures below use the packages from before the change.</p>
        </>
      )}
      {r.shots.length === 0
        ? <p className="verdict open">No pictures: {r.reason}</p>
        : (
          <>
            {r.reason && <p className="verdict open">Not every page: {r.reason}</p>}
            {pages.map((p) => (
              <div key={p.page}>
                <div className="pair-h">
                  <b className="mono">{p.page}</b>
                  {p.same
                    ? <span className="detail">ended on {p.ended}</span>
                    : <span className="verdict open">ended on {p.ended}</span>}
                  <span className="detail"><Time ts={r.at} /></span>
                </div>
                <div className="pair">
                  {(['desktop', 'phone'] as const).map((size) => {
                    const s = p.shots.find((x) => x.size === size)
                    if (!s) return null
                    const url = `/v1/projects/${pid}/tasks/${tid}/pictures/${encodeURIComponent(s.file)}`
                    return (
                      <figure key={size} className={size}>
                        <a href={url} target="_blank" rel="noreferrer"><img src={url} alt={`moshpit's picture of ${p.page} at ${size}`} loading="lazy" /></a>
                        <figcaption>{size}</figcaption>
                      </figure>
                    )
                  })}
                </div>
              </div>
            ))}
          </>
        )}
    </section>
  )
}

function ItemBody({ pid, it }: { pid: string; it: AcceptanceItem }) {
  const sc = it.scenarios ?? []
  const act = useAction()
  return (
    <div className="stack">
      <div className="row wrap"><Totals it={it} /><span className="detail" style={{ margin: 0 }}>{statusText(it)}</span></div>
      {it.warning && <div className="note warn-note">{it.warning}</div>}
      {it.warning && it.status === 'writing' && <div className="row"><button className="btn btn-go" disabled={act.busy} onClick={() => act.run(() => api.retryScenarios(pid, it.item_id))}><Icon name="play" />Try again</button></div>}
      {act.error && <div className="errbox" role="alert"><Icon name="alert" /><div>{act.error}</div></div>}
      {it.uncovered.length > 0 && <div className="note warn-note">No scenario covers criteria {it.uncovered.join(', ')} of the spec.</div>}
      {it.no_criteria && <div className="note warn-note">The spec has no acceptance criteria, so there are no scenarios. {it.note}</div>}
      {it.approval_id && it.status === 'review' && <Link className="btn btn-go" to={`/p/${pid}/approvals`}><Icon name="ticket" />Review the scenarios ({it.approval_id})</Link>}
      {it.merge_waits && <WaiveAcceptance key={it.item_id} pid={pid} item={it.item_id} onDone={() => {}} />}
      {sc.map((s) => <ScenarioCard key={s.id} s={s} />)}
    </div>
  )
}

function ScenarioCard({ s }: { s: ScenarioView }) {
  const shot = s.evidence.screenshot[s.evidence.screenshot.length - 1]
  const shots = s.evidence.screenshot.length
  const vids = s.evidence.video.length
  const countLine = [shots > 0 ? `${shots} picture${shots === 1 ? '' : 's'}` : '', vids > 0 ? `${vids} video${vids === 1 ? '' : 's'}` : ''].filter(Boolean).join(', ')
  return (
    <article className={`card scenario s-${s.status}`} aria-label={`${s.id}: ${s.title}, ${s.status}`}>
      <div className="row wrap">
        <span className={`verdict ${s.status === 'pass' ? 'approved' : s.status === 'fail' ? 'rejected' : 'open'}`}>
          <Icon name={s.status === 'pass' ? 'check' : s.status === 'fail' ? 'x' : 'clock'} />{s.status === 'not-run' ? 'not run' : s.status}
        </span>
        <span className="t" style={{ margin: 0 }}>{s.id}: {s.title}</span>
      </div>
      <dl className="gwt">
        <dt>Given</dt><dd>{s.given}</dd>
        <dt>When</dt><dd>{s.when}</dd>
        <dt>Then</dt><dd>{s.then}</dd>
      </dl>
      {s.covers.length > 0 && <p className="detail">Covers criteria {s.covers.join(', ')}.</p>}
      {s.message && s.status === 'fail' && <pre className="fail-msg">{s.message}</pre>}
      {s.message && s.status === 'not-run' && <p className="detail">Not run: {s.message}.</p>}
      {s.evidence.screenshot.length + s.evidence.video.length > 0 && (  // evidence holds every file, by_viewport only groups them
        <details className="scn">
          <summary>
            <span className="detail" style={{ margin: 0 }}>From the project's tests: {countLine}, {s.status === 'pass' ? 'passed' : s.status === 'fail' ? 'failed' : 'not run'}</span>
            {s.status === 'fail' && <span className="verdict rejected">fail</span>}
          </summary>
          <p className="detail">Agents write those tests, so a picture or video here can show anything.</p>
          {Object.keys(s.by_viewport ?? {}).length > 0
            ? Object.entries(s.by_viewport ?? {}).map(([vp, ev]) => (
                <div key={vp}>
                  <p className="detail"><strong>{vp}</strong></p>
                  {ev.screenshot.slice(-1).map((u) => <a key={u} href={u} target="_blank" rel="noreferrer"><img className="shot" src={u} alt={`Screenshot of ${s.id} at ${vp}`} loading="lazy" /></a>)}
                  {ev.video.map((v) => <video key={v} className="shot" src={v} controls preload="none" />)}
                </div>
              ))
            : <>
                {shot && <a href={shot} target="_blank" rel="noreferrer"><img className="shot" src={shot} alt={`Screenshot of ${s.id}`} loading="lazy" /></a>}
                {s.evidence.video.map((v) => <video key={v} className="shot" src={v} controls preload="none" />)}
              </>}
        </details>
      )}
      <div className="row wrap">
        {s.evidence.trace.map((t) => <a key={t} className="btn btn-line btn-sm" href={t} download><Icon name="folder" />Trace</a>)}
        {s.ran_at && <span className="detail" style={{ margin: 0 }}>Ran <Time ts={s.ran_at} />{s.task_id ? ` for ${s.task_id}` : ''}</span>}
      </div>
    </article>
  )
}

function Totals({ it }: { it: AcceptanceItem }) {
  const t = it.totals
  return (
    <span className="totals" aria-label={`${t.pass} pass, ${t.fail} fail, ${t.not_run} not run`}>
      <span className="tick ok">{t.pass}</span><span className="tick bad">{t.fail}</span><span className="tick no">{t.not_run}</span>
    </span>
  )
}

function statusText(it: AcceptanceItem): string {
  switch (it.status) {
    case 'writing': return it.warning ? 'The scenarios are not written yet.' : 'The PO agent is writing the scenarios.'
    case 'review': return 'The scenarios wait for your approval.'
    case 'approved': return it.test_task_status === 'done' ? (it.warning ? 'Tests written.' : 'Tests written; each build runs them.') : `Approved; the test agent writes the tests${it.test_task_id ? ` (${it.test_task_id})` : ''}.`
    case 'skipped': return 'Skipped: this project has no PO agent or test agent.'
    default: return 'No scenarios yet.'
  }
}
