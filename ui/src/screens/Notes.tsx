import { useCallback, useRef, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { api, type FeedbackNote } from '../api'
import { useAsync } from '../hooks'
import { useProject } from '../Shell'
import { useStore } from '../store'
import { ErrorBox, Loading, Modal, PageHead, Time, useAction } from '../ui'

const PAGES: Record<string, string> = {
  '': 'Home', approvals: 'Approvals', 'spec-review': 'Spec review', roadmap: 'Roadmap', outcomes: 'Outcomes', inbox: 'PO inbox',
  questions: 'Open questions', discovery: 'Discovery', design: 'Design', crew: 'Crew', compare: 'Compare', time: 'Time',
  runs: 'Runs', gates: 'Gates', audit: 'Audit', notes: 'Notes',
}

/** The name of the page a path of this UI shows, as its menu says it. */
function pageName(path: string): string {
  if (path === '/') return 'All projects'
  if (path === '/new') return 'New project'
  const part = path.startsWith('/p/') ? path.split('/')[3] ?? '' : path.split('/')[1]
  return PAGES[part] ?? path
}

// what was typed and not saved, by project ('' outside one): closing the dialog by accident loses nothing
const drafts = new Map<string, string>()

export function NoteDialog({ pid, page, count, onClose, onSaved }: { pid?: string; page: string; count?: number; onClose: () => void; onSaved: () => void }) {
  const projects = useStore().overview?.projects ?? []
  const [text, setText] = useState(() => drafts.get(pid ?? '') ?? '')
  const [picked, setPicked] = useState(() => (projects.length === 1 ? projects[0].id : ''))
  const run = useAction()
  const to = pid ?? picked
  const name = projects.find((p) => p.id === pid)?.name ?? pid
  const write = (v: string) => { drafts.set(pid ?? '', v); setText(v) }
  const saving = useRef(false)
  saving.current = run.busy
  // nothing closes the dialog while it saves: a failure must find it open, with the text
  const close = useCallback(() => { if (!saving.current) onClose() }, [onClose])
  const save = () => run.run(async () => {
    await api.writeNote(to, text, page)
    drafts.delete(pid ?? '')
    onSaved()
  })
  return (
    <Modal title="New note" onClose={close}>
      {pid ? <p className="note-where">{name}, written on the {pageName(page)} page</p> : (
        <div className="field">
          <label htmlFor="note-project">Project</label>
          <select id="note-project" value={picked} onChange={(e) => setPicked(e.target.value)}>
            <option value="">Pick a project</option>
            {projects.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
          </select>
        </div>
      )}
      <div className="field">
        <label htmlFor="note-text">Note</label>
        <textarea id="note-text" rows={4} maxLength={2000} value={text} disabled={run.busy} onChange={(e) => write(e.target.value)} />
      </div>
      {run.error && <p className="note-lost" role="alert">Not saved. {run.error}</p>}
      <div className="row note-acts">
        <Link to={pid ? `/p/${pid}/notes` : '/notes'} onClick={(e) => { if (run.busy) e.preventDefault(); else close() }}>{count === undefined ? 'All notes' : `All notes (${count})`}</Link>
        <span className="grow" />
        <button className="btn btn-no" disabled={run.busy} onClick={() => { drafts.delete(pid ?? ''); close() }}>Cancel</button>
        <button className="btn btn-go" disabled={run.busy || !text.trim() || !to} onClick={save}>Save note</button>
      </div>
    </Modal>
  )
}

export default function Notes() {
  const { pid } = useParams()
  const { notesSaved } = useProject()
  const q = useAsync(api.notes, [], notesSaved)
  const all = q.data?.items ?? []
  const mine = (n: FeedbackNote) => (n.project_id === pid ? 0 : 1)
  const items = [...all].sort((a, b) => mine(a) - mine(b))  // stable: newest first within each part
  return (
    <>
      <PageHead title="Notes" sub="All projects" />
      {q.error && <ErrorBox error={q.error} />}
      {q.loading && !q.data && <Loading />}
      {q.data && !items.length && <p>No notes yet. Write one from any page.</p>}
      {items.length > 0 && (
        <section aria-label="Open notes">
          <ul className="notes">{items.map((n) => (
            <li key={n.id} className="panel">
              <div className="txt">{n.text}</div>
              <div className="meta">{n.project}, {pageName(n.page)} page. {n.author}, <Time ts={n.created_at} /></div>
            </li>))}
          </ul>
        </section>
      )}
    </>
  )
}
