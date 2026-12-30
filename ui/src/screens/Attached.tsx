import { useEffect, useRef, useState } from 'react'
import { useParams } from 'react-router-dom'
import { api } from '../api'
import { useAsync } from '../hooks'
import { ErrorBox, Loading, PageHead, useAction } from '../ui'

/** The attached-folder page (MOSH-323 1d). An attached folder is not a project yet: this page only looks. It lists the
 * areas the files cut into and what is left out, keeps the "While you wait" note, and offers the one yes, "Skip
 * reading", which writes .moshpit/ and makes the project. Nothing is read from the folder and nothing of it changes
 * before that yes. */
export default function Attached() {
  const { aid } = useParams()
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

  if (q.loading && !d) return <><PageHead title="Reading your project" /><Loading /></>
  if (q.error || !d) return <><PageHead title="Reading your project" /><ErrorBox error={q.error} /></>

  const looking = d.state === 'looking'
  const save = () => noteRun.run(async () => {
    await api.saveAttachNote(d.id, note)
    setSaved(true)
    q.reload()
  })
  const skip = () => skipRun.run(async () => { await api.skipAttach(d.id); q.reload() })

  return (
    <>
      <PageHead title="Reading your project" sub={`${d.name}, an existing project`} />
      {d.state === 'skipped' && <p className="note">You skipped the reading; the project is started. Nothing else is read.</p>}
      {d.state === 'reading' && <p className="note">The folder is being read elsewhere; this page only looks.</p>}
      {(d.state === 'to_sign' || d.state === 'signed') && <p className="note">This folder is signed in; the reading is done.</p>}

      <div className="attach">
        <div className="attach-col">
          {looking && (
            <section className="panel" aria-label="Reading by area">
              <h2>Reading by area</h2>
              {d.areas.length === 0 && <p>No source files to read.</p>}
              <ul className="attach-areas">
                {d.areas.map((a) => (
                  <li key={a.name}>
                    <div className="attach-area-row"><b>{a.name}</b><span>{a.files.length} files</span></div>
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
                {d.left_out.map(([path, reason]) => <li key={path}><code>{path}</code> — {reason}</li>)}
              </ul>
            </section>
          )}
        </div>

        {looking && (
          <div className="attach-col">
            <section className="panel">
              <h2>While you wait</h2>
              <p>You can already write down what you want. It is kept for "Where next".</p>
              <textarea aria-label="While you wait" rows={4} maxLength={2000} value={note} disabled={noteRun.busy}
                onChange={(e) => { setNote(e.target.value); setSaved(false) }}
                placeholder="For example: customers should pay by card" />
              {saved && <p className="attach-saved" role="status">Note saved</p>}
              {noteRun.error && <p className="errbox" role="alert">{noteRun.error}</p>}
              <button className="btn btn-go" disabled={noteRun.busy || !note.trim()} onClick={save}>Save note</button>
            </section>

            <section className="panel" aria-label="I know this project">
              <h2>I know this project</h2>
              <p>Skip the reading and go straight to the project. The agents then read only the area they change. This
                writes .moshpit/ and commits it; if this repository has no git name yet, moshpit sets one so your own
                later commits there use it.</p>
              {skipRun.error && <p className="errbox" role="alert">{skipRun.error}</p>}
              <button className="btn btn-go" disabled={skipRun.busy} onClick={skip}>Skip reading</button>
            </section>
          </div>
        )}
      </div>
    </>
  )
}