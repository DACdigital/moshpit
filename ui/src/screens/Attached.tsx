import { useEffect, useRef, useState } from 'react'
import { Navigate, useNavigate, useParams } from 'react-router-dom'
import { api } from '../api'
import { useAsync } from '../hooks'
import { ErrorBox, Loading, PageHead, useAction } from '../ui'

/** A reason of the cut in plain words: the countable ones take an article, the rest read as they are. */
const PHRASE: Record<string, string> = {
  picture: 'a picture', font: 'a font', link: 'a link', submodule: 'a submodule', 'lock file': 'a lock file',
}

/** The attached-folder page. An attached folder is not a project yet: this page only looks. It says what moshpit
 * found in the commit — the areas the files cut into, what is left out, the branch and the version, whether the folder
 * is the same as GitHub when that is known without a new call — keeps the note, and offers the one yes, "Start the
 * project", which writes .moshpit/ and makes the project. Nothing is read from the folder and nothing of it changes
 * before that yes; after it the person lands on the project's home page. */
export default function Attached() {
  const { aid } = useParams()
  const navigate = useNavigate()
  const q = useAsync(() => api.attach(aid!), [aid])
  const noteRun = useAction()
  const skipRun = useAction()
  const [note, setNote] = useState('')
  const [saved, setSaved] = useState(false)
  const seeded = useRef(false)
  useEffect(() => {
    if (q.data && !seeded.current) { setNote(q.data.note ?? ''); seeded.current = true }
  }, [q.data])
  const d = q.data

  if (q.loading && !d) return <><PageHead title="Your project" /><Loading /></>
  if (q.error || !d) return <><PageHead title="Your project" /><ErrorBox error={q.error} /></>
  // A started project has its own home page: whoever opens the old address of the folder lands there too.
  if (d.state === 'skipped') return <Navigate to={`/p/${d.id}`} replace />

  const looking = d.state === 'looking'
  const save = () => noteRun.run(async () => {
    await api.saveAttachNote(d.id, note)
    setSaved(true)
    q.reload()
  })
  const start = () => skipRun.run(async () => { await api.skipAttach(d.id); navigate(`/p/${d.id}`) })

  const uncommitted = d.folder.changed.length + d.folder.untracked.length
  const files = d.areas.reduce((n, a) => n + a.files.length, 0)
  // The refs already in the folder say whether it is the same as GitHub; nothing is fetched for this page.
  const github = d.folder.upstream === null ? null
    : d.folder.ahead === 0 && d.folder.behind === 0 ? 'Same as GitHub'
    : `${d.folder.ahead} ahead, ${d.folder.behind} behind GitHub`

  return (
    <>
      <PageHead title="Your project" sub={`${d.name}, an existing project`} />
      {d.state === 'reading' && <p className="note">The folder is being read elsewhere; this page only looks.</p>}
      {(d.state === 'to_sign' || d.state === 'signed') && <p className="note">This folder is signed in; the reading is done.</p>}

      <div className="attach">
        <div className="attach-col">
          {looking && (
            <section className="panel" aria-label="Areas of your project">
              <h2>Areas of your project</h2>
              {d.areas.length === 0 && <p>No source files to read.</p>}
              <ul className="attach-areas">
                {d.areas.map((a) => (
                  <li key={a.name}>
                    <div className="attach-area-row"><b>{a.name === 'top-level files' ? 'Whole project' : a.name}</b>
                      <span>{a.files.length} files</span></div>
                    <ul className="attach-files">{a.files.map((f) => <li key={f}><code>{f}</code></li>)}</ul>
                  </li>
                ))}
              </ul>
            </section>
          )}
          {looking && d.left_out.length > 0 && (
            <section className="panel" aria-label="Left out">
              <h2>Left out</h2>
              <ul className="attach-left">
                {d.left_out.map(([path, reason]) => <li key={path}>{path}, {PHRASE[reason] ?? reason}</li>)}
              </ul>
            </section>
          )}
          <section className="panel" aria-label="What moshpit found">
            <h2>What moshpit found</h2>
            <ul className="attach-left">
              <li>Branch <b>{d.branch}</b>, version <b>{d.commit.slice(0, 7)}</b></li>
              {github && <li>{github}</li>}
              {uncommitted > 0 && <li>
                {uncommitted === 1 ? '1 file you have not committed is left out'
                  : `${uncommitted} files you have not committed are left out`}
              </li>}
              <li><b>{files}</b> files in {d.areas.length === 1 ? 'the whole project' : `${d.areas.length} areas`}</li>
            </ul>
          </section>
        </div>

        {looking && (
          <div className="attach-col">
            <section className="panel">
              <h2>What do you want next?</h2>
              <p>Write down what you want. It is kept in your notes.</p>
              <textarea aria-label="What do you want next?" rows={4} maxLength={2000} value={note} disabled={noteRun.busy}
                onChange={(e) => { setNote(e.target.value); setSaved(false) }}
                placeholder="For example: customers should pay by card" />
              {saved && <p className="attach-saved" role="status">Note saved</p>}
              {noteRun.error && <p className="errbox" role="alert">{noteRun.error}</p>}
              <button className="btn btn-go" disabled={noteRun.busy || !note.trim()} onClick={save}>Save note</button>
            </section>

            <section className="panel" aria-label="Start">
              <h2>Start</h2>
              <p>moshpit starts without reading the whole project. The agents read only the part they change. This adds a
                .moshpit folder to your project and commits it. If the project has no git name yet, moshpit sets one for it.</p>
              {skipRun.error && <p className="errbox" role="alert">{skipRun.error}</p>}
              <button className="btn btn-go" disabled={skipRun.busy} onClick={start}>Start the project</button>
            </section>
          </div>
        )}
      </div>
    </>
  )
}