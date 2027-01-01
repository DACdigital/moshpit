import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { Link, Navigate, useNavigate } from 'react-router-dom'
import { ApiError, api, isMissing, startFailText, type Agent, type AdvisorReport, type Next, type NextAction, type Dispatcher } from '../api'
import { useAsync, useCardFonts } from '../hooks'
import { Avatar, Icon } from '../lib/avatar'
import { Md } from '../lib/md'
import { useProject } from '../Shell'
import { waitLine } from '../lib/waits'
import { UncheckedNotes } from '../lib/unchecked'
import { WaiveAcceptance, WaiveScenarios } from '../lib/waive'
import { PHASE_FUN, useStore } from '../store'
import { Bar, Empty, ErrorBox, Guard, Loading, PageHead, PhaseBar, Time, screenPath, useAction } from '../ui'
import { FutureForm } from './FutureMilestone'
import { AgentDetail } from './AgentDetail'
import { CommandsCard, ToCommands } from './Commands'
import { CrewCard, CrewLink, crewSorted } from './CrewCard'
import { FindingsList } from './Findings'
import FirstTests from './FirstTests'
import { Finished } from './Finished'
import { PassCard } from './Pass'
import { isOpenQuestion } from './Questions'

const CHECK: [string, string][] = [['value', 'Value vs cost'], ['users', 'What users will do'], ['accountability', 'Accountability risks'], ['simpler', 'Simpler alternatives'], ['cut', 'What to cut'], ['missing', 'What is missing'], ['pivot', 'Pivot option']]

function AdvisorReportView({ r }: { r: AdvisorReport }) {
  return (
    <details style={{ marginTop: 10 }}>
      <summary className="plain" style={{ cursor: 'pointer' }}>Last report, <Time ts={r.at} />: {r.proposals} proposal{r.proposals === 1 ? '' : 's'}</summary>
      <Md className="txt" text={r.summary} />
      <div style={{ display: 'grid', gridTemplateColumns: 'auto 1fr', gap: '4px 12px', margin: '8px 0', fontSize: 13 }}>
        {CHECK.map(([k, label]) => (
          <div key={k} style={{ display: 'contents' }}>
            <span className="plain">{label}</span><span>{r.checklist?.[k] || 'Not given'}</span>
          </div>
        ))}
      </div>
      <div className="plain" style={{ margin: '8px 0 4px' }}>What it read</div>
      <ul style={{ margin: 0, paddingLeft: 18, fontSize: 13 }}>{Object.entries(r.read || {}).map(([k, v]) => <li key={k}><b>{k}</b>: {v}</li>)}</ul>
    </details>
  )
}

const ICON: Record<string, string> = { unblock: 'flame', sign: 'pen', send_back: 'undo', answer: 'mic', approve: 'ticket', start: 'msg', start_design: 'image', review_design: 'image', plan: 'map', dispatch: 'send', wait: 'hourglass', idle: 'disc', stuck: 'alert' }

