import { Fragment, useEffect, useState, type ReactNode } from 'react'
import { api, type Commands, type SettingValue } from '../api'
import { useAsync } from '../hooks'
import { Icon } from '../lib/avatar'
import { ErrorBox, useAction } from '../ui'

// Everything but printable ASCII is named: a list of bad characters would miss lookalikes.
const ODD = /([^\x20-\x7E])/gu
// Of those, only a character that shows on its own is also printed: not a blank, a control or a combining mark.
const SHOWN = /^(?!\p{Default_Ignorable_Code_Point})[\p{L}\p{N}\p{P}\p{S}]$/u
// An ASCII letter with an accent, or one of a few Latin letters that do not split into a letter and an accent.
const ACCENTED = (c: string) => c === c.normalize('NFC') && /^[a-z]\p{M}+$/iu.test(c.normalize('NFD'))
  || /^[łŁđĐøØßæÆœŒþÞðÐ]$/.test(c)

/** Repository text exactly as it is: each character outside printable ASCII carries its code point, and nothing is
 *  reordered. With `accentsPlain` only an accented Latin letter, or one of a short list, stays plain; every other
 *  character outside printable ASCII carries its code point, look-alikes and right-to-left letters included. */
export function Exact({ text, accentsPlain = false }: { text: string; accentsPlain?: boolean }) {
  const parts: ReactNode[] = text.split(ODD).map((part, i) => {
    if (i % 2 === 0) return part
    const shown = SHOWN.test(part)
    return <Fragment key={i}>{shown && part}{!(accentsPlain && ACCENTED(part)) &&
      <mark>[U+{part.codePointAt(0)!.toString(16).toUpperCase().padStart(4, '0')}]</mark>}</Fragment>
  })
  return <>{parts}</>
}

type Proposal = Commands['proposals'][number]

const Argv = ({ argv }: { argv: string[] }) =>
  <ol className="cmd-argv">{argv.map((a, i) => <li key={i}><code><Exact text={a} /></code></li>)}</ol>

/** A policy setting in words. `null`: none is in force. */
function Setting({ name, value }: { name: string; value: SettingValue | null }) {
  if (name === 'seat_owner') return value === null ? <>No seat owner is accepted.</> : <>Agents run on the Claude seat of <code><Exact text={String(value)} /></code>.</>
  if (value === null) return <>Agent shell commands may reach the built-in list: PyPI, npm and GitHub.</>
  if (value.length === 0) return <>Agent shell commands have no network.</>
  return <>Agent shell commands may reach only:<ul className="cmd-argv">{[...value].map((h, i) => <li key={i}><code><Exact text={h} /></code></li>)}</ul></>
}

const TITLE: Record<string, string> = { sandbox_hosts: 'allowed hosts', seat_owner: 'seat owner' }
const title = (name: string) => TITLE[name] ?? name

const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b)

const TO_REVIEW = 'Commands to review'  // the server's messages name the section by these words
const ACCEPTED = 'Accepted commands'
const ARCHITECT = 'named by the architect'  // the server's reason on a command that no file holds yet
const FOUND = "found by moshpit in the project's test files, nothing runs until you accept it"  // a test command moshpit found: adopting stores it, no file is written
// what the architect can name: the words for it, and what accepting it puts into project.yaml
const NAMED: Record<string, { what: string; adds: string }> = {
  test: { what: 'test command', adds: 'this line' },
  mobile_start: { what: 'start command', adds: 'a mobile_check with this line and the address of the app' },
}
const SETUP_REACH = "This command also runs on an agent's changes before anyone has reviewed them, with internet access. " +
  "Install scripts can read the project's code and its history."
// Said before every yes that lets builders run a command on their own, on every card that offers one. Such a yes is
// recorded by commands.adopt(..., unasked=True) with the accept, or by commands.allow_unasked after it.
export const UNASKED = 'Builders then run this command without asking you, also with a quiet or verbose flag after it, and files in the task folder can change what it does.'

// Said on the start command, before the yes and after it: an earlier yes counts too.
const START_RUNS = 'moshpit runs this command in its sandbox when it checks the merge of a task that changes the UI. Builders of such a task also run it while they build, without asking you, and files in the task folder can change what it does (agent_browser: false in .moshpit/project.yaml stops that). A start command that does not work can stop a merge.'

