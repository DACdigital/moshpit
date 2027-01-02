import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { Link, NavLink, Outlet, useLocation, useMatch, useNavigate } from 'react-router-dom'
import { api, errText, ON_COMPUTER, STOPPED_EVENT, type MeterSeat, type MeterWindow, type ProjectDetail, type SeatHolder, type SeatName } from './api'
import { useAsync, useCardFonts, useProjectEvents } from './hooks'
import { Icon, Logo, Sprite } from './lib/avatar'
import { useStore, PHASE_FUN } from './store'
import { SignOut } from './PhoneDoor'
import { Confirm, Loading, Time, Toast } from './ui'
import { agentWords } from './lib/counts'
import { NoteDialog } from './screens/Notes'
import { ModeChip } from './ModeChip'
import { PhoneStrip, usePhone } from './PhoneStrip'

interface ProjectCtx { pid?: string; detail: ProjectDetail | null; detailError: unknown; reload: () => void; tick: number; addNote: () => void; notesSaved: number; notesChanged: () => void }
const PC = createContext<ProjectCtx>({ detail: null, detailError: null, reload: () => {}, tick: 0, addNote: () => {}, notesSaved: 0, notesChanged: () => {} })
export const useProject = () => useContext(PC)

const win = (w: MeterWindow | number | null | undefined): { u: number | null; reset?: number | string | null } => {
  if (w == null) return { u: null }
  if (typeof w === 'number') return { u: w }
  return { u: typeof w.utilization === 'number' ? w.utilization : null, reset: w.resets_at }
}
const pct = (u: number | null) => (u === null ? null : Math.round(u * 100))
const resetText = (r?: number | string | null) => {
  if (!r) return 'unknown'
  const d = typeof r === 'number' ? new Date(r * 1000) : new Date(r)
  return Number.isNaN(d.getTime()) ? String(r) : d.toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' })
}

const SEAT_ORDER: SeatName[] = ['label', 'po', 'tech_lead', 'delivery']
const SEAT_LABEL: Record<SeatName, string> = { label: 'Label', po: 'PO', tech_lead: 'Tech lead', delivery: 'Delivery' }
const holderText = (h: SeatHolder): string => {
  if (!h.kind) return 'not set'
  const who = h.kind === 'agent' ? `agent ${h.role}` : h.kind === 'moshpit' ? 'moshpit' : `${h.kind} ${h.name}`
  return h.source === 'default' ? `${who} (default)` : who
}

