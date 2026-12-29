import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Link, Navigate } from 'react-router-dom'
import { api, type LeadChatMessage, type LeadChatNumbers } from '../api'
import { useAsync } from '../hooks'
import { Avatar, Icon, RoleTag, specFor, stateOf } from '../lib/avatar'
import { Md } from '../lib/md'
import { useProject } from '../Shell'
import { Empty, ErrorBox, Loading, PageHead, Time, useAction } from '../ui'
import { useStickToBottom } from '../useStickToBottom'
import { ChatCard } from './ChatCard'

const NEAR = 48 // px from the end of the page that still counts as "at the end"
const onPhone = () => window.matchMedia('(max-width: 900px)').matches

/** The state moshpit read from its own database when the lead answered: a wrong sentence is easy to see. */
function Looked({ n, ts, pid }: { n: LeadChatNumbers; ts: string; pid: string }) {
  const total = Object.entries(n.tasks).reduce((sum, [status, count]) => sum + (status === 'cancelled' ? 0 : count), 0)
  const chips: [string, string][] = [
    [`${n.tasks.done ?? 0} of ${total} tasks`, 'roadmap'],
    [`${n.scenarios.pass} of ${n.scenarios.total} scenarios`, 'outcomes'],
    [`${n.waiting_for_person} waiting for you`, 'approvals'],
    ...(n.stuck.length ? [[`${n.stuck.length} stuck`, 'roadmap'] as [string, string]] : []),
  ]
  return (
    <div className="looked">
      <span className="plain">State at <Time ts={ts} /></span>
      {chips.map(([text, to]) => <Link key={text} className="chip" to={`/p/${pid}/${to}`}>{text}</Link>)}
    </div>
  )
}

/** Under a message of the person that has no answer: where it is. `onStart`: only for the one message with the button. */
function Delivery({ msg, pid, lead, stopped, onStart, busy }: { msg: LeadChatMessage; pid: string; lead: boolean; stopped: boolean; onStart?: () => void; busy: boolean }) {
  if (msg.state === 'answered' || msg.state === null) return null
  return (
    <div className="delivery">
      {msg.no_answer ? <>
        <div className="lost"><Icon name="alert" />No answer yet.</div>
        {msg.run_id && <Link to={`/p/${pid}/runs/${msg.run_id}`}>Open the run</Link>}
      </> : msg.state === 'with_lead' ? <div className="muted">With the lead.</div>
        : lead ? <div className="muted">Saved. It is on its way to the lead.</div>
          : <div className="lost"><Icon name="clock" />{stopped
            ? 'Saved. The lead is stopped and gets it when you start the lead.'
            : 'Saved. No lead is running: it gets this when you start the lead.'}</div>}
      {onStart && <div className="row"><button className="btn btn-go btn-sm" disabled={busy} onClick={onStart}>Start the lead</button></div>}
    </div>
  )
}