/** A button to the commands, on a card whose text sends the operator there. */
export function ToCommands({ detail, listed }: { detail?: string; listed: boolean }) {
  if (!detail?.includes(TO_REVIEW)) return null
  const go = () => {
    const at = (label: string) => document.querySelector<HTMLElement>(`[aria-label="${label}"]`)
    const card = at(TO_REVIEW) ?? at(ACCEPTED)  // an accepted command that cannot run has nothing to review yet
    card?.scrollIntoView({ block: 'start' })
    card?.focus({ preventScroll: true })
  }
  return <button className="btn btn-line btn-big" disabled={!listed} onClick={go}>Show the command<Icon name="chevron" /></button>
}

/** The commands in force. Removing one takes a second click, about the words that were on screen at the first. */
function Accepted({ pid, d, reload }: { pid: string; d: Commands; reload: () => void }) {
  const act = useAction()
  const [asked, setAsked] = useState<Commands['accepted'][number] | null>(null)
  const [offered, setOffered] = useState<string | null>(null)  // the command shown beside the button that allows it
  const answer = async (call: () => Promise<unknown>) => {
    await act.run(call)
    setOffered(null)
    reload()
  }
  if (!d.accepted.length && !act.error) return null
  const remove = async ({ name, argv, value }: Commands['accepted'][number]) => {
    const done = await act.run(async () => {
      const now = (await api.commands(pid)).accepted.find((c) => c.name === name)
      return now && !same([now.argv, now.value], [argv, value]) ? 'changed' : api.removeCommand(pid, name)
    })
    if (done !== 'changed') setAsked(null)
    reload()
  }
  return (
    <>
      <h2 className="sec">{ACCEPTED} <small>{d.accepted.length} in use</small></h2>
      <section className="card stack cmds" aria-label={ACCEPTED} tabIndex={-1}>
        {act.error && <ErrorBox error={act.error} what="Not saved." />}
        {d.accepted.map((c) => {
          const unchanged = asked?.name === c.name && same([asked.argv, asked.value], [c.argv, c.value])
          return (
          <div key={c.name} role="group" aria-label={`Accepted ${c.argv ? 'command' : 'setting'} ${title(c.name)}`}>
            <h3>{title(c.name)}</h3>
            {c.argv ? <Argv argv={c.argv} /> : <div><Setting name={c.name} value={c.value} /></div>}
            {c.name === 'mobile_start' && <div className="note">{START_RUNS}</div>}
            {c.unasked && <div className="cmd-meta">Builders run it without asking you. Files in the task folder can change what it does.{' '}
              <button className="btn btn-line btn-sm" disabled={act.busy} onClick={() => answer(() => api.askEachTime(pid))}>Ask each time</button>
            </div>}
            {c.offer && (offered === c.offer
              ? <div className="note">
                  <code className="cmd-line"><Exact text={c.offer} /></code>
                  <div>{UNASKED}</div>
                  <div className="row wrap cmd-act">
                    <button className="btn btn-go" disabled={act.busy} onClick={() => answer(() => api.allowUnasked(pid, c.offer!))}>Yes, run it without asking</button>
                    <button className="btn btn-line" disabled={act.busy} onClick={() => answer(() => api.keepAsking(pid, c.offer!))}>Keep asking</button>
                  </div>
                </div>
              : <div className="cmd-meta">You are asked before a builder runs it.{' '}
                  <button className="btn btn-line btn-sm" disabled={act.busy} onClick={() => setOffered(c.offer!)}>Run it without asking</button>
                </div>)}
            {!c.argv && c.set_by === 'migration' && <div className="note">Kept by the upgrade from the hosts used before. Nobody accepted it yet.</div>}
            {c.dropped && <div className="note">The repository no longer has it. It stays {c.argv ? 'required' : 'in force'} until you remove it.</div>}
            {asked?.name === c.name && !unchanged &&
              <div className="errbox" role="alert"><Icon name="alert" /><div>This {c.argv ? 'command' : 'setting'} changed since you asked to remove it. It was not removed.</div></div>}
            {asked && unchanged && c.name === 'sandbox_hosts' &&
              <div className="note">Without it, agent shell commands may reach the built-in list: PyPI, npm and GitHub.</div>}
            {asked && unchanged
              ? <div className="row wrap cmd-act">
                  <button className="btn btn-go" disabled={act.busy} onClick={() => remove(asked)}>Yes, remove {title(c.name)}</button>
                  <button className="btn btn-line" disabled={act.busy} onClick={() => setAsked(null)}>Keep {title(c.name)}</button>
                </div>
              : <button className="btn btn-line cmd-act" disabled={act.busy} onClick={() => setAsked(c)}>Remove {title(c.name)}</button>}
          </div>
          )
        })}
      </section>
    </>
  )
}

