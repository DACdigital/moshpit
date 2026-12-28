import { Fragment, useState } from 'react'
import { type Done, type TryIt } from '../api'
import { Icon } from '../lib/avatar'
import { useProject } from '../Shell'
import { ErrorBox, useAction } from '../ui'
import { Exact } from './Commands'
import { copy } from './Discovery'

const NEWEST = 3

/** What the home page shows under the card when all tasks are done. */
export function Finished({ done }: { done: Done }) {
  const { addNote } = useProject()
  return (
    <>
      <p><button className="btn btn-line" onClick={addNote}><Icon name="pen" />Give feedback</button></p>
      {done.try_it && <Try {...done.try_it} />}
      <section aria-label="What was built">
        <h2>What was built</h2>
        <ul>{done.tasks.map((t) => (
          <li key={t.id}>
            <span>{t.title}</span>
            {t.pr_url?.startsWith('https://')
              ? <a href={t.pr_url} target="_blank" rel="noreferrer">{t.pr_number ? `#${t.pr_number}` : 'pull request'}</a>
              : <span className="how">merged into main</span>}
          </li>))}
        </ul>
      </section>
      <Decided done={done} />
    </>
  )
}

function Try({ command, address, folder }: TryIt) {
  const run = useAction()
  const [copied, setCopied] = useState(false)
  return (
    <section aria-label="Try it">
      <h2>Try it</h2>
      <p className="how">Run it in <span className="mono">{folder}</span></p>
      <div className="try">
        {/* Only an accented Latin letter, or one of a short list, stays plain; every other character outside printable ASCII is named, look-alikes included. */}
        <code>{command.split('\n').map((line, i) => <Fragment key={i}>{i > 0 && '\n'}<Exact text={line} accentsPlain /></Fragment>)}</code>
        <button className="btn btn-line btn-sm" onClick={() => run.run(async () => { await copy(command); setCopied(true) })}>{copied ? 'Copied' : 'Copy'}</button>
      </div>
      {address && <p className="how">Then open <a href={address} target="_blank" rel="noreferrer">{address}</a></p>}
      {run.error && <ErrorBox error={run.error} />}
    </section>
  )
}

function Decided({ done: { decisions, signed } }: { done: Done }) {
  const [all, setAll] = useState(false)
  const [open, setOpen] = useState<string[]>([])
  const n = decisions.length
  const signedLine = signed.length > 0 && <p className="how">The lead also signed {signed.join(' and ')} for you.</p>
  if (!n) return <>{signedLine}</>
  const title = `The lead decided ${n} ${n === 1 ? 'thing' : 'things'} for you`
  return (
    <section aria-label={title}>
      <h2>{title}</h2>
      <ul>{decisions.slice(0, all ? n : NEWEST).map((d) => {
        const shown = open.includes(d.id)
        return (
          <li key={d.id}>
            <button className="decision" aria-expanded={shown} onClick={() => setOpen(shown ? open.filter((x) => x !== d.id) : [...open, d.id])}>
              <span className="num">{d.id}</span><span className="q">{d.question}</span><span aria-hidden="true">{shown ? '−' : '+'}</span>
            </button>
            {shown && <p className="answer">{d.answer}</p>}
          </li>)
      })}
      </ul>
      {!all && n > NEWEST && <button className="linkbtn" onClick={() => setAll(true)}>Show all {n}</button>}
      {(all || n <= NEWEST) && signedLine}
    </section>
  )
}