function AdvisorCard({ pid, tick }: { pid: string; tick: number }) {
  const q = useAsync(() => api.advisor(pid), [pid], tick)
  const act = useAction()
  const [note, setNote] = useState('')
  const [asking, setAsking] = useState(false)
  const d = q.data
  const openProps = (d?.proposals ?? []).filter((p) => p.status === 'open').length
  const ask = async () => { const r = await act.run(() => api.askAdvisor(pid, note.trim())); if (r !== undefined) { setNote(''); setAsking(false); q.reload() } }
  return (
    <>
      <h2 className="sec">Advisor <small>Tour manager</small></h2>
      <Guard loading={q.loading} error={q.error} what="the advisor">
        <section className="card" aria-label="Advisor">
          <div className="row wrap" style={{ marginBottom: 8 }}>
            <Avatar spec={{ family: 'advisor' }} size={40} state={d?.run_id ? 'working' : undefined} />
            <div>
              <div style={{ fontWeight: 700 }}>Detour Dee</div>
              <span className="plain">{d?.run_id ? 'Looking at the plan now' : 'Idle, waiting for a trigger'}</span>
            </div>
            <span className="grow" />
            <Link to={`/p/${pid}/inbox`} className="btn btn-line btn-sm"><Icon name="mic" />{openProps} open proposal{openProps === 1 ? '' : 's'}</Link>
            {d?.run_id && <Link to={`/p/${pid}/runs/${d.run_id}`} className="btn btn-line btn-sm"><Icon name="activity" />Live run</Link>}
          </div>
          <div className="plain" style={{ margin: '8px 0 4px' }}>Last triggers</div>
          {(d?.triggers ?? []).length === 0
            ? <div className="note">No triggers yet. The advisor looks when something changes in the plan.</div>
            : <ul style={{ margin: 0, paddingLeft: 18, fontSize: 13.5 }}>{(d?.triggers ?? []).slice(0, 3).map((t) => <li key={t.key}>{t.reason} <span className="plain">({t.kind}, <Time ts={t.fired_at} />)</span></li>)}</ul>}
          {d?.report && <AdvisorReportView r={d.report} />}
          {d?.spend && d.spend.budget_usd > 0 && <div style={{ marginTop: 10 }}><Bar value={d.spend.used_usd} total={d.spend.budget_usd} hot={d.spend.ratio > 0.85} /><span className="plain">Spent ${d.spend.used_usd.toFixed(2)} of ${d.spend.budget_usd.toFixed(2)}</span></div>}
          <div style={{ marginTop: 12 }}>
            {!asking
              ? <button className="btn btn-go btn-sm" onClick={() => setAsking(true)}><Icon name="send" />Ask the advisor</button>
              : (
                <div className="stack">
                  <textarea rows={2} value={note} onChange={(e) => setNote(e.target.value)} placeholder="Optional note, for example: check the budget" aria-label="Note for the advisor" />
                  <div className="row">
                    <button className="btn btn-go btn-sm" disabled={act.busy} onClick={ask}><Icon name="send" />Look now</button>
                    <button className="btn btn-line btn-sm" onClick={() => setAsking(false)}>Cancel</button>
                  </div>
                </div>
              )}
            {act.error && <ErrorBox error={act.error} />}
          </div>
        </section>
      </Guard>
    </>
  )
}

