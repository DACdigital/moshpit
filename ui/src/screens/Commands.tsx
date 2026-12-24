import { Fragment, useEffect, useState, type ReactNode } from 'react'
import { api, type Commands } from '../api'
import { useAsync } from '../hooks'
import { Icon } from '../lib/avatar'
import { ErrorBox, useAction } from '../ui'

// Everything but printable ASCII is named: a list of bad characters would miss lookalikes.
const ODD = /([^\x20-\x7E])/gu
// Of those, only a character that shows on its own is also printed: not a blank, a control or a combining mark.
const SHOWN = /^(?!\p{Default_Ignorable_Code_Point})[\p{L}\p{N}\p{P}\p{S}]$/u

/** Repository text exactly as it is: each character outside printable ASCII carries its code point, and nothing is
 *  reordered. */
function Exact({ text }: { text: string }) {
  const parts: ReactNode[] = text.split(ODD).map((part, i) => i % 2
    ? <Fragment key={i}>{SHOWN.test(part) && part}<mark>[U+{part.codePointAt(0)!.toString(16).toUpperCase().padStart(4, '0')}]</mark></Fragment>
    : part)
  return <>{parts}</>
}

type Proposal = Commands['proposals'][number]

const Argv = ({ argv }: { argv: string[] }) =>
  <ol className="cmd-argv">{argv.map((a, i) => <li key={i}><code><Exact text={a} /></code></li>)}</ol>

const same = (a: string[], b: string[]) => JSON.stringify(a) === JSON.stringify(b)

const TO_REVIEW = 'Commands to review'  // the server's messages name the section by these words
const ACCEPTED = 'Accepted commands'

/** A button to the commands, on a card whose text sends the operator there. */
export function ToCommands({ detail, listed }: { detail?: string; listed: boolean }) {
  if (!detail?.includes(TO_REVIEW)) return null
  const go = () => {
    const at = (label: string) => document.querySelector<HTMLElement>(`[aria-label="${label}"]`)
    const card = at(TO_REVIEW) ?? at(ACCEPTED)  // an accepted command that cannot run has nothing to review yet
    card?.scrollIntoView({ block: 'start' })
    card?.focus({ preventScroll: true })
  }
  return <button className="btn btn-go btn-big" disabled={!listed} onClick={go}>Show the command<Icon name="chevron" /></button>
}

/** The commands in force. Removing one takes a second click, about the words that were on screen at the first. */
function Accepted({ pid, d, reload }: { pid: string; d: Commands; reload: () => void }) {
  const act = useAction()
  const [asked, setAsked] = useState<Commands['accepted'][number] | null>(null)
  if (!d.accepted.length && !act.error) return null
  const remove = async ({ name, argv }: Commands['accepted'][number]) => {
    const done = await act.run(async () => {
      const now = (await api.commands(pid)).accepted.find((c) => c.name === name)
      return now && !same(now.argv, argv) ? 'changed' : api.removeCommand(pid, name)
    })
    if (done !== 'changed') setAsked(null)
    reload()
  }
  return (
    <>
      <h2 className="sec">{ACCEPTED} <small>{d.accepted.length} in use</small></h2>
      <section className="card stack cmds" aria-label={ACCEPTED} tabIndex={-1}>
        {d.blocked && <div className="errbox"><Icon name="alert" /><div>{d.blocked}</div></div>}
        {act.error && <ErrorBox error={act.error} what="Not removed." />}
        {d.accepted.map((c) => (
          <div key={c.name} role="group" aria-label={`Accepted command ${c.name}`}>
            <h3>{c.name}</h3>
            <Argv argv={c.argv} />
            {c.dropped && <div className="note">The repository no longer has it. It stays required until you remove it.</div>}
            {asked?.name === c.name && !same(asked.argv, c.argv) &&
              <div className="errbox" role="alert"><Icon name="alert" /><div>This command changed since you asked to remove it. It was not removed.</div></div>}
            {asked?.name === c.name && same(asked.argv, c.argv)
              ? <div className="row wrap cmd-act">
                  <button className="btn btn-go" disabled={act.busy || !!d.blocked} onClick={() => remove(asked)}>Yes, remove {c.name}</button>
                  <button className="btn btn-line" disabled={act.busy} onClick={() => setAsked(null)}>Keep {c.name}</button>
                </div>
              : <button className="btn btn-line cmd-act" disabled={act.busy || !!d.blocked} onClick={() => setAsked(c)}>Remove {c.name}</button>}
          </div>
        ))}
      </section>
    </>
  )
}