export default function Chat() {
  const { pid, detail, reload: reloadProject, tick } = useProject()
  const chat = useAsync(() => api.leadChat(pid!), [pid], tick)
  const [text, setText] = useState('')
  const send = useAction(), start = useAction()
  const sending = useRef(false), starting = useRef(false)
  const log = useRef<HTMLDivElement>(null)
  const items = chat.data?.items ?? []
  // How often the newest message of the person changed. Not their number: the page gets the newest 200 only.
  const newestOwn = [...items].reverse().find((i) => i.who === 'person')?.id
  const counted = useRef<{ id?: string; n: number }>({ n: 0 })
  if (newestOwn !== counted.current.id) counted.current = { id: newestOwn, n: counted.current.n + 1 }
  const own = counted.current.n
  const grows = JSON.stringify([items[items.length - 1]?.id, items.map((i) => [i.state, i.no_answer, i.cards?.map((c) => c.state)]), chat.data?.lead,
    detail?.roles, detail?.agents.map((a) => [a.id, a.role_id, a.stage_name])])
  const stick = useStickToBottom(log, [grows, own], own)

  // On a phone the page scrolls, not a box inside it. A reader at the end of the page stays there when it grows:
  // by size, not by data, because the chat can arrive while the page is still held back and has no height.
  useEffect(() => {
    const frame = log.current?.closest('.app') // it grows with the page; html and body have a fixed height
    if (!frame) return
    let height = 0 // of the page before it grew
    const seen = new ResizeObserver(() => {
      const wasAtEnd = height - window.innerHeight - window.scrollY <= NEAR
      height = document.documentElement.scrollHeight
      if (onPhone() && wasAtEnd) window.scrollTo(0, height)
    })
    seen.observe(frame)
    return () => seen.disconnect()
  }, [pid])
  const seenOwn = useRef(0)
  useLayoutEffect(() => { // and one who just sent sees what they sent, from wherever they were
    if (onPhone() && own > seenOwn.current) window.scrollTo(0, document.documentElement.scrollHeight)
    seenOwn.current = own
  }, [own])

  if (!pid) return <Navigate to="/" replace />

  const role = detail?.roles.find((r) => r.id === detail.lead_role)
  const agent = detail?.agents.find((a) => a.role_id === detail.lead_role)
  const lead = !!chat.data?.lead
  const lastSaved = [...items].reverse().find((i) => i.state === 'saved')?.id  // the newest one carries the button

  const sendMsg = async () => {
    if (sending.current) return  // a ref, not send.busy: two presses in one tick can beat the state update
    const t = text.trim(); if (!t) return
    sending.current = true
    stick.armJump(own)
    if (await send.run(() => api.leadSend(pid, t))) { setText(''); chat.reload() } else stick.cancelJump()
    sending.current = false
  }
  const startLead = async () => {
    if (starting.current) return
    starting.current = true
    await start.run(async () => {
      const res = await api.startLead(pid)
      if (res.state === 'failed') throw new Error(`The lead did not start: ${res.reason ?? 'see Runs'}`)
    })
    starting.current = false
    reloadProject(); chat.reload()
  }

  return (
    <>
      <PageHead title="Chat" sub="Talk to the lead about the product" />
      <section className="card chat lead" aria-label="Chat with the lead">
        <div className="log" ref={log} aria-live="polite">
          {!chat.data && (chat.error
            ? <ErrorBox error={chat.error} what="Could not load the chat." action={<button className="btn btn-line btn-sm" onClick={chat.reload}><Icon name="refresh" />Try again</button>} />
            : <Loading />)}
          {chat.data && items.length === 0 && (
            <Empty icon="msg" title="Talk to the lead">Ask how the project stands, or say what should change.</Empty>
          )}
          {items.map((msg) => {
            const me = msg.who === 'person'
            return (
              <div key={msg.id} className={`msg ${me ? 'me' : ''}${msg.cards?.length ? ' wide' : ''}`}>
                {!me && <Avatar spec={specFor(role, agent)} size={40} state={agent ? stateOf(agent.status, agent.started_at, agent.step) : undefined} />}
                <div>
                  <div className="who">{me ? 'You' : <>{agent?.stage_name ?? 'Lead'}{role && <RoleTag role={role} />}</>}<span className="when"><Time ts={msg.at} /></span></div>
                  <div className="bub">{me ? msg.text : <Md text={msg.text} />}</div>
                  {!me && msg.numbers && <Looked n={msg.numbers} ts={msg.at} pid={pid} />}
                  {me && <Delivery msg={msg} pid={pid} lead={lead} stopped={!!detail?.stopped} busy={start.busy}
                    onStart={!lead && msg.id === lastSaved ? startLead : undefined} />}
                  {msg.cards?.map((c) => <ChatCard key={c.id} card={c} pid={pid} onDone={chat.reload} />)}
                </div>
              </div>
            )
          })}
          {start.error && <ErrorBox error={start.error} />}
        </div>
        <div className="compose">
          <div className="c-in">
            <textarea value={text} onChange={(e) => setText(e.target.value)} placeholder="Ask, or say what should change" aria-label="Message"
              onKeyDown={(e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) sendMsg() }} />
            <button className="btn btn-go" disabled={send.busy || !text.trim()} onClick={sendMsg}><Icon name="send" />Send</button>
          </div>
          <span className="plain hint">Ctrl+Enter sends</span>
          {send.error && <ErrorBox error={send.error} />}
        </div>
      </section>
    </>
  )
}