export default function ProjectHome() {
  const { pid, detail, detailError, tick, addNote } = useProject()
  const nav = useNavigate()
  const { overview, overviewLoading } = useStore()
  const fonts = useCardFonts()
  const [anyway, setAnyway] = useState<string>()  // the project whose passes the person asked for at once
  const [listed, setListed] = useState(false)  // the command cards below are on the page
  const [open, setOpen] = useState<Agent | null>(null)  // the agent whose configuration a crew card opens
  const close = useCallback(() => setOpen(null), [])  // stable: the dialog takes the focus again when it changes
  // what the card's button did. `left`: how many more cards it is read under, as the card it was on can be gone
  const [said, setSaid] = useState({ pid: '', text: '', card: '', left: 0 })
  const nextQ = useAsync(() => api.next(pid!), [pid], tick)
  const dispatch = useAsync(() => api.dispatcher(pid!), [pid], tick)
  const appr = useAsync(() => api.waitingApprovals(pid!), [pid], tick)
  const inbox = useAsync(() => api.inbox(pid!), [pid], tick)
  const drawn = nextQ.data ? `${nextQ.data.action.kind} ${nextQ.data.action.title}` : ''
  useEffect(() => {
    setSaid((s) => !s.text || !drawn || s.card === drawn ? s : s.left ? { ...s, card: drawn, left: s.left - 1 } : { ...s, text: '' })
  }, [drawn])
  if (!pid) return <Navigate to="/" replace />

  // /next may not exist yet: use the overview card as a fallback.
  const ov = overview?.projects.find((p) => p.id === pid)
  const next: Next | null = nextQ.data ?? (nextQ.error && isMissing(nextQ.error) && ov
    ? { phase: ov.phase, phases: ov.phases, progress: ov.progress, action: ov.next } : null)

  if (detailError) return <ErrorBox error={detailError} what="Could not load the project." />
  if (!detail) return <Loading />
  const asks = (appr.data?.items ?? []).filter(isOpenQuestion)  // answered in Open questions, one list
  const passes = (appr.data?.items ?? []).filter((a) => a.merge_retry || (a.status === 'open' && a.mode === 'human' && !isOpenQuestion(a)))
  // one line for each way the work goes while questions wait, with the screen where they are answered
  const held = new Map([
    ...(inbox.data?.questions ?? []).map((a) => ({ line: waitLine(a, detail), screen: 'inbox', name: 'Inbox' })),
    ...asks.map((a) => ({ line: waitLine(a, detail), screen: 'questions', name: 'Open questions' })),
  ].map((h) => [`${h.screen} ${h.line}`, h]))
  const phases = next?.phases?.length ? next.phases : detail.phases.map((p) => ({ id: p.id, name: p.name, fun: PHASE_FUN[p.id], status: p.id === detail.current_phase ? 'active' : 'todo' }))
  const act = next?.action
  const waits = !!next?.done && !!dispatch.data?.paused  // a pause needs the person: not behind the closed line
  const quiet = act?.kind === 'wait' || act?.kind === 'idle'
  const target = act?.screen  // a card shown on this screen has no button to it
  // Not `nextQ.loading`: it is true again on each reload after a failure, which would take the passes away.
  const nextLate = !nextQ.data && !nextQ.error
  const inboxLate = !inbox.data && !inbox.error  // it brings the lines on whether the work waits for an answer
  // The header and the blocks above grow with these answers, and a card's text changes height with its web fonts:
  // a button shown before them would move under a click. Only the passes wait.
  const frameLate = anyway !== pid && (nextLate || inboxLate || overviewLoading || !fonts)

  return (
    <>
      <PageHead title={detail.name} sub={detail.repo_path}><Link to={`/p/${pid}/runs`} className="btn btn-line btn-sm"><Icon name="activity" />Runs</Link></PageHead>
      {open && <AgentDetail pid={pid} aid={open.id} name={open.stage_name} onClose={close} />}
      <PhaseBar phases={phases} />
      {next?.progress && next.progress.total > 0 && (
        <div style={{ margin: '12px 0 18px' }}>
          <div className="row" style={{ marginBottom: 4 }}><span className="plain">{next.progress.label ?? 'Progress'}</span><span className="grow" /><span className="plain" style={{ color: 'var(--text)' }}>{next.progress.done} of {next.progress.total}</span></div>
          <Bar value={next.progress.done} total={next.progress.total} />
        </div>
      )}
      <div style={{ height: 14 }} />

      {detail.lfs_note && <div className="note" role="note" style={{ marginBottom: 14 }}>{detail.lfs_note}</div>}
      {next?.pr_note && !detail.lfs_note && <div className="note" role="note" style={{ marginBottom: 14 }}>{next.pr_note}</div>}
      <UncheckedNotes pid={pid!} lines={next?.unchecked} />
      {detail.remote_token && (
        <section className="card" aria-label="Token in a remote address" style={{ marginBottom: 14 }}>
          <div className="eyebrow"><Icon name="alert" />A git remote address seems to hold a token or password</div>
          <p className="detail">Agents of this project can read it. Look in <code>.git/config</code> for an address with a name or password before the <code>@</code>. Replace it with one without (for a remote: <code>git remote set-url</code>, with <code>--push</code> for a push address), use an SSH key or a credential helper, and revoke the token.</p>
        </section>
      )}
      {nextLate && <Loading />}
      {nextQ.error && !next && !isMissing(nextQ.error) && <ErrorBox error={nextQ.error} what="Could not load your move." />}
      <div className={next?.done ? 'finished' : undefined}>
      {act && (
        <section className={`card hi move ${quiet ? 'quiet' : ''}`} aria-label="Your move">
          {!next?.done && <div className="bulb"><Icon name={ICON[act.kind] || 'zap'} /></div>}
          <div>
            <div className="eyebrow"><Icon name="zap" />{act?.on_break ? 'On a break' : next?.waiting_on === 'agents' ? 'The band is playing' : 'Your move'}</div>
            <h2>{act.title}</h2>
            {act.detail && <p>{act.detail}</p>}
          </div>
          {act.do && <MoveButton key={act.do} folded={!!next?.done} beside={next?.done && <button className="btn btn-line btn-big" onClick={addNote}>Give feedback</button>} pid={pid} act={act} onDone={nextQ.reload} onSaid={(text, left = 1) => setSaid({ pid, text, card: drawn, left })} />}
          {!act.do && act.kind !== 'human_done' && target && act.primary && <button className="btn btn-go btn-big" onClick={() => nav(screenPath(pid, target))}>{act.primary}<Icon name="chevron" /></button>}
          <ToCommands detail={act.detail} listed={listed} />
          {said.pid === pid && said.text && <p role="status" style={{ gridColumn: '1 / -1' }}>{said.text}</p>}
        </section>
      )}
      {next?.done && <Finished key={pid} done={next.done} />}
      </div>
      {[...held].map(([key, h]) => h.line && (
        <p key={key} className="note" role="note">{h.line} <Link to={`/p/${pid}/${h.screen}`}>{h.name}</Link></p>
      ))}
      {act?.kind === 'human_done' && act.item && <MarkDone pid={pid!} item={act.item} onDone={nextQ.reload} />}
      {act?.kind === 'stuck' && act.retry_task && <RetryReview pid={pid!} task={act.retry_task} onDone={nextQ.reload} />}
      {act?.kind === 'stuck' && act.retry_task && act.waivable && <WaiveScenarios key={act.retry_task} pid={pid!} task={act.retry_task} offered={act.waivable} onDone={nextQ.reload} />}
      {act?.kind === 'stuck' && act.restart_task && <StartAgain pid={pid!} task={act.restart_task} onDone={nextQ.reload} />}
      {act?.kind === 'stuck' && act.replan && <Replan key={pid} pid={pid!} act={act} onDone={nextQ.reload} />}
      {act?.retry_item && <RetryScenarios pid={pid!} item={act.retry_item} onDone={nextQ.reload} />}
      {act?.waive_item && <WaiveAcceptance key={act.waive_item} pid={pid!} item={act.waive_item} onDone={nextQ.reload} />}
      {next?.stalled && next.stalled.length > 0 && (
        <section className="card" aria-label="Stalled" style={{ marginTop: 14 }}>
          <div className="eyebrow"><Icon name="alert" />Stalled: no change for over 15 min, no agent working</div>
          <div className="stack">{next.stalled.map((s) => (
            <div key={s.id} className="row">
              <strong>{s.id}</strong><span className="plain">{s.title}</span><span className="grow" />
              <span className="plain">{s.status}, {s.hint}, {s.minutes} min</span>
            </div>))}
          </div>
          <Link to={`/p/${pid}/audit`} className="btn btn-line btn-sm">Open the log<Icon name="chevron" /></Link>
        </section>
      )}
      {next?.github_main && <GithubMain pid={pid!} main={next.github_main} onDone={nextQ.reload} />}
      {next?.not_pushed && next.not_pushed.length > 0 && (
        <section className="card" aria-label="Not pushed" style={{ marginTop: 14 }}>
          <div className="eyebrow"><Icon name="alert" />Task work that did not reach the server</div>
          <div className="stack">{next.not_pushed.map((t) => (
            <div key={t.id + t.text}>
              <div className="row"><strong style={{ whiteSpace: 'nowrap' }}>{t.id}</strong><span className="plain">{t.title}</span></div>
              <p className="detail">{t.text}</p>
            </div>))}
          </div>
        </section>
      )}
      {next?.merge_waits && next.merge_waits.length > 0 && <MergeWaits pid={pid!} waits={next.merge_waits} onDone={nextQ.reload} />}
      <FirstTests key={`first-tests ${pid}`} pid={pid!} tick={tick} />  {/* not `pid`: Replan is keyed so */}
      {!act && !nextLate && (
        <Empty icon="disc" title="No next step yet" action={<Link to={`/p/${pid}/discovery`} className="btn btn-go">Open Discovery</Link>}>
          The next step for this project shows here as one big button once the backend can tell it. Start with Discovery.
        </Empty>
      )}

      {(appr.error || passes.length > 0 || asks.length > 0) && <>
        <h2 className="sec">Backstage passes waiting <small>{passes.length}</small></h2>
        {frameLate && <p><button className="btn btn-line" onClick={() => setAnyway(pid)}>Show approvals now</button></p>}
        <Guard loading={frameLate} error={appr.error} what="passes">
          {asks.length > 0 && <p className="note"><Link to={`/p/${pid}/questions`}>{asks.length} agent {asks.length === 1 ? 'question waits' : 'questions wait'} for your answer in Open questions</Link></p>}
          <div className="stack">{passes.slice(0, 4).map((a) => <PassCard key={a.id} a={a} d={detail} pid={pid} onDone={appr.reload} />)}
            {passes.length > 4 && <Link to={`/p/${pid}/approvals`} className="btn btn-line">All {passes.length} passes</Link>}</div>
        </Guard>
      </>}

      <CommandsCard pid={pid} tick={tick} onListed={setListed} fold={!!next?.done}>
        <h2 className="sec">The crew <small>{detail.agents.length} agents</small><span className="grow" style={{ flex: 1 }} /><CrewLink pid={pid} /></h2>
        <div className="crewgrid">{crewSorted(detail).map((a) => <CrewCard key={a.id} a={a} d={detail} onOpen={setOpen} />)}</div>
        {detail.agents.length === 0 && <Empty icon="users" title="No crew yet">Agents appear here with a stage name and their job label. Sync the project to load the default crew.</Empty>}

        {!next?.done && <FindingsList pid={pid} />}

        {!waits && <DispatchCard pid={pid} q={dispatch} />}

        <AdvisorCard pid={pid} tick={tick} />
      </CommandsCard>
      {waits && <DispatchCard pid={pid} q={dispatch} />}
      {next?.done && <FindingsList pid={pid} />}
    </>
  )
}