/** Commands from the repository that wait for the operator, texts that cannot be one, and the accepted commands. */
export function CommandsCard({ pid, tick, onListed }: { pid: string; tick: number; onListed: (listed: boolean) => void }) {
  const q = useAsync(() => api.commands(pid), [pid], tick)
  const listed = !!q.data
  useEffect(() => onListed(listed), [listed, onListed])  // until then the button to these cards has nowhere to go
  const act = useAction()
  const [saved, setSaved] = useState<Proposal | null>(null)  // what this operator last adopted
  const d = q.data
  // The proposal on screen under each name. A reload never replaces it: only the operator's click does, so Adopt
  // always sends what they read.
  const [held, setHeld] = useState<Record<string, Proposal>>({})
  const first = d?.proposals.filter((p) => !(p.name in held)) ?? []
  if (first.length) setHeld({ ...held, ...Object.fromEntries(first.map((p) => [p.name, p])) })
  // Their own adoption is done once the list no longer has it: what comes next under that name is shown as it is.
  if (saved && held[saved.name]?.sha256 === saved.sha256 && d && !d.proposals.some((p) => p.name === saved.name)) {
    const { [saved.name]: _, ...rest } = held
    setHeld(rest)
  }
  if (q.error && !d) return <ErrorBox error={q.error} what="Could not load the commands to review." />
  if (!d) return null
  const adopt = async (p: Proposal) => {
    setSaved(null)
    if (await act.run(() => api.adoptCommand(pid, p.name, p.sha256)) !== undefined) setSaved(p)
    q.reload()
  }
  const inForce = saved && d.accepted.some((c) => c.name === saved.name)  // not once it is removed, here or elsewhere
  const review = d.proposals.length > 0 || d.skipped.length > 0 || inForce
  return (
    <>
      {review && <>
      <h2 className="sec">{TO_REVIEW} <small>{d.proposals.length} proposed</small></h2>
      <section className="card stack cmds" aria-label={TO_REVIEW} tabIndex={-1}>
        {d.blocked && <div className="errbox"><Icon name="alert" /><div>{d.blocked}</div></div>}
        {act.error && <ErrorBox error={act.error} what="Not saved." />}
        {inForce && <div className="note" role="status">Saved {saved.name}.</div>}
        {d.proposals.map((latest) => {
          const p = held[latest.name] ?? latest
          const changed = p.sha256 !== latest.sha256
          return (
          <div key={p.name} role="group" aria-label={`Proposed command ${p.name}`}>
            <h3>{p.name}</h3>
            {changed && (
              <div className="errbox" role="alert"><Icon name="alert" /><div>This proposal changed since you opened it.{' '}
                <button className="btn btn-line btn-sm" onClick={() => setHeld({ ...held, [p.name]: latest })}>Show the new {p.name}</button>
              </div></div>
            )}
            <code className="cmd-line"><Exact text={p.text} /></code>
            <div className="cmd-meta">{p.shell ? 'Needs a shell. Runs as these words:' : 'Runs as these words, without a shell:'}</div>
            <Argv argv={p.argv} />
            <div className="cmd-meta">
              {p.source_file && <>From <Exact text={p.source_file} />{p.source_commit && ` at ${p.source_commit.slice(0, 10)}`}. </>}
              <Exact text={p.reason} />
            </div>
            <button className="btn btn-go cmd-act" disabled={act.busy || !!d.blocked || changed} onClick={() => adopt(p)}>
              <Icon name="check" />Adopt {p.name}
            </button>
          </div>
          )
        })}
        {d.skipped.map((s) => (
          <div key={s.name} role="group" aria-label={`Skipped command ${s.name}`}>
            <h3>Skipped: <Exact text={s.name} /></h3>
            <code className="cmd-line"><Exact text={s.text} /></code>
            <div className="cmd-meta">This text from the repository cannot be a command: <Exact text={s.reason} /></div>
          </div>
        ))}
      </section>
      </>}
      <Accepted pid={pid} d={d} reload={q.reload} />
    </>
  )
}
