import { useCallback, useState } from 'react'
import { Link, Navigate, useNavigate, useParams } from 'react-router-dom'
import { api } from '../api'
import { useAsync } from '../hooks'
import { useStore } from '../store'
import { ErrorBox, Loading, PageHead, useAction } from '../ui'
import AttachReading from './AttachReading'

/** A reason of the cut in plain words: the countable ones take an article, the rest read as they are. */
const PHRASE: Record<string, string> = {
  picture: 'a picture', font: 'a font', link: 'a link', submodule: 'a submodule', 'lock file': 'a lock file',
}

/** The attached-folder page, until the person says yes. It says what moshpit found in the commit — the areas the files
 * cut into, folded with their counts, what is left out, the branch and the version, the GitHub lines only where the
 * upstream is known to be on GitHub and the first fetch worked — keeps the note, lets the person have the folder read,
 * and offers "Start the project" ("Skip reading" where reading is offered), which writes .moshpit/, keeps the note on
 * the project and makes the project. Nothing of the folder changes before that or the signature of what was read; after
 * it the person lands on the project's home page. On a phone the found, the note and Start come before the file
 * lists. */
export default function Attached() {
  const { aid } = useParams()
  const navigate = useNavigate()
  const q = useAsync(() => api.attach(aid!), [aid])
  const rq = useAsync(() => api.reading(aid!), [aid])
  const { refresh } = useStore()
  // the top bar counts the readers, and this page is not a project's, so no event tells it to look
  const look = useCallback(() => { rq.reload(); refresh() }, [rq.reload, refresh])
  const noteRun = useAction()
  const skipRun = useAction()
  const [note, setNote] = useState<string | null>(null)  // null until the person types: the box then shows the saved note
  const [saved, setSaved] = useState(false)
  const d = q.data

  if ((q.loading && !d) || (rq.loading && !rq.data)) return <><PageHead title="Your project" /><Loading /></>
  if (q.error || !d) return <><PageHead title="Your project" /><ErrorBox error={q.error} /></>
  // A started project has its own home page: whoever opens the old address of the folder lands there too.
  if (d.state === 'skipped') return <Navigate to={`/p/${d.id}`} replace />

  const looking = d.state === 'looking'
  const reading = rq.data?.on ? rq.data : null  // null: reading is not switched on, and this page only starts
  const open = looking || (d.state === 'reading' && reading !== null)  // before the yes
  const started = !!reading?.state
  const over = d.state === 'reading' && started && reading?.state !== 'running'
  const nothing = over && !reading?.stored  // nothing to sign: skipping is the way on, beside reading again
  const someRead = !!reading?.areas?.some((a) => a.state === 'read')  // read, and no line stored from it
  const noteText = note ?? (d.note ?? '')
  const save = () => noteRun.run(async () => {
    await api.saveAttachNote(d.id, noteText)
    setSaved(true)
    q.reload()
  })
  const start = () => skipRun.run(async () => {
    // an unsaved note is saved first: the start keeps what the person wrote
    if (noteText.trim() !== (d.note ?? '')) await api.saveAttachNote(d.id, noteText)
    await api.skipAttach(d.id)
    navigate(`/p/${d.id}`)
  })

  const uncommitted = d.folder.changed.length + d.folder.untracked.length
  const files = d.areas.reduce((n, a) => n + a.source + a.tests, 0)  // the counts stay true when a listing is capped
  // The GitHub lines show only where they are known: the upstream's remote names GitHub and the first fetch worked.
  const ghKnown = d.folder.upstream !== null && d.folder.github && !d.first_look.fetch_problem
  const ahead = d.folder.ahead ?? 0
  const behind = d.folder.behind ?? 0
  const ghLines: string[] = []
  if (ghKnown && ahead > 0) ghLines.push(ahead === 1 ? '1 commit is not on GitHub yet' : `${ahead} commits are not on GitHub yet`)
  if (ghKnown && behind > 0) ghLines.push(behind === 1 ? 'GitHub has 1 commit you do not have here' : `GitHub has ${behind} commits you do not have here`)
  if (ghKnown && ghLines.length === 0) ghLines.push('Same as GitHub')

  return (
    <>
      <PageHead title={started ? 'Reading your project' : 'Your project'} sub={`${d.name}, an existing project`} />
      {d.state === 'reading' && !open && <p className="note">moshpit is working on this folder elsewhere; this page only looks.</p>}
      {(d.state === 'to_sign' || d.state === 'signed') && <p className="note">This folder is signed in.</p>}
      {rq.error && <ErrorBox error={rq.error} />}
      {over && !nothing &&
        <p><Link className="btn btn-go" to={`/attach/${d.id}/built`}>Check what was read and sign</Link></p>}

      <div className="attach">
        <div className="attach-col">
          {open && reading && <AttachReading aid={d.id} view={reading} listing={d.areas} poll={look}
            reload={() => { look(); if (looking) q.reload() }} />}
          {looking && !reading && (
            <section className="panel attach-areas-panel" aria-label="Areas of your project">
              <h2>Areas of your project</h2>
              {d.areas.length === 0 && <p>No source files found.</p>}
              <ul className="attach-areas">
                {d.areas.map((a) => (
                  <li key={a.name}>
                    <details className="attach-area">
                      <summary className="attach-area-row"><b>{d.areas.length === 1 ? 'Whole project' : a.name}</b>
                        <span>{a.source + a.tests} files</span></summary>
                      <ul className="attach-files">{a.files.map((f) => <li key={f}><code>{f}</code></li>)}</ul>
                      {a.files.length < a.source + a.tests &&
                        <p className="attach-more">and {a.source + a.tests - a.files.length} more</p>}
                    </details>
                  </li>
                ))}
              </ul>
            </section>
          )}
          {open && !started && d.left_out.length > 0 && (
            <section className="panel attach-left-panel" aria-label="Left out">
              <h2>Left out</h2>
              {d.left_out.length > 5 ? (
                <details className="attach-left-fold">
                  <summary>{d.left_out_total} paths are left out</summary>
                  <ul className="attach-left">{d.left_out.map(([path, reason]) => <li key={path}>{path}, {PHRASE[reason] ?? reason}</li>)}</ul>
                  {d.left_out_total > d.left_out.length && <p className="attach-more">and {d.left_out_total - d.left_out.length} more</p>}
                </details>
              ) : (
                <ul className="attach-left">{d.left_out.map(([path, reason]) => <li key={path}>{path}, {PHRASE[reason] ?? reason}</li>)}</ul>
              )}
            </section>
          )}
          <section className="panel attach-found" aria-label="What moshpit found">
            <h2>What moshpit found</h2>
            <ul className="attach-left">
              <li>Branch <b>{d.branch}</b>, version <b>{d.commit.slice(0, 7)}</b></li>
              {ghLines.map((line) => <li key={line}>{line}</li>)}
              {uncommitted > 0 && <li>
                {uncommitted === 1 ? '1 file you have not committed is left out'
                  : `${uncommitted} files you have not committed are left out`}
              </li>}
              <li><b>{files}</b> files in {d.areas.length === 1 ? 'the whole project' : `${d.areas.length} areas`}</li>
            </ul>
          </section>
        </div>

        {open && (
          <div className="attach-col">
            <section className="panel attach-note">
              <h2>{started ? 'While you wait' : 'What do you want next?'}</h2>
              <p>Write down what you want. It is kept in your notes.</p>
              <textarea aria-label="What do you want next?" rows={4} maxLength={2000} value={noteText} disabled={noteRun.busy}
                onChange={(e) => { setNote(e.target.value); setSaved(false) }}
                placeholder="For example: customers should pay by card" />
              {saved && <p className="attach-saved" role="status">Note saved</p>}
              {noteRun.error && <p className="errbox" role="alert">{noteRun.error}</p>}
              <button className="btn btn-go" disabled={noteRun.busy || noteText.trim() === (d.note ?? '')} onClick={save}>Save note</button>
            </section>

            {(!started || nothing) && <section className="panel attach-start" aria-label="Start">
              <h2>{nothing ? (someRead ? 'Nothing to sign' : 'Nothing was read') : reading ? 'I know this project' : 'Start'}</h2>
              <p>moshpit starts without reading the whole project. The agents read only the part they change. This adds a
                .moshpit folder to your project and commits it. If the project has no git name yet, moshpit sets one for it.</p>
              {skipRun.error && <p className="errbox" role="alert">{skipRun.error}</p>}
              <button className={reading ? 'btn btn-line' : 'btn btn-go'} disabled={skipRun.busy} onClick={start}>
                {reading ? 'Skip reading' : 'Start the project'}</button>
            </section>}
          </div>
        )}
      </div>
    </>
  )
}