// What was typed for more work, by project: it outlives the card, which comes and goes with what the crew does.
const drafts = new Map<string, string>()

/** The card's button when it does the thing itself. `folded`: the box for more work opens on the first press. */
function MoveButton({ pid, act, onDone, onSaid, folded, beside }: { pid: string; act: NextAction; onDone: () => void; onSaid: (text: string, left?: number) => void; folded?: boolean; beside?: ReactNode }) {
  const nav = useNavigate()
  const run = useAction()
  const [asks, setAsks] = useState('')  // the planner was not started: the page that lists what it asks
  const [note, setNote] = useState(() => drafts.get(pid) ?? '')  // what is wanted of more work: the planner does not start without it
  const write = (text: string) => { drafts.set(pid, text); setNote(text) }
  const more = act.do === 'plan_more'
  const [adding, setAdding] = useState(false)
  const closeAdding = useCallback(() => setAdding(false), [])
  const plan = act.do === 'plan'
  // the first planning carries the wish; a replan card on an existing plan starts as on main
  const first = plan && (act.kind === 'plan' || act.kind === 'setup')
  const { notesSaved, notesChanged } = useProject()
  const notes = useAsync(() => (more || first ? api.notes() : Promise.resolve(null)), [more, first], notesSaved)
  const open = notes.data?.items.filter((n) => n.project_id === pid && !n.taken_at) ?? []
  const wish = open.filter((n) => n.page === '/attach')  // the note written on the start page; nothing else rides
  const [ticked, setTicked] = useState<string[]>([])
  const taken = open.filter((n) => ticked.includes(n.id)).map((n) => n.id)  // only what is still listed
  const tick = (id: string, on: boolean) => setTicked((t) => (on ? [...t, id] : t.filter((x) => x !== id)))
  const [opened, setOpened] = useState(() => !!drafts.get(pid))  // what was typed is never folded away
  const go = async () => {
    onSaid(''); setAsks('')
    const done = await run.run(async () => {
      if (act.do === 'plan' || more) {
        const started = await api.planningStart(pid, more ? note.trim() : undefined, more ? taken : first ? wish.map((n) => n.id) : []).catch((e) => { notesChanged(); setAsks((e instanceof ApiError && { PLANNER_ASKS_PO: 'inbox', PLANNER_ASKS: 'approvals' }[e.code]) || ''); throw e })
        if (started.status === 'failed') throw new Error(startFailText(started.exit_reason))  // a failed start says so and keeps what was typed
      }
      if (act.do === 'start_milestone') { await api.startRound(pid, act.item!); nav(screenPath(pid, 'round')) }
      if (act.do === 'sync') { await api.syncProject(pid); onSaid('The project was synced.') }
      if (act.do === 'dispatch') {
        const r = await api.dispatch(pid)
        if (!r.started.length && r.waiting.length) onSaid(`No task started. ${r.waiting.map((w) => `${w.task_id}: ${w.reason}`).join('; ')}`, 0)
      }
      if (act.do === 'spec_gate') {
        const { outcome } = await api.askForSpec(pid, act.item!)
        if (outcome === 'approved') onSaid(`The project's rule approved the spec of ${act.item} without a reader.`)
        else if (outcome === 'denied') onSaid(`The project's rule denies spec approvals, so none was opened for ${act.item}. Change the rule under Gates, then ask again.`)
        else nav(screenPath(pid, 'spec-review'))
      }
      return true
    })
    if (done) { write(''); setTicked([]); notesChanged(); onDone() }
  }
  // the gold is for the button that starts the work; Sync, shown once planning started, is outlined
  const cls = act.do === 'sync' ? 'btn btn-line btn-big' : 'btn btn-go btn-big'
  const button = <button className={cls} disabled={run.busy || (more && !note.trim() && !taken.length) || (first && (notes.loading || !!notes.error))} onClick={go}>{act.primary}<Icon name="chevron" /></button>
  if (act.do === 'start_milestone') return (
    <>
      <div className="move-acts">{button}<button className="btn btn-line btn-big" onClick={() => setAdding(true)}>Something else</button>{beside}</div>
      {run.error && <ErrorBox error={run.error} />}
      {adding && <FutureForm pid={pid} m={null} onClose={closeAdding} onSaved={() => { closeAdding(); onDone() }} />}
    </>
  )
  if (more && folded && !opened) return <div className="move-acts"><button className="btn btn-go btn-big" onClick={() => setOpened(true)}>{act.primary}</button>{beside}</div>
  return (
    <>
      {first && wish.length > 0 && (
        <p style={{ gridColumn: '1 / -1' }}>Your wish{wish.length > 1 ? 'es' : ''}: {wish.map((n) => n.text).join('; ')}</p>
      )}
      {first && notes.error && <div style={{ gridColumn: '1 / -1' }}><ErrorBox error={notes.error} /></div>}
      {!more && button}
      {more && (  // one block under the card's text: alone, the button would widen the icon's column
        <div style={{ gridColumn: '1 / -1' }}>
          {notes.error && <ErrorBox error={notes.error} />}
          {open.length > 0 && (
            <fieldset className="pick-notes">
              <legend>Take in your notes ({taken.length} of {open.length})</legend>
              {open.map((n) => (
                <label key={n.id}><input type="checkbox" checked={ticked.includes(n.id)} disabled={run.busy} onChange={(e) => tick(n.id, e.target.checked)} /><span>{n.text}</span></label>
              ))}
            </fieldset>
          )}
          <div className="field">
            <label htmlFor="plan-more">{open.length ? 'Anything else to plan?' : 'What do you want planned?'}</label>
            <textarea id="plan-more" rows={3} maxLength={8000} value={note} disabled={run.busy} onChange={(e) => write(e.target.value)} placeholder={open.length ? 'Optional when a note is ticked' : 'For example: add CSV export to the report page'} />
          </div>
          {beside ? <div className="move-acts">{button}{beside}</div> : button}
        </div>
      )}
      {run.error && <div style={{ gridColumn: '1 / -1' }}><ErrorBox error={run.error} /></div>}
      {asks && <p style={{ gridColumn: '1 / -1' }}><Link to={screenPath(pid, asks)}>See what it asks</Link></p>}
    </>
  )
}

