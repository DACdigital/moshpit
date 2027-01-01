import { Fragment, useEffect, useMemo, useRef, useState, type MouseEvent } from 'react'
import { Link, Navigate, useLocation, useNavigate, useParams } from 'react-router-dom'
import { api, type RoleUsage, type RunEvent } from '../api'
import { useAsync, useInterval, useProjectEvents } from '../hooks'
import { Avatar, Icon, RoleTag, specFor, stateOf } from '../lib/avatar'
import { useProject } from '../Shell'
import { Confirm, Empty, ErrorBox, Guard, Loading, PageHead, Time, useAction } from '../ui'
import { ShownFindings } from './Findings'

export default function Runs() {
  const { pid, detail, tick } = useProject()
  const q = useAsync(() => api.runs(pid!), [pid], tick)
  const u = useAsync(() => api.usageRoles(pid!), [pid], tick)
  const left = (useLocation().state as { left?: string } | null)?.left // the queued run a stop took from its page
  if (!pid) return <Navigate to="/" replace />
  const items = q.data?.items ?? []
  return (
    <>
      <PageHead title="Runs" sub="Sets: every agent session" />
      {left && <p role="status" className="note">Stop taken. Run {left} left the queue.</p>}
      <Guard loading={q.loading} error={q.error} what="runs">
        {items.length === 0 ? (
          <Empty icon="activity" title="No sets played yet">A run is one agent working on one task. Runs show up here with a live log once you send work to the crew from your move card on the project home.</Empty>
        ) : (
          <div className="card" style={{ padding: 6 }}>
            <table className="t">
              <thead><tr><th>Run</th><th>Agent</th><th>State</th><th>Mode</th><th className="num">Context</th><th className="num">Calls</th><th className="num">In</th><th className="num">Out</th><th className="num">Avg ctx</th><th className="num">Max ctx</th><th className="num">Tok/s</th><th>Started</th></tr></thead>
              <tbody>
                {items.map((r) => {
                  const ag = detail?.agents.find((a) => a.id === r.agent_id)
                  const role = detail?.roles.find((x) => x.id === ag?.role_id)
                  const state = r.state || r.status
                  return (
                    <tr key={r.id}>
                      <td><Link to={`/p/${pid}/runs/${encodeURIComponent(r.id)}`}><code>{r.id}</code></Link>
                        {r.task_id && <div><Link to={`/p/${pid}/outcomes?task=${encodeURIComponent(r.task_id)}`}>{r.task_id}</Link></div>}</td>
                      <td><div className="row">{ag && <Avatar spec={specFor(role, ag)} size={28} />}<span>{ag?.stage_name ?? r.agent_id}</span>{role && <RoleTag role={role} />}</div></td>
                      <td><span className={`pill ${state === 'running' ? 'cyan' : state === 'failed' ? 'bad' : state === 'queued' || state === 'stale' ? 'warn' : ''}`}>{state}{r.position ? ` #${r.position}` : ''}</span>{r.silent && <div className="muted" style={{ fontSize: 12 }}>{r.silent}</div>}</td>
                      <td>{r.mode ?? ''}</td>
                      <td className="num">{r.context_label ?? (r.context_used != null ? `${ctxPct(r.context_used)}%` : '')}{r.context_age_s != null && <div className="muted" style={{ fontSize: 12 }}>{lastSeen(r.context_age_s)}</div>}</td>
                      <td className="num">{r.calls ?? ''}</td>
                      <td className="num">{r.tokens_in != null ? kn(r.tokens_in) : ''}</td>
                      <td className="num">{r.tokens_out != null ? kn(r.tokens_out) : ''}</td>
                      <td className="num">{r.avg_context != null ? kn(r.avg_context) : ''}</td>
                      <td className="num">{r.max_context != null ? kn(r.max_context) : ''}</td>
                      <td className="num">{r.tokens_per_s != null ? r.tokens_per_s.toFixed(1) : ''}</td>
                      <td><Time ts={r.started_at} /></td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
            {items.some((r) => ['running', 'waiting', 'paused'].includes(r.state ?? '')) && <p className="muted" style={{ fontSize: 12.5, margin: '8px 10px' }}>A working run shows its figures so far. Output tokens may be low until the turn ends.</p>}
          </div>
        )}
      </Guard>
      <UsageByRole u={u.data} />
    </>
  )
}

const kn = (n: number) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}k` : String(n))

function UsageByRole({ u }: { u?: RoleUsage | null }) {
  if (!u || (u.roles.length === 0 && !(u.warnings || []).length)) return null
  const flag = (ok: boolean) => <span className={`pill ${ok ? 'cyan' : 'bad'}`}>{ok ? 'ok' : 'over'}</span>
  return (
    <div className="card" style={{ padding: 6, marginTop: 16 }}>
      <h3 style={{ margin: '8px 10px' }}>Usage by role</h3>
      {(u.warnings || []).map((w, i) => (
        <div key={i} className="note warn-note" style={{ margin: '8px 10px' }}>{w}</div>
      ))}
      {u.roles.length > 0 && (
        <table className="t">
          <thead><tr><th>Role</th><th className="num">Runs</th><th className="num">Calls</th><th className="num">In</th><th className="num">Out</th><th className="num">Cache</th><th className="num">Avg ctx</th><th className="num">Max ctx</th><th className="num">Share</th></tr></thead>
          <tbody>
            {u.roles.map((r) => (
              <tr key={r.role}><td>{r.role}</td><td className="num">{r.runs}</td><td className="num">{r.calls}</td><td className="num">{kn(r.input)}</td><td className="num">{kn(r.output)}</td><td className="num">{kn(r.cache_read + r.cache_write)}</td><td className="num">{kn(r.avg_context)}</td><td className="num">{kn(r.max_context)}</td><td className="num">{Math.round(r.share * 100)}%</td></tr>
            ))}
          </tbody>
        </table>
      )}
      <p className="muted" style={{ fontSize: 12.5, margin: '8px 10px' }}>
        Lead share below workers {flag(u.lead_share_ok)} Lead avg context under {kn(u.lead_avg_context_max)}{u.lead_avg_context != null ? ` (now ${kn(u.lead_avg_context)})` : ''} {flag(u.lead_avg_context_ok)}
      </p>
    </div>
  )
}

const ctxPct = (u: number) => Math.round(u <= 1 ? u * 100 : u)
// a reading of a run that is not live is a past value: say how old it is
const lastSeen = (s: number) => (s < 90 ? 'last seen just now' : s < 5400 ? `last seen ${Math.round(s / 60)} min ago` : `last seen ${Math.round(s / 3600)} h ago`)

// a step that takes longer than this is warned about: it may be stuck
const OVER_S = 300
// plumbing records: what the runtime reports about itself, not a step the agent works on. They stay in the log,
// but they are not "doing now" and they do not end a step's duration.
const BOOKKEEPING = new Set(['system', 'usage', 'rate_limit', 'turn_end'])

/** The time of a step ("14:32:05", local). Text that is not a date gives ''. */
function clockOf(ts?: string | null): string {
  if (!ts) return ''
  const d = new Date(ts)
  if (Number.isNaN(d.getTime())) return ''
  const p = (n: number) => String(n).padStart(2, '0')
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}

/** A duration in seconds as a short label: "45s", "5m", "5m 5s", "1h 2m". */
function durLabel(total: number): string {
  const s = Math.max(0, Math.round(total))
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  if (s < 3600) return s % 60 ? `${m}m ${s % 60}s` : `${m}m`
  return `${Math.floor(m / 60)}h ${m % 60}m`
}

/** One row of the log: an event, for a tool call its result when one has arrived, and the index of the event that
 * ends the row's time (none while it has not ended). */
type LogRow = { e: RunEvent; result?: RunEvent; end?: number }

/** The tool a call names. */
const toolName = (e: RunEvent): string => String(e.payload?.name ?? e.payload?.tool ?? 'tool')

/** The call's input as text: a string as it is, anything else as JSON. */
function toolInput(e: RunEvent): string {
  const p = e.payload?.input
  return typeof p === 'string' ? p : p ? JSON.stringify(p) : ''
}

/** What a result says: its text, or the payload when it carries none. */
const resultText = (e: RunEvent): string => {
  const p = e.payload || {}
  return String(p.text ?? p.content ?? p.summary ?? JSON.stringify(p))
}

/** A result the adapter reports as failed: visible without opening the row. */
const resultFailed = (e: RunEvent): boolean => e.payload?.ok === false

/** The first line of text that is not blank, capped: the one-line preview a collapsed tool row shows. */
function short(t: string, cap = 160): string {
  const s = (t.split('\n').find((l) => l.trim()) ?? '').trim()
  return s.length > cap ? `${s.slice(0, cap)}…` : s
}

/** Pair tool calls with their results, in order: one row per call. A call and its result are paired by id when both
 * carry one — parallel calls and results may interleave — and otherwise by the next step when neither carries one. */
function pairRows(events: RunEvent[]): LogRow[] {
  const pair = new Map<number, number>()
  const taken = new Set<number>()
  events.forEach((e, i) => {
    if (e.kind !== 'tool_call' || e.payload?.id == null) return
    for (let j = i + 1; j < events.length; j++) {
      const r = events[j]
      if (r.kind === 'tool_result' && !taken.has(j) && r.payload?.id === e.payload.id) {
        pair.set(i, j)
        taken.add(i)
        taken.add(j)
        break
      }
    }
  })
  events.forEach((e, i) => {
    if (e.kind !== 'tool_call' || taken.has(i)) return
    let j = i + 1
    while (j < events.length && BOOKKEEPING.has(events[j].kind)) j++
    const r = j < events.length ? events[j] : undefined
    if (r && r.kind === 'tool_result' && !taken.has(j) && (e.payload?.id == null || r.payload?.id == null)) {
      pair.set(i, j)
      taken.add(i)
      taken.add(j)
    }
  })
  // the index of the next real step after each event: records do not end a step
  const next: (number | undefined)[] = []
  for (let n = events.length - 1, step: number | undefined; n >= 0; n--) {
    next[n] = step
    if (!BOOKKEEPING.has(events[n].kind)) step = n
  }
  // the calls still out: their results, or the end of their turn, close them
  const callOf = new Map([...pair].map(([i, j]) => [j, i]))
  const out = new Set<number>()
  const last = new Set<number>() // results that leave no call out
  const cut = new Map<number, number>() // call without a result -> the turn end that closed it
  events.forEach((e, n) => {
    const call = callOf.get(n)
    if (e.kind === 'tool_call') out.add(n)
    else if (call != null) {
      out.delete(call)
      if (out.size === 0) last.add(n)
    } else if (e.kind === 'turn_end') {
      out.forEach((i) => cut.set(i, n))
      out.clear()
    }
  })
  const rows: LogRow[] = []
  events.forEach((e, i) => {
    if (callOf.has(i)) return // consumed as someone's result
    const j = pair.get(i)
    // an answered call runs to the next step; with other calls still out, the wait from here is theirs
    if (j != null) rows.push({ e, result: events[j], end: last.has(j) ? next[j] : j })
    // a call waits for its own result, whatever lands after it
    else rows.push({ e, end: e.kind === 'tool_call' ? cut.get(i) : next[i] })
  })
  return rows
}

/** How long a row took, and whether it still counts up: a row that has not ended counts up on a live run and ends
 * with a finished one. No seconds for a record, or when the timestamps do not say. */
function rowSpan(events: RunEvent[], row: LogRow, live: boolean, nowMs: number, endedAt?: string | null): { secs: number | null; ticking: boolean } {
  if (BOOKKEEPING.has(row.e.kind)) return { secs: null, ticking: false }
  const ticking = row.end == null && live
  const start = Date.parse(row.e.ts)
  const end = row.end != null ? Date.parse(events[row.end].ts) : live ? nowMs : Date.parse(endedAt ?? '')
  const secs = (end - start) / 1000
  return { secs: Number.isNaN(secs) ? null : secs, ticking }
}

function line(e: RunEvent): string {
  const p = e.payload || {}
  switch (e.kind) {
    case 'assistant': return String(p.text ?? '')
    case 'tool_call': return `${p.name ?? p.tool ?? 'tool'} ${typeof p.input === 'string' ? p.input : p.input ? JSON.stringify(p.input) : ''}`.slice(0, 600)
    case 'tool_result': return String(p.text ?? p.content ?? p.summary ?? JSON.stringify(p)).slice(0, 600)
    case 'question': return String(p.question ?? (p.questions ? JSON.stringify(p.questions) : ''))
    case 'error': return String(p.message ?? p.error ?? JSON.stringify(p))
    case 'system': {
      const ev = String(p.event ?? '')
      if (ev === 'chat_delivered') return 'chat message taken by the agent'
      if (ev === 'message_queued') return `message queued (${p.id}): ${p.text}`
      if (ev === 'message_delivered') return `queued message delivered (${((p.ids as string[]) ?? []).join(', ')})`
      if (ev === 'message_withdrawn') return `queued message ${p.id} dropped: ${p.why === 'redirect' ? 'the redirect failed, send it again' : 'the agent already has it'}`
      if (ev === 'messages_undelivered') return `run ended with ${((p.messages as unknown[]) ?? []).length} undelivered message(s)`
      if (ev === 'message_carried') return `queued message(s) carried to the next session (${((p.ids as string[]) ?? []).join(', ')})`
      if (ev === 'team_findings_shown') return `shared findings shown to the builder: ${((p.ids as string[]) ?? []).join(', ')}`
      return JSON.stringify(p).slice(0, 400)
    }
    case 'permission_request':
      if (p.asked_by) return `${p.input?.command}: the accepted test command, asked because of ${p.asked_by}`
      if (p.own_restore) return `${p.input?.command}: ran without a card, it only undoes an uncommitted change in the task folder`
      if (!p.accepted_test) return JSON.stringify(p).slice(0, 400)
      return `${p.input?.command}: ran without a card, it is the accepted test command`
    case 'turn_end': return `turn ended${p.reason ? `: ${p.reason}` : ''}`
    case 'usage': return `usage ${p.context_used != null ? `context ${ctxPct(Number(p.context_used))}%` : JSON.stringify(p)}`.slice(0, 200)
    default: return JSON.stringify(p).slice(0, 400)
  }
}

/** The progress record one model call of a running turn leaves: a number to show, not a step. */
const isCallUsage = (e: RunEvent): boolean => e.kind === 'system' && e.payload?.event === 'call_usage'

type Tokens = { input: number; output: number; cache: number }

const tokensOf = (e: RunEvent): Tokens => ({
  input: Number(e.payload?.tokens_in) || 0,
  output: Number(e.payload?.tokens_out) || 0,
  cache: (Number(e.payload?.cache_read) || 0) + (Number(e.payload?.cache_write) || 0),
})

/** What a run has done so far. A finished turn counts by its `usage` event; the calls of the running turn count by
 * their own records until that total, or the turn's end, takes their place, and not at all once the run is over.
 * `tokens` is null when nothing told a number: a runtime that reports none writes zeros, which are not a count. */
function runNumbers(events: RunEvent[], live: boolean) {
  let tools = 0
  let calls = 0
  const told: Tokens[] = []
  const running = new Map<string, Tokens>()
  for (const e of events) {
    if (e.kind === 'tool_call') tools += 1
    else if (isCallUsage(e)) running.set(String(e.payload.call), tokensOf(e))
    else if (e.kind === 'usage') {
      calls += Number(e.payload?.calls) || 0
      told.push(tokensOf(e))
      running.clear()
    } else if (e.kind === 'turn_end') running.clear()
  }
  if (live) {
    calls += running.size
    told.push(...running.values())
  }
  const sum = told.reduce((a, t) => ({ input: a.input + t.input, output: a.output + t.output, cache: a.cache + t.cache }),
    { input: 0, output: 0, cache: 0 })
  return { tools, calls, tokens: sum.input + sum.output + sum.cache > 0 ? sum : null }
}

/** A click that works with text rather than the row: inside the opened text, or ending a selection. */
function selecting(click: MouseEvent<HTMLElement>): boolean {
  if ((click.target as HTMLElement).closest('.tool-in, .tool-res')) return true
  return window.getSelection()?.isCollapsed === false
}

export function RunView() {
  const { pid, detail } = useProject()
  const { rid } = useParams()
  const [events, setEvents] = useState<RunEvent[]>([])
  const [follow, setFollow] = useState(true)
  const [msg, setMsg] = useState('')
  const [stopAsk, setStopAsk] = useState(false)
  const [stopTaken, setStopTaken] = useState('') // the run whose stop the server took: a starting run ends only once up
  const act = useAction()
  const navigate = useNavigate()
  const log = useRef<HTMLDivElement>(null)
  // a poll must not start while a run request is in flight: a new request discards the previous one, so against a
  // slow answer every poll would discard it and the page would never load
  const busy = useRef(false)
  const q = useAsync(() => { busy.current = true; return api.run(pid!, rid!).finally(() => { busy.current = false }) }, [pid, rid])
  useEffect(() => { setEvents(q.data?.events ?? []) }, [q.data])
  // rows the person opened, keyed by run and the call's seq: they stay open while new events arrive and replace
  // the list, and another run shown by this page starts closed
  const [openRows, setOpenRows] = useState<Set<string>>(new Set())
  const toggleRow = (seq: number) => setOpenRows((cur) => {
    const next = new Set(cur)
    const key = `${rid}/${seq}`
    if (next.has(key)) next.delete(key)
    else next.add(key)
    return next
  })
  const steps = useMemo(() => events.filter((e) => !isCallUsage(e)), [events]) // what the log shows
  const rows = useMemo(() => pairRows(steps), [steps])
  useProjectEvents(pid, (e) => {
    // run events carry seq and their real kind (assistant, tool_call, ...); project events do not
    if (e.run_id !== rid || typeof e.seq !== 'number') return
    const ev: RunEvent = { seq: e.seq, ts: String(e.ts ?? ''), kind: e.kind, payload: e.payload || {} }
    setEvents((cur) => (cur.some((x) => x.seq === ev.seq) ? cur : [...cur, ev].sort((x, y) => x.seq - y.seq)))
  }, rid)
  useEffect(() => { if (follow && log.current) log.current.scrollTop = log.current.scrollHeight }, [events, follow])
  const run = q.data
  const ag = detail?.agents.find((a) => a.id === run?.agent_id)
  const role = detail?.roles.find((x) => x.id === ag?.role_id)
  const queued = useMemo(() => {
    const open = new Set<string>()
    for (const e of events) {
      if (e.kind !== 'system') continue
      const p = e.payload || {}
      if (p.event === 'message_queued') open.add(String(p.id))
      else if (p.event === 'message_delivered') ((p.ids as string[]) ?? []).forEach((i) => open.delete(i))
      else if (p.event === 'message_withdrawn') open.delete(String(p.id))
      else if (p.event === 'message_carried') ((p.ids as string[]) ?? []).forEach((i) => open.delete(i))
      else if (p.event === 'messages_undelivered') open.clear()
    }
    return open.size
  }, [events])
  const ghost = run?.state === 'stale' // the database says running; no process is behind it
  const live = !ghost && (run?.status === 'running' || run?.state === 'running' || run?.state === 'waiting')
  const state = run?.state ?? run?.status
  const { tools, calls, tokens } = useMemo(() => runNumbers(events, live), [events, live])
  // a paused, waiting or queued run is not working; nor is a live run whose agent waits (idle, at a gate) or is
  // paused (waiting for the PO). A held run names its state, shows no amber, and nothing counts up.
  const held = state === 'waiting' || state === 'paused' || state === 'queued'
    || (live && (ag?.status === 'waiting' || ag?.status === 'paused'))
  // a paused agent's step says why (the PO question), also when the run itself is only "paused" after its agent
  const why = state === 'running' || (state === 'paused' && ag?.status === 'paused')
  const label = run?.silent ? `running, ${run.silent}` : held ? ((why ? (ag?.step?.trim() || ag?.status) : state) ?? undefined) : 'Doing now'
  // useAsync keeps the last error until the next success: with data on screen, a failed refresh means the page is
  // stale — the timer stops and the pinned line says so instead of counting an elapsed time it cannot trust
  const stale = run != null && q.error != null
  // while the run is live the pinned "doing now" line and the current step count up every second
  const [now, setNow] = useState(() => Date.now())
  useInterval(() => { if (live && !stale) setNow(Date.now()) }, 1000)
  const ctx = useMemo(() => {
    const u = run?.context_used ?? [...events].reverse().find((e) => e.kind === 'usage' && e.payload?.context_used != null)?.payload.context_used
    return u == null ? null : ctxPct(Number(u))
  }, [run, events])
  // the run can end while the page is open without emitting an event (a crash emits none): refresh it, so the
  // pinned line stops counting when the run is done
  const done = run != null && (run.status === 'finished' || run.status === 'failed' || run.status === 'interrupted')
  useInterval(() => { if (!done && !busy.current) q.reload() }, 3000)
  if (!pid || !rid) return <Navigate to="/" replace />
  // resuming is a new run on the same session: the page moves to it
  const resume = async () => { const r = await act.run(() => api.runResume(pid, rid)); if (r) navigate(`/p/${pid}/runs/${r.id}`) }
  const send = async () => { const t = msg.trim(); if (!t) return; if (await act.run(() => api.runMessage(pid, rid, t)) !== undefined) setMsg('') }
  const redirect = async () => { const t = msg.trim(); if (!t) return; if (await act.run(() => api.runRedirect(pid, rid, t)) !== undefined) setMsg('') }
  // what the agent does now: the last real step it sent; records are not work and do not restart its timer.
  // The elapsed time counts from when that step arrived.
  const work = events.filter((e) => !BOOKKEEPING.has(e.kind))
  const last = work[work.length - 1]
  const since = last?.ts ?? run?.started_at
  const nowSecs = live && since && !Number.isNaN(Date.parse(since)) ? (now - Date.parse(since)) / 1000 : null
  return (
    <>
      <PageHead title={`Run ${rid}`} sub={run ? `${run.state ?? run.status}` : ''}>
        <Link to={`/p/${pid}/runs`} className="btn btn-line btn-sm">All runs</Link>
      </PageHead>
      {/* "Could not load the run" is for a first load that failed: with data on screen, a failed refresh changes nothing */}
      <Guard loading={q.loading && !run} error={run ? undefined : q.error} what="the run">
        {run && (
          <div className="disc" style={{ gridTemplateColumns: 'minmax(0,8fr) minmax(260px,3fr)' }}>
            <div className="stack">
              {live && (
                <div className={`nowline${!held && nowSecs != null && nowSecs > OVER_S ? ' warn' : ''}`} aria-label={label}>
                  <span className="lbl">{label}</span>
                  <span className="act">{last ? `${last.kind} · ${line(last)}` : 'No output yet. The log fills as the agent works.'}</span>
                  {stale ? <b className="el">not updating</b> : !held && nowSecs != null && <b className="el">{durLabel(nowSecs)}</b>}
                </div>
              )}
              <div className="runlog" ref={log} tabIndex={0} aria-label="Run log" aria-live="polite" onScroll={(e) => { const t = e.currentTarget; setFollow(t.scrollTop + t.clientHeight >= t.scrollHeight - 30) }}>
                {steps.length === 0 && <div className="muted">No output yet. The log fills as the agent works.</div>}
                {rows.map((row) => {
                  const e = row.e
                  const { secs, ticking } = rowSpan(steps, row, live, now, run?.ended_at)
                  const over = !held && secs != null && secs > OVER_S
                  // a tool call and its result are one row, collapsed to a single line until it is opened
                  const isTool = e.kind === 'tool_call'
                  const open = isTool && openRows.has(`${rid}/${e.seq}`)
                  const failed = row.result != null && resultFailed(row.result)
                  const input = toolInput(e)
                  const full = row.result != null ? resultText(row.result) : ''
                  const preview = short(row.result != null ? full : input)
                  return (
                    <div key={e.seq}
                      className={`ev ${e.kind}${isTool ? ' toolrow' : ''}${open ? ' open' : ''}`}
                      role={isTool ? 'button' : undefined} tabIndex={isTool ? 0 : undefined}
                      aria-expanded={isTool ? open : undefined}
                      onClick={isTool ? (me) => { if (!selecting(me)) toggleRow(e.seq) } : undefined}
                      onKeyDown={isTool ? (ke) => { if (ke.key === 'Enter' || ke.key === ' ') { ke.preventDefault(); toggleRow(e.seq) } } : undefined}>
                      {/* the label breaks at its underscores, never mid-word: one column width at every width */}
                      <span className="k">{e.kind.split(/(?<=_)/).map((p, i, a) => <Fragment key={i}>{p}{i < a.length - 1 && <wbr />}</Fragment>)}</span>
                      {isTool ? (
                        <div className="tool-body">
                          <pre className="tool-sum"><span className="nm">{toolName(e)}</span>{preview || failed ? <span className={failed ? ' bad' : ''}> · {preview || 'failed'}</span> : null}</pre>
                          {open && <>
                            {input && <pre className="tool-in">{input.length > 600 ? `${input.slice(0, 600)}…` : input}</pre>}
                            {row.result != null && <pre className={`tool-res${failed ? ' bad' : ''}`}>{full.length > 4000 ? `${full.slice(0, 4000)}…` : full}</pre>}
                          </>}
                        </div>
                      ) : (
                        <pre>{line(e)}</pre>
                      )}
                      <span className="t">
                        <span className="clock">{clockOf(e.ts)}</span>
                        {/* the duration of the current step ticks every second: keep it out of the announced log, and
                            off a held run's last row, whose timer must not count up */}
                        {secs != null && !(held && ticking) && <span className={`d${over ? ' over' : ''}`} aria-hidden={ticking ? 'true' : undefined}>{durLabel(secs)}</span>}
                        {over && ticking && <span className="wl">running long</span>}
                      </span>
                    </div>
                  )
                })}
              </div>
              {!follow && <button className="btn btn-line btn-sm" style={{ alignSelf: 'flex-start' }} onClick={() => setFollow(true)}>Jump to latest</button>}
              <div className="card">
                <div className="field" style={{ marginBottom: 8 }}>
                  <label htmlFor="rm">Message to the agent</label>
                  <textarea id="rm" value={msg} onChange={(e) => setMsg(e.target.value)} rows={2} disabled={!live} placeholder={live ? 'Tell it something. While a turn runs it is queued and read at turn end.' : 'The run is not live.'} />
                </div>
                <div className="row wrap">
                  <button className="btn btn-go" disabled={!live || act.busy || !msg.trim()} onClick={send}><Icon name="send" />Send</button>
                  <button className="btn btn-line" disabled={!live || act.busy || !msg.trim()} onClick={redirect} title="Cut the current turn, keep the run, and send this as the next turn"><Icon name="send" />Redirect</button>
                  <button className="btn btn-line" disabled={!live || act.busy} onClick={() => act.run(() => api.runInterrupt(pid, rid)).then(q.reload)} title="Interrupt the current turn, keep the run"><Icon name="pause" />Interrupt</button>
                  <button className="btn btn-kill" disabled={(!live && !ghost) || act.busy} onClick={() => setStopAsk(true)} title="Stop the run"><Icon name="power" />Stop</button>
                  {!live && run.exit_reason === 'stopped' && <button className="btn btn-go" disabled={act.busy} onClick={resume} title="Start this agent again where it was stopped">Resume run</button>}
                </div>
                {queued > 0 && <p className="muted" style={{ fontSize: 12.5, margin: '8px 0 0' }}>{queued} message{queued > 1 ? 's' : ''} queued. Delivered when the current turn ends.</p>}
                {run.silent && <p role="status" style={{ fontSize: 12.5, margin: '8px 0 0' }}>No sign of life. moshpit stops the run after 30 minutes without one.</p>}
                {ghost && <p role="status" style={{ fontSize: 12.5, margin: '8px 0 0' }}>No process is behind this run. Stop ends it.</p>}
                {stopTaken === rid && live && <p role="status" style={{ fontSize: 12.5, margin: '8px 0 0' }}>Stop taken. The run is ending.</p>}
                {act.error && <div style={{ marginTop: 8 }}><ErrorBox error={act.error} /></div>}
              </div>
            </div>
            <div className="stack">
              <div className="card">
                <div className="row">{ag && <Avatar spec={specFor(role, ag)} size={56} state={stateOf(ag.status, ag.started_at, ag.step)} />}
                  <div><div className="nm" style={{ font: '700 18px var(--cond)', textTransform: 'uppercase' }}>{ag?.stage_name ?? run.agent_id}</div>{role && <RoleTag role={role} />}</div></div>
                <dl className="kv" style={{ marginTop: 12 }}>
                  <dt>State</dt><dd>{run.state ?? run.status}</dd>
                  <dt>Mode</dt><dd>{run.mode ?? ''}</dd>
                  <dt>Started</dt><dd><Time ts={run.started_at} /></dd>
                  {run.exit_reason && <><dt>Ended</dt><dd>{run.exit_reason}</dd></>}
                  <dt>Cost</dt><dd>${((run.cost_estimate_usd_micro ?? 0) / 1e6).toFixed(2)} <span className="muted">estimate</span></dd>
                  <dt>Tool calls</dt><dd>{tools}</dd>
                  <dt>Model calls</dt><dd>{calls || (live ? 0 : 'no data')}</dd>
                  <dt>Tokens</dt><dd>{tokens ? `${kn(tokens.input)} in · ${kn(tokens.output)} out · ${kn(tokens.cache)} cache` : live ? 'not known yet' : 'no data'}</dd>
                </dl>
                {live && <p className="muted" style={{ fontSize: 12.5, margin: '8px 0 0' }}>A running turn counts what each model call has reported; its total replaces that when the turn ends.</p>}
              </div>
              <div className="card">
                <div className="row" style={{ marginBottom: 6 }}><span className="lbl">Context</span><span className="grow" /><b>{ctx === null ? 'no data' : (run.context_label ?? `${ctx}%`)}</b></div>
                {run.context_age_s != null && <div className="muted" style={{ fontSize: 12.5, marginBottom: 6 }}>{lastSeen(run.context_age_s)}, not a live value</div>}
                {run.context_peak_label && <div className="row" style={{ marginBottom: 6 }}><span className="lbl">Peak</span><span className="grow" /><b>{run.context_peak_label}</b></div>}
                <div className="ctxmeter" role="progressbar" aria-valuenow={ctx ?? 0} aria-valuemin={0} aria-valuemax={100}><i className={(ctx ?? 0) > 80 ? 'hot' : ''} style={{ width: `${ctx ?? 0}%` }} /></div>
                <p className="muted" style={{ fontSize: 12.5, margin: '8px 0 0' }}>How full the agent's memory is. Near the top it hands off to a fresh session.</p>
              </div>
              <ShownFindings pid={pid} events={events} />
            </div>
          </div>
        )}
        {!run && q.loading && <Loading />}
      </Guard>
      {stopAsk && <Confirm danger title="Stop this run?" ok="Stop run" text="The agent stops now. Its work stays in its branch and you can resume the run later." onCancel={() => setStopAsk(false)} onOk={() => { setStopAsk(false); act.run(() => api.runStop(pid!, rid!)).then((r) => { if (r !== undefined && run?.state === 'queued') navigate(`/p/${pid}/runs`, { state: { left: rid } }); else { if (r !== undefined) setStopTaken(rid!); q.reload() } }) }} />}
    </>
  )
}
