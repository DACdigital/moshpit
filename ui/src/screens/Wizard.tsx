import { useEffect, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { api, ApiError, isMissing, type ProjectType, type SourceDraft } from '../api'
import { useAsync } from '../hooks'
import { Icon } from '../lib/avatar'
import { useStore } from '../store'
import { ErrorBox, PageHead, useAction } from '../ui'
import { SourceForm, kindName } from './Sources'

const FALLBACK_TYPES: ProjectType[] = [
  { id: 'generic', name: 'Generic software', description: 'A normal app or service.' },
  { id: 'ai', name: 'AI feature', description: 'Machine learning or model work with a test set.' },
  { id: 'llm', name: 'LLM app', description: 'An app built on a language model.' },
  { id: 'integration', name: 'Integration', description: 'Connects existing systems.' },
  { id: 'mobile', name: 'Mobile app', description: 'iOS or Android.' },
  { id: 'small', name: 'Small tool', description: 'A script or a small utility.' },
]

const slug = (s: string) => s.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '')

export default function Wizard() {
  const nav = useNavigate()
  const { refresh } = useStore()
  const [step, setStep] = useState(1)
  const [name, setName] = useState('')
  const [repo, setRepo] = useState('')
  const [create, setCreate] = useState(true)
  const [type, setType] = useState('generic')
  const [share, setShare] = useState(1)
  const [msg, setMsg] = useState('')
  const [srcs, setSrcs] = useState<SourceDraft[]>([])
  const act = useAction()
  const types = useAsync(() => api.projectTypes(), [])
  const kinds = useAsync(() => api.sourceKinds(), [])
  const list = types.data && types.data.length ? types.data : FALLBACK_TYPES
  const typesMissing = !!types.error && isMissing(types.error)

  const [picking, setPicking] = useState(false)
  const [pickErr, setPickErr] = useState('')
  const [narrow, setNarrow] = useState(() => window.matchMedia('(max-width: 900px), (pointer: coarse)').matches)
  useEffect(() => {
    const m = window.matchMedia('(max-width: 900px), (pointer: coarse)')
    const on = () => setNarrow(m.matches)
    m.addEventListener('change', on)
    return () => m.removeEventListener('change', on)
  }, [])
  // The dialog opens on the moshpit computer. Cancel leaves the field as it was; every failure leaves the typed path usable.
  const choose = async () => {
    setPicking(true)
    setPickErr('')
    try {
      const r = await api.chooseFolder()
      if (!r.cancelled && r.path) setRepo(r.path)
    } catch (e) {
      // A typed path gets the same guard and the same config, so a path or config error never offers typing as the way out.
      const say = (m: string) => (/[.!?]$/.test(m) ? m : `${m}.`) // server messages have no final period
      setPickErr(e instanceof ApiError && e.code === 'NO_DESKTOP'
        ? 'The moshpit computer has no desktop to show a dialog on. Type the path instead.'
        : e instanceof ApiError && e.code === 'PATH_OUTSIDE_ROOTS'
          ? `${say(e.message)} The folders moshpit may use are listed under fs.roots in the moshpit config file.`
        : e instanceof ApiError && (e.code.startsWith('PATH_') || e.code === 'FS_ROOTS_INVALID' || e.code === 'FS_DIALOG_TIMEOUT_INVALID')
          ? say(e.message)
        : e instanceof Error ? `${say(e.message)} Type the path instead.` : 'The folder dialog failed. Type the path instead.')
    } finally {
      setPicking(false)
    }
  }

  const ok1 = name.trim().length > 0 && repo.trim().length > 0
  const submit = async () => {
    const body = { name: name.trim(), repo_path: repo.trim(), create_repo: create, project_type: type, share, first_message: msg.trim() || undefined, sources: srcs.length ? srcs : undefined }
    const p = await act.run(() => api.createProject(body))
    if (p) { refresh(); nav(msg.trim() ? `/p/${p.id}/discovery` : `/p/${p.id}`) }
  }

  return (
    <div className="wiz">
      <PageHead title="New project" sub="Four steps to the stage" />
      <div className="steps" aria-label="Steps">
        {['Name and repo', 'Type and share', 'Sources', 'What to build'].map((t, i) => (
          <div key={t} className={`s ${step === i + 1 ? 'on' : step > i + 1 ? 'done' : ''}`}>{i + 1}. {t}</div>
        ))}
      </div>
      <div className="card">
        {step === 1 && (
          <>
            <div className="field">
              <label htmlFor="w-name">Project name</label>
              <input id="w-name" type="text" value={name} onChange={(e) => setName(e.target.value)} placeholder="Invoice reconciler" autoFocus />
              {name.trim() && <span className="help">Project id: <code>{slug(name)}</code></span>}
            </div>
            <div className="field">
              <label htmlFor="w-repo">Repo folder (on this machine)</label>
              <div className="pick">
                <input id="w-repo" type="text" value={repo} onChange={(e) => setRepo(e.target.value)} placeholder="/home/you/projects/invoice-reconciler" />
                <button type="button" className="btn btn-line" disabled={picking} onClick={choose}><Icon name="folder" />{picking ? 'Waiting for the dialog' : 'Choose folder...'}</button>
              </div>
              {(narrow || picking) && <span className="help" role="note">The folder dialog opens on the moshpit computer.</span>}
              {pickErr && <span className="help pick-err" role="alert">{pickErr}</span>}
              <span className="help">The code lives here. moshpit adds a <code>.moshpit/</code> folder with roles, gates and the brief.</span>
            </div>
            <label className="check"><input type="checkbox" checked={create} onChange={(e) => setCreate(e.target.checked)} />Create the folder and run <code>git init</code> if it does not exist</label>
          </>
        )}
        {step === 2 && (
          <>
            <div className="field">
              <span className="lbl">Project type</span>
              <span className="help">Sets the questions the analyst and the architect ask in Discovery.</span>
              {typesMissing && <div className="note">The type list comes from the backend and is not available yet. Showing the standard types.</div>}
              <div className="types" role="group" aria-label="Project type">
                {list.map((t) => (
                  <button key={t.id} type="button" className="opt" aria-pressed={type === t.id} onClick={() => setType(t.id)}>
                    <b>{t.name}</b><span>{t.description}</span>
                  </button>
                ))}
              </div>
            </div>
            <div className="field">
              <label htmlFor="w-share">Share of the crew limit</label>
              <input id="w-share" type="number" min={0.1} step={0.5} value={share} onChange={(e) => setShare(Math.max(0.1, Number(e.target.value) || 1))} style={{ maxWidth: 140 }} />
              <span className="help">Weight for fair share (agent slots). A project with 2 gets twice the slots of a project with 1 when both are busy. Leave at 1 if unsure.</span>
            </div>
          </>
        )}
        {step === 3 && (
          <div className="field">
            <span className="lbl">What already exists?</span>
            <span className="help">Paste links to where this project was already discussed (chat, files, sheets, mail, wiki, web pages), as many as you like, or paste notes.
              The Crate Diggers read each one with read-only tools and save a snapshot in the repo. The analyst and the architect read them first and ask only about the gaps. Optional.</span>
            {srcs.length > 0 && (
              <div className="srcs" style={{ margin: '8px 0' }}>
                {srcs.map((x, i) => (
                  <div key={i} className="src">
                    <span className="pill">{kindName(kinds.data ?? [], x.kind)}</span>
                    <span className="t">{x.kind === 'text' ? (x.note || `${x.text!.slice(0, 60)}...`) : x.ref}</span>
                    {x.note && x.kind !== 'text' && <span className="muted" style={{ fontSize: 12 }}>{x.note}</span>}
                    <button className="btn btn-line btn-sm" aria-label="Remove source" onClick={() => setSrcs(srcs.filter((_, j) => j !== i))}><Icon name="x" /></button>
                  </div>
                ))}
              </div>
            )}
            <SourceForm kinds={kinds.data ?? []} have={srcs.map((x) => x.ref)} onAdd={(ds) => setSrcs([...srcs, ...ds])} />
          </div>
        )}
        {step === 4 && (
          <div className="field">
            <label htmlFor="w-msg">What do you want to build?</label>
            <textarea id="w-msg" value={msg} onChange={(e) => setMsg(e.target.value)} rows={7} autoFocus
              placeholder="In a few lines: who is it for, what should it do, why now. The analyst will ask the rest." />
            <span className="help">This is your first message in Discovery. It starts the analyst and the architect{srcs.length ? ', right after the sources are fetched' : ''}. You can skip it and write later.</span>
          </div>
        )}
        {act.error && <ErrorBox error={act.error} />}
        <div className="row" style={{ marginTop: 16 }}>
          {step > 1 ? <button className="btn btn-line" onClick={() => setStep(step - 1)}>Back</button> : <Link to="/" className="btn btn-line">Cancel</Link>}
          <span className="grow" />
          {step < 4
            ? <button className="btn btn-go" disabled={step === 1 && !ok1} onClick={() => setStep(step + 1)}>Next<Icon name="chevron" /></button>
            : <button className="btn btn-go" disabled={act.busy || !ok1} onClick={submit}><Icon name="play" />{act.busy ? 'Creating' : msg.trim() ? 'Create and start Discovery' : 'Create project'}</button>}
        </div>
      </div>
    </div>
  )
}