/** A task whose review step failed goes through the step again. The server refuses anything else and says why. */
function RetryReview({ pid, task, onDone }: { pid: string; task: string; onDone: () => void }) {
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const go = async () => {
    setBusy(true); setErr(null)
    try { await api.retryReview(pid, task); onDone() } catch (e) { setErr(String((e as Error).message || e)) }
    setBusy(false)
  }
  return (
    <section className="card" aria-label={`Retry the review of ${task}`} style={{ marginTop: 14 }}>
      {err && <p className="detail">{err}</p>}
      <button className="btn btn-go" disabled={busy} onClick={go}>Retry review<Icon name="refresh" /></button>
    </section>
  )
}

function StartAgain({ pid, task, onDone }: { pid: string; task: string; onDone: () => void }) {
  const run = useAction()
  return (
    <section className="card" aria-label={`Start ${task} again`} style={{ marginTop: 14 }}>
      {run.error && <ErrorBox error={run.error} />}
      <button className="btn btn-go" disabled={run.busy} onClick={() => run.run(async () => { await api.restartTask(pid, task); onDone() })}>Start it again<Icon name="refresh" /></button>
    </section>
  )
}

function RetryScenarios({ pid, item, onDone }: { pid: string; item: string; onDone: () => void }) {
  const run = useAction()
  return (
    <section className="card" aria-label={`Write the scenarios of ${item}`} style={{ marginTop: 14 }}>
      {run.error && <ErrorBox error={run.error} />}
      <button className="btn btn-go" disabled={run.busy} onClick={() => run.run(async () => { await api.retryScenarios(pid, item); onDone() })}>Try again<Icon name="refresh" /></button>
    </section>
  )
}

