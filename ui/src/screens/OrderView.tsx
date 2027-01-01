import { useEffect, useRef, useState } from 'react'
import { Link, Navigate } from 'react-router-dom'
import { api, ApiError, type OrderRow, type TaskMove } from '../api'
import { useAsync } from '../hooks'
import { useProject } from '../Shell'
import '../roadmap.css'
import { Empty, ErrorBox, Guard, PageHead } from '../ui'

const LANE: Record<string, string> = { now: 'Now', next: 'Next', later: 'Later', done: 'Done' }
const CHIP: Record<OrderRow['state'], string> = { 'being built': ' live', review: ' live', ready: ' gold', stuck: ' danger', waiting: '' }

/** The two views of the roadmap. */
export function RoadmapViews({ pid, on }: { pid: string; on: 'timeline' | 'order' }) {
  return (
    <nav className="views" aria-label="Roadmap views">
      {(['timeline', 'order'] as const).map((v) => (
        <Link key={v} className={`btn btn-line btn-sm${v === on ? ' on' : ''}`} aria-current={v === on ? 'page' : undefined}
          to={`/p/${pid}/roadmap${v === 'order' ? '/order' : ''}`}>{v === 'order' ? 'Order' : 'Timeline'}</Link>
      ))}
    </nav>
  )
}

/** A move that is being asked about: from a place number (`place`), or one the server refused (`waits`). */
type Ask = { task: string; before: string | null; key: string; place?: boolean; waits?: string[] }

/** One order for all open tasks. A person moves a task; it cannot go above one it waits for without taking it along. */
export default function OrderView() {
  const { pid, tick } = useProject()
  const q = useAsync(() => (pid ? api.taskOrder(pid) : Promise.resolve({ version: 0, tasks: [] })), [pid], tick)
  const [ask, setAsk] = useState<Ask | null>(null)
  const [sending, setSending] = useState(false)
  const [outdated, setOutdated] = useState<number | null>(null) // the version a move made old; rows of it are still shown
  const [done, setDone] = useState<string | null>(null)
  const [stale, setStale] = useState<string | null>(null)
  const [err, setErr] = useState<unknown>(null)
  const [drag, setDrag] = useState<string | null>(null)
  const back = useRef<string | null>(null) // the control to focus again once the rows have moved
  const list = useRef<HTMLOListElement>(null)
  const busy = sending || (outdated !== null && q.data?.version === outdated)
  const focus = (key: string) => list.current?.querySelector<HTMLButtonElement>(`[data-key="${key}"]`)?.focus()
  useEffect(() => {
    if (busy || !back.current) return
    focus(back.current)
    back.current = null
  }, [q.data, busy])
  if (!pid) return <Navigate to="/" replace />
  const tasks = q.data?.tasks ?? []
  const ids = tasks.map((t) => t.id)

  const send = async (m: Omit<TaskMove, 'version'>, asked: Ask, key: string) => {
    if (!q.data) return
    setSending(true); setErr(null); setDone(null); setStale(null)
    try {
      const r = await api.moveTask(pid, { ...m, version: q.data.version })
      setAsk(null)
      setDone(`${m.task} is now at place ${r.order.indexOf(m.task) + 1}.`)
      back.current = key
      setOutdated(q.data.version)
      q.reload()
    } catch (e) {
      const code = e instanceof ApiError ? e.code : ''
      if (code === 'WAITS_FOR') setAsk({ ...asked, before: m.before, waits: (e as ApiError).details })
      else {
        // Any other refusal keeps an open form and its typed reason as they are: the note or box below says why the
        // move was not made, and the person can correct and send it again.
        if (code === 'ORDER_CHANGED') {
          setStale((e as ApiError).message.split(' since ')[0])
          setOutdated(q.data.version)
        } else setErr(e)
        q.reload()
      }
    } finally { setSending(false) }
  }
  const move = (task: string, before: string | null, key: string) =>
    send({ task, before, both: false, reason: '' }, { task, before, key }, key)

  const cancel = () => { if (ask) focus(ask.key); setAsk(null) }

  return (
    <>
      <PageHead title="Roadmap" sub="One order for all open tasks. A free agent takes the highest one that can start." />
      <RoadmapViews pid={pid} on="order" />
      {done && <div className="note" role="status">{done}</div>}
      {stale && <div className="note reload" role="status"><b>Somebody else moved a task.</b> {stale} while this page was open.
        The list is loaded again and your move was not made.</div>}
      {err != null && <ErrorBox error={err} what="The task was not moved." />}
      {q.data && q.error != null && <ErrorBox error={q.error} what="The list could not be loaded again." />}
      <Guard loading={q.loading && !q.data} error={q.data ? null : q.error} what="the order">
        {tasks.length === 0
          ? <Empty icon="list" title="No open tasks">When the planner has written the plan, its tasks show up here in the order they will start.</Empty>
          : <>
            <div className="o-head" aria-hidden="true"><span>Place</span><span>Issue</span><span>Milestone</span><span>Move</span></div>
            <ol className="order" ref={list}>
              {tasks.map((t, i) => (
                <li key={t.id} className={`o-row${ask?.task === t.id ? ' asked' : ''}`} draggable={ask?.task !== t.id}
                  onDragStart={(e) => { e.dataTransfer.setData('text/plain', t.id); setDrag(t.id) }} onDragOver={(e) => e.preventDefault()}
                  onDrop={(e) => {
                    e.preventDefault()
                    const from = drag ? ids.indexOf(drag) : -1
                    setDrag(null)
                    if (drag && from >= 0 && from !== i) move(drag, from < i ? ids[i + 1] ?? null : t.id, `place:${drag}`)
                  }}>
                  <button type="button" className="prio" data-key={`place:${t.id}`} disabled={busy}
                    aria-label={`Place ${t.place} of ${t.id}: move to another place`}
                    onClick={() => { setAsk({ task: t.id, before: null, key: `place:${t.id}`, place: true }); setErr(null) }}><span>{t.place}</span></button>
                  <div className="o-issue">
                    <span><b>{t.id}</b> <span className="o-title">{t.title}</span></span>
                    <span className="o-sub">
                      {t.lane && <span className="m-in"><span className="pill cyan" title={t.milestone}>{LANE[t.lane]}</span></span>}
                      <span>{t.functionality}</span>
                      <span className={`chip${CHIP[t.state]}`}>{t.state}</span>
                      <span className="why">{t.running ? 'a move does not change the running work' : t.why}</span>
                    </span>
                  </div>
                  <span className="o-mile">{t.lane && <span className="pill cyan" title={t.milestone}>{LANE[t.lane]}</span>}</span>
                  <span className="mover">
                    <button type="button" className="btn btn-line btn-sm mv" data-key={`up:${t.id}`} aria-label={`Move ${t.id} up`}
                      disabled={busy || i === 0} onClick={() => move(t.id, ids[i - 1], `up:${t.id}`)}>&#8593;</button>
                    <button type="button" className="btn btn-line btn-sm mv" data-key={`down:${t.id}`} aria-label={`Move ${t.id} down`}
                      disabled={busy || i === tasks.length - 1} onClick={() => move(t.id, ids[i + 2] ?? null, `down:${t.id}`)}>&#8595;</button>
                  </span>
                  {ask?.task === t.id && <AskForm key={ask.place ? 'place' : 'both'} ask={ask} ids={ids} busy={busy}
                    cancel={cancel}
                    move={(before, both, reason) => send({ task: t.id, before, both, reason }, ask, `place:${t.id}`)} />}
                </li>
              ))}
            </ol>
          </>}
      </Guard>
    </>
  )
}