/** What the person does not need when all is built, behind one closed line. Not folded, it is as if not there; the
 *  element stays the same, so nothing in it starts again when the work begins or ends. */
function Fold({ fold, children }: { fold: boolean; children: ReactNode }) {
  const [open, setOpen] = useState(false)
  return (
    <details className="fold" open={!fold || open}>
      <summary hidden={!fold} onClick={(e) => { e.preventDefault(); setOpen(!open) }}>Crew and settings</summary>
      {children}
    </details>
  )
}

/** Commands and policy settings from the repository that wait for the operator, texts that cannot be one, and the accepted
 *  commands. `children` follow them; with `fold` they are behind one closed line together with the accepted commands. */
export function CommandsCard({ pid, tick, onListed, fold, children }: { pid: string; tick: number; onListed: (listed: boolean) => void; fold: boolean; children: ReactNode }) {
  const q = useAsync(() => api.commands(pid), [pid], tick)
  const listed = !!q.data
  useEffect(() => onListed(listed), [listed, onListed])  // until then the button to these cards has nowhere to go
  const act = useAction()
  const [saved, setSaved] = useState<Proposal | null>(null)  // what this operator last adopted
  const [typed, setTyped] = useState<Record<string, string>>({})  // what the person wrote in place of the architect's commands
  const d = q.data
  // The proposal on screen under each name. A reload never replaces it: only the operator's click does, so Adopt
  // always sends what they read.
  const [held, setHeld] = useState<Record<string, Proposal>>({})
  const first = d?.proposals.filter((p) => !(p.name in held)) ?? []
  if (first.length) setHeld({ ...held, ...Object.fromEntries(first.map((p) => [p.name, p])) })
  // Their own adoption is done once the list no longer has it: what comes next under that name is shown as it is.
  if (saved && held[saved.name] && held[saved.name].sha256 === saved.sha256 && d && !d.proposals.some((p) => p.name === saved.name)) {
    const { [saved.name]: _, ...rest } = held
    setHeld(rest)
  }
  // one shape in every state: what follows the commands is not started again when they arrive
  const page = (review: ReactNode, accepted: ReactNode) => <>{review}<Fold fold={fold}>{accepted}{children}</Fold></>
  if (q.error && !d) return page(<ErrorBox error={q.error} what="Could not load the commands to review." />, null)
  if (!d) return page(null, null)
  const adopt = async (p: Proposal) => {
    setSaved(null)
    const line = p.reason === ARCHITECT || p.reason === FOUND ? typed[p.name] : undefined
    if (await act.run(() => api.adoptCommand(pid, p.name, p.sha256, !!p.may_unask, line)) !== undefined) {
      setSaved(p)
      setTyped(({ [p.name]: _, ...rest }) => rest)
    }
    q.reload()
  }
  // the field alone: no proposal to accept, so the typed line itself is stored, and nothing runs before this yes
  const adoptTyped = async () => {
    setSaved(null)
    if (await act.run(() => api.adoptCommand(pid, 'test', undefined, false, typed['test'])) !== undefined) {
      setSaved({ name: 'test' } as Proposal)
      setTyped(({ test: _, ...rest }) => rest)
    }
    q.reload()
  }
  const inForce = saved && d.accepted.some((c) => c.name === saved.name)  // not once it is removed, here or elsewhere
  // nothing was found and nothing is accepted: the field to type a test command stands in the card alone
  const fieldAlone = !d.proposals.some((p) => p.name === 'test') && !d.accepted.some((c) => c.name === 'test')
  const review = d.proposals.length > 0 || d.skipped.length > 0 || inForce || fieldAlone
  return page(
      review && <>
      <h2 className="sec">{TO_REVIEW} <small>{d.proposals.length} proposed</small></h2>
      <section className="card stack cmds" aria-label={TO_REVIEW} tabIndex={-1}>
        {act.error && <ErrorBox error={act.error} what="Not saved." />}
        {inForce && <div className="note" role="status">Saved {NAMED[saved.name]?.what ?? title(saved.name)}.</div>}
        {d.proposals.map((latest) => {
          const p = held[latest.name] ?? latest
          const changed = p.sha256 !== latest.sha256
          return (
          <div key={p.name} role="group" aria-label={`Proposed ${p.argv ? 'command' : 'setting'} ${title(p.name)}`}>
            <h3>{title(p.name)}</h3>
            {changed && (
              <div className="errbox" role="alert"><Icon name="alert" /><div>This proposal changed since you opened it.{' '}
                <button className="btn btn-line btn-sm" onClick={() => setHeld({ ...held, [p.name]: latest })}>Show the new {title(p.name)}</button>
              </div></div>
            )}
            {p.argv
              ? <>
                  <code className="cmd-line"><Exact text={p.text} /></code>
                  <div className="cmd-meta">{p.shell ? 'Needs a shell. Runs as these words:' : 'Runs as these words, without a shell:'}</div>
                  <Argv argv={p.argv} />
                </>
              : <>
                  <div><Setting name={p.name} value={p.value} /></div>
                  <div className="cmd-meta">In force until you decide: <Setting name={p.name} value={latest.current} /></div>
                </>}
            {(p.reason === ARCHITECT || p.reason === FOUND) && <>
              <label className="cmd-meta">Or type the {NAMED[p.name]?.what} yourself
                <input type="text" value={typed[p.name] ?? p.text} onChange={(e) => setTyped({ ...typed, [p.name]: e.target.value })} />
              </label>
              {p.reason === ARCHITECT && <div className="cmd-meta">Adopting adds {NAMED[p.name]?.adds} to .moshpit/project.yaml, commits only that and then accepts it.</div>}
            </>}
            <div className="cmd-meta">
              {p.source_file && <>From <Exact text={p.source_file} />{p.source_commit && ` at ${p.source_commit.slice(0, 10)}`}. </>}
              <Exact text={p.reason} />
            </div>
            {p.may_unask && <div className="note">{UNASKED}</div>}
            {p.name === 'setup' && <div className="note">{SETUP_REACH}</div>}
            {p.name === 'mobile_start' && <div className="note">{START_RUNS}</div>}
            {latest.problem && <div className="errbox"><Icon name="alert" /><div>{latest.problem}</div></div>}
            <button className="btn btn-go cmd-act" disabled={act.busy || changed || !!latest.problem || ((p.reason === ARCHITECT || p.reason === FOUND) && typed[p.name]?.trim() === '')} onClick={() => adopt(p)}>
              <Icon name="check" />Adopt {title(p.name)}
            </button>
          </div>
          )
        })}
        {fieldAlone &&
          <div role="group" aria-label="Type a test command">
            <h3>{title('test')}</h3>
            <div className="cmd-meta">No test command is accepted yet. Type one; nothing runs until you accept it.</div>
            <label className="cmd-meta">Test command
              <input type="text" value={typed['test'] ?? ''} onChange={(e) => setTyped({ ...typed, test: e.target.value })} />
            </label>
            <button className="btn btn-go cmd-act" disabled={act.busy || !(typed['test'] ?? '').trim()} onClick={adoptTyped}>
              <Icon name="check" />Adopt test command
            </button>
          </div>}
        {d.skipped.map((s) => (
          <div key={s.name} role="group" aria-label={`Skipped command ${s.name}`}>
            <h3>Skipped: <Exact text={title(s.name)} /></h3>
            <code className="cmd-line"><Exact text={s.text} /></code>
            <div className="cmd-meta">This text from the repository cannot be {s.name in TITLE ? 'used' : 'a command'}: <Exact text={s.reason} /></div>
          </div>
        ))}
      </section>
      </>,
      <Accepted pid={pid} d={d} reload={q.reload} />)
}