function Replan({ pid, act, onDone }: { pid: string; act: NextAction; onDone: () => void }) {
  return (
    <section className="card" aria-label="Start planning again" style={{ marginTop: 14 }}>
      <MoveButton pid={pid} act={{ ...act, do: 'plan', primary: 'Start planning' }} onDone={onDone} onSaid={() => {}} />
    </section>
  )
}

function notOnGithub({ ahead, looked }: NonNullable<Next['github_main']>): string {
  if (ahead === null) return looked ? 'moshpit could not count the commits that are not on GitHub.' : "moshpit has not seen GitHub's main yet."
  if (ahead === 0) return "The project's main has no commits that are not on GitHub."
  return `The project's main has ${ahead} ${ahead === 1 ? 'commit that is' : 'commits that are'} not on GitHub.`
}

/** The approved tasks that are not finished on GitHub, why, and another try for the ones moshpit stopped on. */
function MergeWaits({ pid, waits, onDone }: { pid: string; waits: NonNullable<Next['merge_waits']>; onDone: () => void }) {
  const act = useAction()
  return (
    <section className="card" aria-label="Waiting to merge" style={{ marginTop: 14 }}>
      <div className="eyebrow"><Icon name="alert" />Approved work that is not finished</div>
      <div className="stack">{waits.map((t) => (
        <div key={t.id + t.title}>
          <div className="row"><strong style={{ whiteSpace: 'nowrap' }}>{t.id}</strong><span className="plain">{t.title}</span></div>
          <p className="detail">{t.text}</p>
          {t.try_again && (
            <button className="btn btn-line btn-sm" aria-label={`Try again ${t.id}`} disabled={act.busy}
              onClick={() => act.run(async () => { await api.tryMergeAgain(pid, t.id); onDone() })}>Try again<Icon name="refresh" /></button>
          )}
        </div>))}
      </div>
      {act.error && <ErrorBox error={act.error} />}
    </section>
  )
}