function AskForm({ ask, ids, busy, cancel, move }: {
  ask: Ask; ids: string[]; busy: boolean; cancel: () => void; move: (before: string | null, both: boolean, reason: string) => void
}) {
  const [place, setPlace] = useState(String(ids.indexOf(ask.task) + 1))
  const [reason, setReason] = useState('')
  const [edited, setEdited] = useState(false) // the number was changed after the last dependency answer: the plain move is the person's latest word
  const both = !!ask.waits && !edited
  // A new dependency answer is the server's latest word: the form offers "Move both" again. Any other refusal keeps
  // the mark and the typed number, so the next press sends the typed place and not the old offer.
  useEffect(() => { setEdited(false) }, [ask.waits])
  const submit = (e: React.FormEvent) => {
    e.preventDefault()
    if (!ask.place || both) return move(ask.before, both, reason.trim())
    const rest = ids.filter((id) => id !== ask.task)
    const at = Math.min(Math.max(Math.round(Number(place)) || 1, 1), ids.length)
    if (at === ids.indexOf(ask.task) + 1) return cancel()
    move(rest[at - 1] ?? null, false, reason.trim())
  }
  return (
    <form className="o-ask" role={ask.place ? 'dialog' : 'alertdialog'} aria-label={ask.place ? 'Move to place' : 'Move both'}
      onSubmit={submit} onKeyDown={(e) => { if (e.key === 'Escape') cancel() }}>
      {ask.place && <label>Move {ask.task} to place
        <input type="number" min={1} max={ids.length} inputMode="numeric" autoFocus value={place}
          onChange={(e) => { setPlace(e.target.value); setEdited(true) }} /></label>}
      {both && <Waits ask={ask} ids={ids} />}
      {(ask.place || both) && <label>Why (optional)
        <textarea rows={2} maxLength={2000} placeholder="Recorded with the move" value={reason}
          onChange={(e) => setReason(e.target.value)} /></label>}
      <div className="row">
        <button type="submit" className="btn btn-go btn-sm" disabled={busy} autoFocus={!ask.place}>{both ? 'Move both' : 'Move'}</button>
        <button type="button" className="btn btn-line btn-sm" onClick={cancel}>Cancel</button>
      </div>
    </form>
  )
}

/** Why the move was refused, and where the tasks would stand if they moved together. */
function Waits({ ask, ids }: { ask: Ask; ids: string[] }) {
  // the server says who waits for whom ("needs:T-1", "needed_by:T-3"): the places on screen may contradict a wait
  const of = (kind: string) => (ask.waits ?? []).filter((w) => w.startsWith(`${kind}:`)).map((w) => w.slice(kind.length + 1))
  const needs = of('needs')
  const neededBy = of('needed_by')
  const block = [...needs, ask.task, ...neededBy]
  const up = !!ask.before && ids.indexOf(ask.before) < ids.indexOf(ask.task)
  const rest = ids.filter((id) => !block.includes(id))
  const first = (ask.before ? ids.slice(0, ids.indexOf(ask.before)).filter((id) => !block.includes(id)).length : rest.length) + 1
  const last = first + block.length - 1
  return (
    <p role="alert">
      {needs.length > 0 && <><b>{ask.task} cannot stand above {needs.join(', ')}, which it waits for.</b><br /></>}
      {neededBy.length > 0 && <><b>{ask.task} cannot stand below {neededBy.join(', ')}, which {neededBy.length > 1 ? 'wait' : 'waits'} for it.</b><br /></>}
      Move {block.length === 2 ? 'both' : 'them all'} {up ? 'up' : 'down'}, to places {first} {block.length === 2 ? 'and' : 'to'} {last}? {block[0]} goes first.
    </p>
  )
}
