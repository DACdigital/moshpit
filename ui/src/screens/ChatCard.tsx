import { useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { api, type ChatCardLine, type ChatCardView } from '../api'
import { Icon } from '../lib/avatar'
import { ErrorBox, NoteDialog, Time, useAction } from '../ui'

const LINE: Record<ChatCardLine['kind'] | 'out', [string, string]> = {
  new: ['New', 'acid'], changed: ['Changed', 'amber'], moved: ['Moved', 'cyan'], cut: ['Cut', 'pink'], out: ['Out', 'pink'],
}
const LANE = { now: 'Now', next: 'Next', later: 'Later' }
const count = (n: number, what: string) => `${n} ${what}${n === 1 ? '' : 's'}`

function Line({ kind, item, title, note }: { kind: keyof typeof LINE; item?: string | null; title: string; note?: string }) {
  const [label, color] = LINE[kind]
  return (
    <li>
      <span className="rl" style={{ ['--c' as string]: `var(--${color})` }}>{label}</span>
      <span>{item && <><b>{item}</b>{' '}</>}{title}{note && <span className="c-n">{note}</span>}</span>
    </li>
  )
}

function Body({ card }: { card: ChatCardView }) {
  const { milestones, brief, untouched, running } = card
  return (
    <>
      <p className="detail">{card.why}</p>
      {milestones.length > 0 && <>
        <h4 className="c-h">On the roadmap</h4>
        {milestones.map((m) => (
          <div key={m.id}>
            <div className="c-m"><span className={`pill ${m.lane === 'later' ? '' : 'cyan'}`}>{LANE[m.lane]}</span><b>{m.id} {m.name}</b></div>
            <ul className="c-l">
              {m.lines.map((l, i) => <Line key={i} kind={l.kind} item={l.item} title={l.title}
                note={l.after?.length ? `${l.note} (goes after ${l.after.join(', ')})` : l.note} />)}
            </ul>
          </div>
        ))}
        <p className="detail">Not touched: {count(untouched.milestones, 'milestone')} and {count(untouched.items, 'item')}.
          {running.length > 0 && ` ${running.join(', ')} ${running.length === 1 ? 'is being worked on and goes' : 'are being worked on and go'} on.`}</p>
      </>}
      {brief.map((b) => (
        <div key={b.title}>
          <h4 className="c-h">In the brief: {b.title}</h4>
          <ul className="c-l">{b.lines.map((l, i) => <Line key={i} kind={l.kind} title={l.text} />)}</ul>
        </div>
      ))}
      <div className="c-e"><span>Cost</span><span>{card.cost.replace(/\.+$/, '')}. The lead's guess.</span><span>Risk</span><span>{card.risk}</span></div>
    </>
  )
}

/** "1 new, 1 cut, the brief": the closed line of a decided card. */
function summary(card: ChatCardView) {
  const lines = card.milestones.flatMap((m) => m.lines)
  const parts = (['new', 'changed', 'moved', 'cut'] as const)
    .map((k) => [lines.filter((l) => l.kind === k).length, k] as const).filter(([n]) => n).map(([n, k]) => `${n} ${k}`)
  return [...parts, ...(card.brief.length ? ['the brief'] : [])].join(', ')
}

function Outcome({ card, pid }: { card: ChatCardView; pid: string }) {
  const { state, reason, tasks } = card
  if (state === 'withdrawn' || state === 'expired') return <span className="verdict"><Icon name="undo" />{state}</span>
  const accepted = state !== 'rejected'
  return (
    <>
      <div className="row wrap">
        <span className="verdict"><Icon name={accepted ? 'check' : 'x'} />{accepted ? 'Accepted' : 'Rejected'} by you{card.decided_at && <>, <Time ts={card.decided_at} /></>}</span>
        {state === 'accepted' && <span className="rl" style={{ ['--c' as string]: 'var(--amber)' }}>Waits for the planner</span>}
        {state === 'planning' && <span className="rl" style={{ ['--c' as string]: 'var(--amber)' }}>The planner is writing it into the plan</span>}
        {state === 'applied' && <span className="rl" style={{ ['--c' as string]: 'var(--acid)' }}>{card.milestones.length ? 'In the plan' : 'In the brief'}</span>}
        {state === 'not_applied' && <span className="rl" style={{ ['--c' as string]: 'var(--pink)' }}>Not applied in full</span>}
      </div>
      {reason && <p className="detail">{reason}</p>}
      {(tasks.length > 0 || card.specs_wait) && <p className="detail">
        {tasks.length > 0 && `${count(tasks.length, 'new task')}: ${tasks.join(', ')}. `}{card.specs_wait && 'Their specs wait for you.'}</p>}
      {card.specs_wait && <div className="acts"><Link className="btn btn-go" to={`/p/${pid}/spec-review`}>Read the specs<Icon name="chevron" /></Link></div>}
    </>
  )
}

/** A change of the roadmap that the lead proposes, as a pass the person accepts, sends back or rejects. */
export function ChatCard({ card, pid, warning, onDone }: { card: ChatCardView; pid: string; warning?: ReactNode; onDone: () => void }) {
  const act = useAction()
  const [sent, setSent] = useState(false) // a decided card takes no second call while the list reloads
  const [dlg, setDlg] = useState<null | 'change' | 'reject'>(null)
  const [said, setSaid] = useState(false) // the words of "Change it" are sent: a second try only closes the card
  const [words, setWords] = useState({ change: '', reject: '' }) // kept: a call that fails does not lose them
  const open = card.state === 'open'
  const busy = act.busy || sent
  const go = async (fn: () => Promise<unknown>) => { await act.run(async () => { await fn(); setSent(true) }); onDone() }
  const sendBack = () => api.decide(pid, card.id, 'reject', 'You asked for a change.')
  return (
    <article className={`pass rcard g-pass${open ? '' : ' done'}`} aria-label={`Proposal: ${card.title}`}>
      <div className="strip"><span className="hole" /><Icon name="scroll" /><span className="vt">Proposal</span><span className="hole" /></div>
      <div className="body">
        <div className="top2"><span>{card.id}</span><span className="age"><Time ts={card.at} /></span></div>
        <div className="t">{card.title}</div>
        {open ? <Body card={card} />
          : <details><summary className="plain">What changed: {summary(card)}</summary><Body card={card} /></details>}
        {open ? (
          <div className="acts">
            <button className="btn btn-go" disabled={busy} onClick={() => go(() => api.decide(pid, card.id, 'approve'))}><Icon name="check" />Accept</button>
            <button className="btn btn-no" disabled={busy} onClick={() => (said ? go(sendBack) : setDlg('change'))}><Icon name="msg" />Change it</button>
            <button className="btn btn-no" disabled={busy} onClick={() => setDlg('reject')}><Icon name="x" />Reject</button>
          </div>
        ) : <Outcome card={card} pid={pid} />}
        {warning}
        {act.error && <ErrorBox error={act.error} />}
      </div>
      {dlg === 'change' && <NoteDialog title="Change this proposal" text="Say what should be different. It goes to the lead as your message, and this card is closed." ok="Send" required initial={words.change} onCancel={() => setDlg(null)}
        // the message first: if the second call fails, the words are saved and the card stays open
        onOk={(n) => { setDlg(null); setWords((w) => ({ ...w, change: n })); go(async () => { await api.leadSend(pid, `About ${card.id} "${card.title}": ${n}`); setSaid(true); await sendBack() }) }} />}
      {dlg === 'reject' && <NoteDialog title="Reject this proposal" text="Say why. The lead reads your note." ok="Reject" required initial={words.reject} onCancel={() => setDlg(null)} onOk={(n) => { setDlg(null); setWords((w) => ({ ...w, reject: n })); go(() => api.decide(pid, card.id, 'reject', n)) }} />}
    </article>
  )
}