/** How far the project's main is ahead of GitHub's, and a look at GitHub's main now. */
function GithubMain({ pid, main, onDone }: { pid: string; main: NonNullable<Next['github_main']>; onDone: () => void }) {
  const [said, setSaid] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const go = async () => {
    setBusy(true); setSaid(null)
    try {
      const r = await api.lookAtGithub(pid)
      setSaid(r.text || (r.outcome === 'taken' ? 'The project has what is new on GitHub.' : 'Nothing new on GitHub.'))
      onDone()
    } catch (e) { setSaid(String((e as Error).message || e)) }
    setBusy(false)
  }
  return (
    <section className="card" aria-label="GitHub's main" style={{ marginTop: 14 }}>
      <p className="detail">{notOnGithub(main)}</p>
      {said && <p className="detail" role="status">{said}</p>}
      <button className="btn btn-line btn-sm" disabled={busy} onClick={go}>Look at GitHub now<Icon name="refresh" /></button>
    </section>
  )
}

/** A person marks a human_done item done, with the measured result or the written waiver. */
function MarkDone({ pid, item, onDone }: { pid: string; item: string; onDone: () => void }) {
  const [note, setNote] = useState('')
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const go = async () => {
    setBusy(true); setErr(null)
    try { await api.markItemDone(pid, item, note); setNote(''); onDone() } catch (e) { setErr(String((e as Error).message || e)) }
    setBusy(false)
  }
  return (
    <section className="card" aria-label={`Mark ${item} done`} style={{ marginTop: 14 }}>
      <label className="plain" htmlFor="markdone">Result or written waiver for {item}</label>
      <textarea id="markdone" rows={3} value={note} onChange={(e) => setNote(e.target.value)} style={{ width: '100%' }} />
      {err && <p className="detail">{err}</p>}
      <button className="btn btn-go" disabled={busy || !note.trim()} onClick={go}>Mark {item} done<Icon name="check" /></button>
    </section>
  )
}


