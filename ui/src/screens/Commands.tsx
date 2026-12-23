import { Fragment, useState, type ReactNode } from 'react'
import { api } from '../api'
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

/** Commands from the repository that wait for the operator, and old values that cannot be one. */
export function CommandsCard({ pid, tick }: { pid: string; tick: number }) {
  const q = useAsync(() => api.commands(pid), [pid], tick)
  const act = useAction()
  const [saved, setSaved] = useState<string | null>(null)
  const d = q.data
  // The sha256 the operator has seen under each name. A reload that brings another keeps Adopt off until they say so.
  const [seen, setSeen] = useState<Record<string, string>>({})
  const first = d?.proposals.filter((p) => !(p.name in seen)) ?? []
  if (first.length) setSeen({ ...seen, ...Object.fromEntries(first.map((p) => [p.name, p.sha256])) })
  if (q.error && !d) return <ErrorBox error={q.error} what="Could not load the commands to review." />
  if (!d || (!d.proposals.length && !d.skipped.length && !saved)) return null
  const adopt = async (name: string, sha256: string) => {
    setSaved(null)
    if (await act.run(() => api.adoptCommand(pid, name, sha256)) !== undefined) setSaved(name)
    q.reload()
  }
  return (
    <>
      <h2 className="sec">Commands to review <small>{d.proposals.length} proposed</small></h2>
      <section className="card stack cmds" aria-label="Commands to review">
        {d.proposals.length > 0 && <div className="note">Adopting saves it; setup and tests still use the old value for now</div>}
        {d.blocked && <div className="errbox"><Icon name="alert" /><div>{d.blocked}</div></div>}
        {act.error && <ErrorBox error={act.error} what="Not saved." />}
        {saved && <div className="note" role="status">Saved {saved}.</div>}
        {d.proposals.map((p) => {
          const changed = p.name in seen && seen[p.name] !== p.sha256
          return (
          <div key={p.name} role="group" aria-label={`Proposed command ${p.name}`}>
            <h3>{p.name}</h3>
            {changed && (
              <div className="errbox" role="alert"><Icon name="alert" /><div>This proposal changed since you opened it.{' '}
                <button className="btn" onClick={() => setSeen({ ...seen, [p.name]: p.sha256 })}>I have read the new {p.name}</button>
              </div></div>
            )}
            <code className="cmd-line"><Exact text={p.text} /></code>
            <div className="cmd-meta">{p.shell ? 'Needs a shell. Runs as these words:' : 'Runs as these words, without a shell:'}</div>
            <ol className="cmd-argv">{p.argv.map((a, i) => <li key={i}><code><Exact text={a} /></code></li>)}</ol>
            <div className="cmd-meta">
              {p.source_file && <>From <Exact text={p.source_file} />{p.source_commit && ` at ${p.source_commit.slice(0, 10)}`}. </>}
              <Exact text={p.reason} />
            </div>
            <button className="btn btn-go cmd-adopt" disabled={act.busy || !!d.blocked || changed} onClick={() => adopt(p.name, p.sha256)}>
              <Icon name="check" />Adopt {p.name}
            </button>
          </div>
          )
        })}
        {d.skipped.map((s) => (
          <div key={s.name} role="group" aria-label={`Skipped command ${s.name}`}>
            <h3>Skipped: <Exact text={s.name} /></h3>
            <code className="cmd-line"><Exact text={s.text} /></code>
            <div className="cmd-meta">This old value cannot be a command: <Exact text={s.reason} /></div>
          </div>
        ))}
      </section>
    </>
  )
}