function Meter({ seats, detailed }: { seats: MeterSeat[] | null; detailed?: boolean }) {  // detailed: says in place what a pointer would show
  const pick = (k: 'five_hour' | 'seven_day') => {
    const all = (seats || []).filter((s) => !(s.restored && s.stale !== true)).map((s) => win(s[k])).filter((w) => w.u !== null)
    return all.length ? all.reduce((a, b) => ((b.u as number) > (a.u as number) ? b : a)) : { u: null as number | null, reset: null }
  }
  const five = pick('five_hour'), week = pick('seven_day')
  const f = pct(five.u), w = pct(week.u)
  // the age grows between two refreshes: server age plus the time since we got it
  const [fetched, setFetched] = useState(() => Date.now())
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => { setFetched(Date.now()); setNow(Date.now()) }, [seats])
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), 15000); return () => clearInterval(t) }, [])
  const grow = Math.max(0, (now - fetched) / 1000)
  const on = (seats || []).filter((s) => s.metering !== false)
  const ageOf = (s: MeterSeat) => (typeof s.age_s === 'number' ? s.age_s + grow : null)
  const isStale = (s: MeterSeat) => s.stale === true || (s.stale_after_s ? (ageOf(s) ?? 0) > s.stale_after_s && s.stale_after_s > 0 : false)
  const stale = on.filter(isStale)
  const ages = on.map(ageOf).filter((a): a is number => a !== null)
  const oldest = ages.length ? Math.max(...ages) : null
  const err = stale.map((s) => s.poll_error).find(Boolean)
  const readAt = oldest === null ? null : new Date(now - oldest * 1000).toISOString()  // when the oldest reading was taken
  const staleKnown = stale.length > 0 && oldest !== null && !stale.some((s) => s.age_s == null)
  const staleText = stale.length ? 'stale' : null
  const fromBefore = stale.some((s) => s.restored)
  const staleNote = staleText ? `${fromBefore ? 'Last reading is from before the restart' : 'Reading is stale'}${err ? ` (${err})` : ''}. Nothing new starts until it is fresh.` : null
  const base = seats === null ? 'Plan usage not available' : `Plan usage: ${f ?? 'no data'} percent of the 5-hour window, ${w ?? 'no data'} percent of the week`
  const label = staleNote ? `${base}. ${staleNote}` : base
  return (
    <div className={`meter${staleText ? ' stale' : ''}`} tabIndex={0} aria-label={label}>
      <svg width="40" height="40" viewBox="0 0 56 56" aria-hidden="true">
        <path d="M11.4 44.6 A23 23 0 1 1 44.6 44.6" fill="none" stroke="#0e1016" strokeWidth="6" strokeLinecap="round" />
        <path d="M11.4 44.6 A23 23 0 1 1 44.6 44.6" fill="none" stroke={(f ?? 0) > 85 ? '#FF5A45' : '#E8B84A'} strokeWidth="4" strokeLinecap="round" pathLength="100" strokeDasharray={`${f ?? 0} 100`} />
        <circle cx="28" cy="28" r="15" fill="#17171C" stroke="#0e1016" strokeWidth="2" />
        <text x="28" y="33" textAnchor="middle" fontFamily="Barlow Condensed" fontWeight="700" fontSize="14" fill="#F1E7CF">{f ?? '?'}</text>
      </svg>
      <div className="bars">
        <div><small><span>5 h{detailed && five.reset ? ` · resets ${resetText(five.reset)}` : ''}</span><span>{f === null ? 'n/a' : `${f}%`}</span></small><div className="bar"><i className={(f ?? 0) > 85 ? 'hot' : ''} style={{ width: `${f ?? 0}%` }} /></div></div>
        <div><small><span>Week{detailed && week.reset ? ` · resets ${resetText(week.reset)}` : ''}</span><span>{w === null ? 'n/a' : `${w}%`}</span></small><div className="bar"><i className={(w ?? 0) > 85 ? 'hot' : ''} style={{ width: `${w ?? 0}%` }} /></div></div>
      </div>
      {staleText ? <span className="age stale" title={staleNote ?? undefined}>{staleText}{staleKnown && <> <Time ts={readAt} /></>}</span>
        : readAt !== null ? <span className="age"><Time ts={readAt} /></span> : null}
      {detailed && staleNote ? <div className="stale-note">{staleNote}</div> : null}
      <span className="hc" role="tooltip"><b>Amp volume</b> (plan usage)
        {staleNote ? <div className="stale-note">{staleNote}</div> : null}
        <dl><dt>5-hour</dt><dd>{f === null ? 'no data yet' : `${f}%`}</dd><dt>Resets</dt><dd>{resetText(five.reset)}</dd><dt>This week</dt><dd>{w === null ? 'no data yet' : `${w}%`}</dd><dt>Resets</dt><dd>{resetText(week.reset)}</dd></dl>
      </span>
    </div>
  )
}

const PAGE_WAIT_MS = 3000