/** What the self-dispatcher will start next, and why the other ready tasks wait. */
function DispatchCard({ pid, q }: { pid: string; q: ReturnType<typeof useAsync<Dispatcher>> }) {
  const act = useAction()
  const [reason, setReason] = useState('')
  const d = q.data
  const toggle = async () => {
    const why = reason.trim()
    if (!why || !d) return
    const r = await act.run(() => d.paused ? api.dispatcherResume(pid, why) : api.dispatcherPause(pid, why))
    if (r !== undefined) { setReason(''); q.reload() }
  }
  const pass = async () => { if (await act.run(() => api.dispatcherPass(pid)) !== undefined) q.reload() }
  return (
    <>
      <h2 className="sec">Dispatcher <small>{d ? (d.state === 'paused' ? 'paused' : d.state === 'idle' ? 'nothing ready' : 'on') : ''}</small></h2>
      <Guard loading={q.loading} error={q.error} what="the dispatcher">
        <section className="card" aria-label="Dispatcher">
          {d?.paused && <div className="note"><Icon name="alert" />Paused by {d.paused.by}: {d.paused.reason}</div>}
          <div className="row wrap" style={{ marginBottom: 8 }}>
            <span className="plain">Next</span>
            {d?.next ? <span><strong>{d.next.task_id}</strong> to {d.next.agent_id}</span> : <span className="plain">No task can start now</span>}
            <span className="grow" />
            <button className="btn btn-line btn-sm" onClick={pass} disabled={act.busy || d?.state !== 'on'}><Icon name="send" />Run a pass now</button>
          </div>
          {(d?.waiting ?? []).length > 0 && (
            <>
              <div className="plain" style={{ margin: '8px 0 4px' }}>Waiting</div>
              <div className="stack">{d!.waiting.map((w) => (
                <div key={w.task_id} className="row"><strong>{w.task_id}</strong><span className="plain">{w.reason}</span></div>))}</div>
            </>
          )}
          {(d?.history ?? []).length > 0 && (
            <>
              <div className="plain" style={{ margin: '8px 0 4px' }}>Last started</div>
              <div className="stack">{d!.history.slice(0, 5).map((h) => (
                <div key={h.run_id} className="row"><strong>{h.task_id}</strong><span className="plain">{h.agent_id}, <Time ts={h.at} /></span><span className="grow" />
                  <Link to={`/p/${pid}/runs/${h.run_id}`} className="btn btn-line btn-sm">Run</Link></div>))}</div>
            </>
          )}
          <div className="row wrap" style={{ marginTop: 10 }}>
            <input type="text" aria-label="Reason" placeholder={d?.paused ? 'Why resume' : 'Why pause'} value={reason} onChange={(e) => setReason(e.target.value)} style={{ flex: 1 }} />
            <button className="btn btn-line btn-sm" onClick={toggle} disabled={act.busy || !reason.trim()}>{d?.paused ? 'Resume' : 'Pause'}</button>
          </div>
          {act.error && <ErrorBox error={act.error} what="The dispatcher did not change." />}
        </section>
      </Guard>
    </>
  )
}