export default function Shell() {
  const { theme, toggleTheme, overview, overviewLoading, meter, refresh } = useStore()
  const nav = useNavigate()
  const loc = useLocation()
  const m = useMatch('/p/:pid/*')
  const pid = m?.params.pid
  const last = (() => { try { return localStorage.getItem('moshpit-last') || undefined } catch { return undefined } })()
  const navPid = pid || last || overview?.projects[0]?.id
  const [tick, setTick] = useState(0)
  // A new object for each visit: coming back to a project that failed is a first load again, and a failure that
  // arrives after its visit was left counts for nothing. The error itself stays one render longer than its project.
  const visit = useMemo(() => ({ pid }), [pid])
  const [failed, setFailed] = useState<object>()
  const detail = useAsync(() => (pid ? api.project(pid).catch((e) => { setFailed(visit); throw e }) : Promise.resolve(null)), [pid], tick)
  useProjectEvents(pid, useCallback(() => { setTick((t) => t + 1); refresh() }, [refresh]))
  useEffect(() => { if (pid) try { localStorage.setItem('moshpit-last', pid) } catch { /* ignore */ } }, [pid])

  // The top bar's chips come with the project's detail and its sandbox warning with the overview; both can add a row
  // to it, and text in a fallback font wraps differently. So the page under it is first shown when both have answered
  // or failed and the fonts are in, or after PAGE_WAIT_MS, and never taken away again for this project.
  // Home and Approvals hold only their pass cards for the fonts, and offer to show them at once: the page is not held.
  const fonts = useCardFonts()
  const home = useMatch('/p/:pid')
  const approvals = useMatch('/p/:pid/approvals')
  const arrived = !pid || ((fonts || !!home || !!approvals) && !overviewLoading && (detail.data?.id === pid || failed === visit))
  const [shownFor, setShownFor] = useState<string>()
  const held = !arrived && shownFor !== pid
  useEffect(() => { if (arrived) setShownFor(pid) }, [arrived, pid])
  useEffect(() => {
    const t = setTimeout(() => setShownFor(pid), PAGE_WAIT_MS)
    return () => clearTimeout(t)
  }, [pid])

  const phone = usePhone()
  const bar = useRef<HTMLElement>(null)
  useEffect(() => { // the bar can take more than one row: what stands or jumps below it reads its height
    const el = bar.current
    if (!el) return
    const seen = new ResizeObserver(() => document.documentElement.style.setProperty('--top-h', `${el.offsetHeight}px`))
    seen.observe(el)
    return () => seen.disconnect()
  }, [phone])

  const [killAsk, setKillAsk] = useState(false)
  const [controls, setControls] = useState(false) // phone: the panel over the strip
  const [menu, setMenu] = useState(false) // phone: the sidebar is a drawer
  const menuBtn = useRef<HTMLButtonElement>(null)
  useEffect(() => { setMenu(false) }, [loc.pathname, phone])
  useEffect(() => { // focus into the drawer, Escape closes it and gives focus back, no page scroll behind it
    if (!menu) return
    document.getElementById('side')?.querySelector<HTMLElement>('a, button')?.focus()
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') { setMenu(false); menuBtn.current?.focus() } }
    document.addEventListener('keydown', onKey)
    const prev = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => { document.removeEventListener('keydown', onKey); document.body.style.overflow = prev }
  }, [menu])
  const [toast, setToast] = useState<{ text: string; kind: 'ok' | 'err'; n: number } | null>(null)
  const seq = useRef(0)
  const say = useCallback((kind: 'ok' | 'err', text: string) => setToast({ kind, text, n: ++seq.current }), []) // every message gets its own number: a repeated message restarts the box's timer, a re-render does not
  const [noting, setNoting] = useState<{ pid?: string; page: string } | null>(null)  // where the dialog was opened
  const place = useRef({ pid, page: loc.pathname })
  place.current = { pid, page: loc.pathname }
  const addNote = useCallback(() => setNoting(place.current), [])
  const closeNote = useCallback(() => setNoting(null), [])  // stable: the dialog takes the focus again when it changes
  const [notesSaved, setNotesSaved] = useState(0)
  const notesChanged = useCallback(() => setNotesSaved((n) => n + 1), [])
  const notes = useAsync(api.notes, [], `${notesSaved} ${loc.pathname}`)  // counted again on every page
  const noteCount = notes.data?.items.filter((n) => !n.taken_at).length  // undefined: not read, so no number is shown
  const canNote = !!overview?.projects.length
  const noteSaved = () => { setNoting(null); notesChanged(); say('ok', 'Note saved.') }
  const ov = overview?.projects.find((p) => p.id === pid)
  const counted = pid
    ? [ov ?? { agents_running: detail.data?.agents.filter((a) => a.status === 'running').length ?? 0 }]
    : overview?.projects ?? []
  const running = counted.reduce((n, p) => n + (p.agents_running ?? 0), 0)

  const kill = async () => {
    setKillAsk(false)
    try {
      const res = await api.stopAll() // the server's stop: queued starts are dropped and the lead stays down
      const n = res.stopped.length + res.dropped_from_queue.length
      say('ok', n ? `Amps off. Stopped ${n} run${n === 1 ? '' : 's'}.` : 'Amps off. Nothing was running.')
    } catch (e) {
      say('err', errText(e))
    }
    refresh(); setTick((t) => t + 1)
  }
  const [starting, setStarting] = useState(false)
  const startLead = async () => { // the one way out of a stop: the line that names it carries it
    setStarting(true)
    try {
      const lead = await api.startLead(pid!) // say what happened: the start can also be queued or fail
      if (lead.state === 'failed') say('err', `The lead did not start: ${lead.reason ?? 'see Runs'}`)
      else say('ok', lead.state === 'queued' ? 'Lead queued: it starts when a slot is free.' : 'Lead started.')
    } catch (e) {
      say('err', errText(e))
    }
    setStarting(false)
    refresh(); detail.reload(); setTick((t) => t + 1)
  }
  useEffect(() => { // an approval saved during a stop says so
    const onStopped = (e: Event) => say('ok', `Saved. ${(e as CustomEvent<string>).detail}`)
    window.addEventListener(STOPPED_EVENT, onStopped)
    return () => window.removeEventListener(STOPPED_EVENT, onStopped)
  }, [say])

  const ctx = useMemo<ProjectCtx>(() => ({ pid, detail: detail.data, detailError: detail.error, reload: detail.reload, tick, addNote, notesSaved, notesChanged }), [pid, detail.data, detail.error, detail.reload, tick, addNote, notesSaved, notesChanged])
  const d = detail.data
  // Before the signature a project takes no write, so its pages give way to one line and the way back; notes and
  // the audit trail still work. This project's own detail decides; the overview only stands in until it arrives.
  const unsigned = pid ? (d?.id === pid ? d.unsigned : ov?.unsigned) : null
  // A signature in another window sends no event here: the overview, read every few seconds, is what tells.
  useEffect(() => { if (d?.id === pid && d?.unsigned && ov && !ov.unsigned) detail.reload() }, [overview]) // eslint-disable-line react-hooks/exhaustive-deps
  const keeps = useMatch('/p/:pid/notes')
  const audit = useMatch('/p/:pid/audit')
  const inboxQ = useAsync(() => (pid ? api.inbox(pid) : Promise.resolve(null)), [pid], tick)
  const inboxCount = pid ? inboxQ.data?.open ?? 0 : 0
  const inboxBlocking = pid ? inboxQ.data?.blocking ?? 0 : 0
  const chatCount = pid ? inboxQ.data?.proposals.filter((a) => a.card && a.status === 'open').length ?? 0 : 0
  const approvalsCount = ov?.pending_approvals ?? 0
  const base = navPid ? `/p/${navPid}` : '/'
  const phaseName = d ? d.phases.find((p) => p.id === d.current_phase)?.name ?? d.current_phase : ov?.phase
  const name = d?.name ?? ov?.name
  const waiting = (pid ? (ov ? [ov] : []) : overview?.projects ?? [])
    .reduce((n, p) => n + (p.waiting_approvals ?? p.pending_approvals) + (p.waiting_questions ?? 0) + (p.waiting_proposals ?? 0), 0)
  const sayError = (text: string) => say('err', text)
  const changed = () => { detail.reload(); refresh() }
  const themes = (words?: boolean) => (
    <div className="seg2" role="group" aria-label="Theme">
      <button aria-pressed={theme === 'neon'} onClick={() => theme !== 'neon' && toggleTheme()} title="Stage theme (dark)" aria-label="Stage theme"><Icon name="zap" />{words && 'Stage'}</button>
      <button aria-pressed={theme === 'jacket'} onClick={() => theme !== 'jacket' && toggleTheme()} title="Jacket theme (denim, light)" aria-label="Jacket theme"><Icon name="needle" />{words && 'Jacket'}</button>
    </div>
  )
  const sandbox = overview?.sandbox && !overview.sandbox.ok && overview.sandbox.message
    ? <div className="sandbox-warn" role="alert"><Icon name="lock" />{overview.sandbox.message}</div> : null

  const links: [string, string, string, string, string?][] = [
    ['', 'home', 'Home', 'Project home'],
    ['chat', 'msg', 'Chat', 'Talk to the lead'],
    ['approvals', 'ticket', 'Approvals', 'Backstage passes'],
    ['questions', 'mic', 'Open questions', 'Your answers'],
    ['inbox', 'mic', 'PO inbox', 'Setlist questions'],
    ['discovery', 'msg', 'Discovery', 'Soundcheck'],
    ['design', 'image', 'Design', 'Album art'],
    ['crew', 'users', 'Crew', 'The band'],
    ['compare', 'compare', 'Compare', 'Side by side'],
    ['time', 'activity', 'Time', 'Stage time'],
    ['reviews', 'trophy', 'Reviews', 'The verdict'],
    ['roadmap', 'list', 'Roadmap', 'The setlist order'],
    ['notes', 'pen', 'Notes', 'Scribbles'],
    ['outcomes', 'play', 'Outcomes', 'The live show'],
    ['runs', 'activity', 'Runs', 'Sets'],
    ['gates', 'sliders', 'Gates', 'Crowd control'],
    ['audit', 'scroll', 'Audit', 'The paper trail'],
  ]

  return (
    <PC.Provider value={ctx}>
      <Sprite />
      <div className="app">
        <aside className={`side ${menu ? 'open' : ''}`} id="side" aria-label="Main"
          onClick={(e) => { if ((e.target as HTMLElement).closest('a')) setMenu(false) }}>
          <Link to="/" className="brand" aria-label="moshpit, all projects"><Logo width={200} /></Link>
          <div>
            <h4>Projects <span title="Switch project">(tour dates)</span></h4>
            <div className="projs">
              <NavLink to="/" end className={({ isActive }) => `proj-i ${isActive ? 'on' : ''}`}><Icon name="home2" /><span className="nm">All projects</span></NavLink>
              {overview?.projects.map((p) => (
                <NavLink key={p.id} to={`/p/${p.id}`} className={() => `proj-i ${p.id === pid ? 'on' : ''}`} title={`${p.name}: ${p.pending_approvals} waiting for you`}>
                  <span className="nm">{p.name}</span>
                  {p.pending_approvals > 0 ? <span className="badge" aria-label={`${p.pending_approvals} approvals waiting`}>{p.pending_approvals}</span> : <span className="badge quiet" aria-label="no approvals waiting">0</span>}
                </NavLink>
              ))}
              <Link to="/new" className="proj-i" style={{ color: 'var(--text-2)' }}><Icon name="plus" /><span className="nm">New project</span></Link>
            </div>
          </div>
          <nav className="nav" aria-label={navPid ? `Project ${navPid}` : 'Project'}>
            <h4>{navPid ? overview?.projects.find((p) => p.id === navPid)?.name ?? navPid : 'No project yet'}</h4>
            {links.map(([to, icon, label, fun]) => (
              <NavLink key={to} to={to ? `${base}/${to}` : base} end={!to} title={`${label} (${fun})`}
                className={({ isActive }) => (navPid && (to ? isActive || (to === 'roadmap' && loc.pathname === `${base}/round`) : loc.pathname === base) ? 'on' : '')}
                onClick={(e) => { if (!navPid) { e.preventDefault(); nav(to === 'notes' ? '/notes' : '/new') } }}>
                <Icon name={icon} />{label}
                {to === 'notes' && !!noteCount && <span className="badge quiet">{noteCount}</span>}
                {to === 'chat' && chatCount > 0 && <span className="badge" aria-label={`${chatCount} open proposals`}>{chatCount}</span>}
                {to === 'approvals' && approvalsCount > 0 && <span className="badge">{approvalsCount}</span>}
                {to === 'inbox' && inboxCount > 0 && <span className="badge" aria-label={`${inboxCount} open${inboxBlocking ? `, ${inboxBlocking} blocking` : ''}`} title={inboxBlocking ? `${inboxBlocking} blocking an agent` : undefined}>{inboxCount}</span>}
              </NavLink>
            ))}
          </nav>
          <div className="grow" />
          {ON_COMPUTER
            ? <nav className="nav" aria-label="This computer"><NavLink to="/phones" className={({ isActive }) => (isActive ? 'on' : '')} title="Use moshpit on your phone"><Icon name="phone" />Phones</NavLink></nav>
            : <SignOut onError={(text) => say('err', text)} />}
          <div className="foot">Full metal control room.<br />This computer and signed-in phones.{overview?.version && <><br /><span className="ver">moshpit v{overview.version}</span></>}</div>
        </aside>

        {menu && <div className="side-scrim" onClick={() => setMenu(false)} aria-hidden="true" />}
        <div className="main" style={{ minWidth: 0 }}>
          {!phone && <header ref={bar} className={`top${sandbox ? ' warn' : ''}`}>
            <span className="ttl">{name ?? (loc.pathname === '/new' ? 'New project' : 'All projects')}</span>
            <span className={`chip ${running ? 'live' : ''}`} title="Agents now. Idle: never ran, or its run waits for a message."><Icon name="zap" />{agentWords(counted)}</span>
            <span className="grow" />
            {canNote && <button className="btn btn-line btn-sm nbtn" onClick={addNote}><Icon name="pen" />Add note</button>}
            <div className="tools">
              <Meter seats={meter} />
              <button className="btn btn-kill btn-sm" onClick={() => setKillAsk(true)} title="Pause all: stop every live run in every project" disabled={!overview}>
                <Icon name="power" />Kill the amps
              </button>
              {themes()}
            </div>
            {/* the project's chips keep their own row at a fixed height — before the detail arrives, after it and
                after a failed load — so a late answer grows nothing under a pointer already aimed at a row below:
                after the controls, so the bar keeps its shape and the chips' row stands below it; see .chiprow in
                app.css and tests/test_ui_header_shift.py */}
            {pid && (
              <span className="chiprow">
                {d && <span className="chip" tabIndex={0} title={`${PHASE_FUN[d.current_phase] ?? ''} (${phaseName})`}><Icon name="map" />{phaseName}
                  <span className="hc" role="tooltip"><b>{PHASE_FUN[d.current_phase] ?? phaseName}</b><br />Current phase: {phaseName}.</span></span>}
                {d?.seat_waiting && <span className="chip" title={d.seat_waiting}><Icon name="user" />Claude seat: not accepted yet</span>}
                {d?.seat_owner && !d.seat_waiting && <span className="chip" title="Every agent of this project runs on this person's Claude seat"><Icon name="user" />Claude seat: {d.seat_owner.name}</span>}
                {d?.seats && !d.config_error && <span className="chip" tabIndex={0} aria-label="Project seats"><Icon name="users" />Seats
                  <span className="hc seats" role="tooltip"><b>Project seats</b>
                    {SEAT_ORDER.map((s) => <span key={s} className="seat-row" data-seat={s}><span>{SEAT_LABEL[s]}</span> {holderText(d.seats![s])}</span>)}</span></span>}
                {d?.seats && !d.config_error && !d.seats.label.kind && <span className="chip" title={`Nobody is set as the project owner yet. Nothing is blocked. To set one, add this to integrations.yaml in the moshpit data folder, under ${pid}: seats: {label: {kind: human, name: Your name}}`}><Icon name="user" />Project owner not set</span>}
                {d && !unsigned && <ModeChip pid={pid!} autonomy={d.autonomy} onChanged={changed} onError={sayError} />}
              </span>
            )}
            {sandbox}
          </header>}
          {/* a phone has no bar: the project's name heads its pages (its home page says it itself) */}
          {phone && pid && (!home || unsigned) && name && <div className="ptitle">{name}</div>}
          {phone && sandbox}
          {d?.stopped && (
            <div className="note" role="status" style={{ margin: '12px 16px 0', display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 12 }}>
              <span style={{ flex: '1 1 220px' }}><Icon name="power" /> {d.stopped}</span>
              {!unsigned && <button className="btn btn-go" onClick={startLead} disabled={starting}>Start the lead</button>}
            </div>
          )}
          {d?.config_error && <div className="errbox" role="alert" style={{ margin: '12px 16px 0' }}><Icon name="alert" /><div>{d.config_error}</div></div>}
          {d?.gates_uncommitted && <div className="errbox" role="alert" style={{ margin: '12px 16px 0' }}><Icon name="alert" /><div>{d.gates_uncommitted}</div></div>}
          {d?.push_note && <div className="note" role="note" style={{ margin: '12px 16px 0' }}>{d.push_note}</div>}
          {d?.model_note && <div className="note" role="note" style={{ margin: '12px 16px 0' }}>{d.model_note}</div>}
          {d?.review_note && <div className="note" role="note" style={{ margin: '12px 16px 0' }}>{d.review_note}</div>}
          <main className="content">
            {held && <Loading text="Loading the project" />}
            {unsigned && !held && (
              <div className="note" role="note" style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 12, marginBottom: 14 }}>
                <span style={{ flex: '1 1 220px' }}>This project is not signed yet.</span>
                <Link className="btn btn-go" to={`/attach/${unsigned}`}>Go back to what moshpit read</Link>
              </div>
            )}
            {/* mounted while held, so that the page's own data loads meanwhile: it has no height and cannot be hit */}
            <div className={held ? 'page-held' : 'page'}>{(!unsigned || keeps || audit) && <Outlet />}</div>
          </main>
        </div>
      </div>
      {canNote && !(phone && controls) && <button className="fab" aria-label="Add note" onClick={addNote}><Icon name="pen" /></button>}
      {phone && (
        <PhoneStrip open={controls} setOpen={setControls} canKill={!!overview} onKill={() => setKillAsk(true)}
          counts={`${running} running${waiting ? `, ${waiting} ${waiting === 1 ? 'waits' : 'wait'} for you` : ''}`}
          mode={pid && d && !unsigned ? { pid, autonomy: d.autonomy, onChanged: changed, onError: sayError } : undefined}>
          {d && <div className="panel-row"><b>Phase</b><span>{phaseName}</span></div>}
          <div className="panel-row stack"><b>Plan usage</b><Meter seats={meter} detailed /></div>
          {(d?.seat_owner || d?.seat_waiting) && <div className="panel-row"><b>Claude seat</b><span>{d.seat_waiting ? 'not accepted yet' : d.seat_owner!.name}</span></div>}
          {d?.seats && !d.config_error && <details className="panel-seats"><summary className="panel-row"><b>Project seats</b><span>{SEAT_ORDER.filter((s) => d.seats![s].kind).length} of {SEAT_ORDER.length} set</span></summary>
            {SEAT_ORDER.map((s) => <div key={s} className="panel-row" data-seat={s}><span>{SEAT_LABEL[s]}</span><span>{holderText(d.seats![s])}</span></div>)}
            {!d.seats.label.kind && <p>Project owner not set. Nothing is blocked. To set one, add this to integrations.yaml in the moshpit data folder, under {pid}: <code>{'seats: {label: {kind: human, name: Your name}}'}</code></p>}</details>}
          <div className="panel-row"><b>Theme</b>{themes(true)}</div>
        </PhoneStrip>
      )}
      {noting && <NoteDialog pid={noting.pid} page={noting.page} count={noteCount} onClose={closeNote} onSaved={noteSaved} />}
      {/* any tap on the menu closes the panel, the link of the page you are on too: that one changes no address */}
      <nav className="tabbar" aria-label="Quick links" onClick={() => setControls(false)}>
        {([['', 'home', 'Home'], ['chat', 'msg', 'Chat'], ['approvals', 'ticket', 'Passes'], ['inbox', 'mic', 'Inbox']] as const).map(([to, icon, label]) => (
          <NavLink key={to} to={to ? `${base}/${to}` : base} end={!to}
            className={({ isActive }) => (navPid && (to ? isActive : loc.pathname === base) ? 'on' : '')}
            onClick={(e) => { if (!navPid) { e.preventDefault(); nav('/new') } }}>
            <Icon name={icon} />{label}
            {to === 'chat' && chatCount > 0 && <span className="badge" aria-label={`${chatCount} open proposals`}>{chatCount}</span>}
            {to === 'approvals' && approvalsCount > 0 && <span className="badge" aria-label={`${approvalsCount} approvals waiting`}>{approvalsCount}</span>}
            {to === 'inbox' && inboxCount > 0 && <span className="badge" aria-label={`${inboxCount} open`}>{inboxCount}</span>}
          </NavLink>
        ))}
        <button ref={menuBtn} onClick={() => setMenu((v) => !v)} aria-expanded={menu} aria-controls="side"><Icon name="menu" />More</button>
      </nav>
      {killAsk && (
        <Confirm danger title="Kill the amps?" ok="Stop all runs" onOk={kill} onCancel={() => setKillAsk(false)}
          text={<>This stops every live and queued run in every project (agents now: {agentWords(overview?.projects ?? [], true)}). Work in progress is saved in its branch. You can start runs again later.</>} />
      )}
      {toast && <Toast text={toast.text} kind={toast.kind} n={toast.n} onDone={() => setToast(null)} />}
    </PC.Provider>
  )
}
