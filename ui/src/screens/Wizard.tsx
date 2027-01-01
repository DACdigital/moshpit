import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { api, ApiError, errText, ON_COMPUTER, isMissing, type ProjectType, type SourceDraft } from '../api'
import { useAsync } from '../hooks'
import { Icon } from '../lib/avatar'
import { DEFAULT_MAX_AGENTS, PRIORITIES, PRIORITY_HELP, globalLimitText } from '../lib/limits'
import { useStore } from '../store'
import { ErrorBox, PageHead } from '../ui'
import { SourceForm, kindName, draftTabs, modeLabel, emptyDraft, firstRefKind, type FormDraft } from './Sources'

const FALLBACK_TYPES: ProjectType[] = [
  { id: 'generic', name: 'Generic software', description: 'A normal app or service.' },
  { id: 'ai', name: 'AI feature', description: 'Machine learning or model work with a test set.' },
  { id: 'llm', name: 'LLM app', description: 'An app built on a language model.' },
  { id: 'integration', name: 'Integration', description: 'Connects existing systems.' },
  { id: 'mobile', name: 'Mobile app', description: 'iOS or Android.' },
  { id: 'small', name: 'Small tool', description: 'A script or a small utility.' },
]

const slug = (s: string) => s.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '')

const CREATE_WAIT_MS = 60_000  // a create request that never answers is a lost answer after this long
const LOOK_WAIT_MS = 10_000    // a lookup that takes longer than this is abandoned
const LOST_TEXT = 'The answer did not come. The project may have been created anyway.'

const sameFolder = (a: string, b: string) => a.replace(/\/+$/, '') === b.replace(/\/+$/, '')

/** What went wrong with the last press. `token` ties a late lookup to the press that started it, so a slow answer
 * never links a later press's message. A lost answer (`lost`) may still have created the project: `repo` is the typed
 * folder, `pid` the id the name makes, `first` whether the press carried a first message. When a lookup finds the
 * project it adds `to` (where the link leads) and names it: `name` and `folder`. */
type Fail = { text: string; token: number; lost: boolean; repo?: string; pid?: string; first?: boolean; to?: string; name?: string; folder?: string }

/** The project of a press, on the server's terms: the one whose stored folder is the folder that was typed, else the
 * one whose id the name makes. The server stores the real path, so a typed link never equals it — the id match is
 * what finds it, and the line names the folder it was found on. `idFirst` when the server answered that the id already
 * exists: the project of that message is the one with that id, and a project that only sits on the typed folder is
 * not the one it named. */
const findProject = async (signal: AbortSignal, repo: string, pid: string, idFirst = false) => {
  const items = (await api.projects(signal)).items
  const byFolder = items.find((x) => sameFolder(x.repo_path, repo))
  const byId = items.find((x) => x.id === pid)
  return idFirst ? byId || byFolder : byFolder || byId
}

export default function Wizard() {
  const nav = useNavigate()
  const { refresh } = useStore()
  const [step, setStep] = useState(1)
  const [name, setName] = useState('')
  const [repo, setRepo] = useState('')
  const [create, setCreate] = useState(true)
  const [picked, setPicked] = useState<string[]>(['generic'])
  const [share, setShare] = useState(1)
  const [maxAgents, setMaxAgents] = useState<number | '' | null>(null)  // null: the server's default; '': emptied while editing
  const [msg, setMsg] = useState('')
  const [srcs, setSrcs] = useState<SourceDraft[]>([])
  const [creating, setCreating] = useState(false)
  const [fail, setFail] = useState<Fail | null>(null)
  const [draft, setDraft] = useState<FormDraft | null>(null)  // the source form's draft, kept here so typed material outlives Back and Next: the form remounts every step
  const [srcWait, setSrcWait] = useState(false)  // Create was pressed while the draft held unadded material: say to press Add instead of dropping it silently
  const [offer, setOffer] = useState<string | null>(null)  // the folder the check said holds code; null: no offer
  const [offerAttach, setOfferAttach] = useState<string | null>(null)  // the attach row the check named for that folder; null: no row waits for it
  const [offerErr, setOfferErr] = useState('')  // what a refused "Look at it first" said
  const [looking, setLooking] = useState(false)  // "Look at it first" is making the row: the offer's controls are off while it runs
  const repoNow = useRef('')  // the folder as it is now: a check that answers late belongs to the folder that was typed when it was pressed
  const typeFolder = (v: string) => { repoNow.current = v; setRepo(v); setOffer(null); setOfferAttach(null); setOfferErr('') }
  const types = useAsync(() => api.projectTypes(), [])
  const kinds = useAsync(() => api.sourceKinds(), [])
  const queue = useAsync(() => api.queue(), [])
  const defaultAgents = queue.data?.default_max_agents ?? DEFAULT_MAX_AGENTS
  const agents = maxAgents === null ? defaultAgents : Number(maxAgents)  // '': 0, so ok2 keeps Next off until the field holds 1-200
  const cap = queue.data ? queue.data.cap : undefined  // null: no global limit; undefined: not loaded
  const toggle = (id: string) => setPicked(picked.includes(id) ? picked.filter((x) => x !== id) : [...picked, id])
  const list = types.data && types.data.length ? types.data : FALLBACK_TYPES
  const typesMissing = !!types.error && isMissing(types.error)
  const formDraft = draft ?? emptyDraft(firstRefKind(kinds.data ?? []))  // the form's draft: the wizard owns it from the first render
  const waitingTabs = draftTabs(formDraft, srcs.map((x) => x.ref))  // the tabs holding material Add has not taken — on any tab, not just the selected one: a create must not drop it
  const draftWaits = waitingTabs.length > 0
  // The Create word names those tabs: one, "Links"; several, "Links and Notes".
  const tabNames = waitingTabs.map((m) => modeLabel[m])
  const tabWord = tabNames.length > 1 ? `${tabNames.slice(0, -1).join(', ')} and ${tabNames[tabNames.length - 1]}` : tabNames.join('')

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
      if (!r.cancelled && r.path) typeFolder(r.path)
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

  const alive = useRef(true)  // false once the wizard is gone: a late answer must not navigate anywhere
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  const pressRef = useRef(0)  // one more per press: a lookup that answers late belongs to the press whose number it carries

  // Step 1's Next asks the folder check before it advances: a folder that already holds code gets the offer instead
  // of step 2. A check that errors or answers false advances as the wizard always did. An answer that arrives after
  // the folder changed belongs to a folder typed no more: it does nothing, and a new press checks the folder as it is.
  const next = async () => {
    if (step === 1) {
      const typed = repo.trim()
      let answer: { holds_code: boolean; attach_id?: string } | null = null
      try {
        answer = await api.checkFolder(typed)
      } catch { /* the check did not come: no offer, the wizard advances as it always did */ }
      if (alive.current && repoNow.current.trim() === typed) {
        if (answer?.holds_code) { setOffer(typed); setOfferAttach(answer.attach_id ?? null); setOfferErr(''); return }
        setStep(step + 1)
      }
    } else if (alive.current) setStep(step + 1)
  }

  // "Look at it first": open the page of the row that already waits for this folder, or make the row and open it.
  // A refusal shows as text; the offer stays. While the row is made the button says it is looking and the controls are off.
  const lookFirst = async () => {
    setOfferErr('')
    const aid = offerAttach
    if (aid) { nav(`/attach/${aid}`); return }  // a row already waits for this folder: open it, make no second one
    setLooking(true)
    try {
      const made = await api.createAttach({ name: name.trim(), repo_path: offer! })
      if (alive.current) nav(`/attach/${made.id}`)
    } catch (e) {
      if (alive.current) setOfferErr(errText(e))
    } finally {
      if (alive.current) setLooking(false)
    }
  }

  const ok1 = name.trim().length > 0 && repo.trim().length > 0
  const ok2 = picked.length > 0 && Number.isInteger(agents) && agents >= 1 && agents <= 200
  const submit = async () => {
    const body = { name: name.trim(), repo_path: repo.trim(), create_repo: create, project_type: picked, max_parallel_agents: agents, share, first_message: msg.trim() || undefined, sources: srcs.length ? srcs : undefined }
    const token = ++pressRef.current  // this press: a lookup that answers late belongs to it, not to a later press
    const ac = new AbortController()
    const timer = window.setTimeout(() => ac.abort(), CREATE_WAIT_MS)  // a connection that drops without an answer
    const offline = () => ac.abort()
    window.addEventListener('offline', offline)
    setCreating(true)
    setFail(null)
    try {
      const p = await api.createProject(body, ac.signal)
      if (alive.current) { refresh(); nav(msg.trim() ? `/p/${p.id}/discovery` : `/p/${p.id}`) }
    } catch (e) {
      if (e instanceof ApiError && e.status > 0) {  // the server answered: say what it said, at once
        setFail({ text: errText(e), token, lost: false })
        if (e.code === 'PROJECT_EXISTS') {  // the link comes when the lookup answers; the message does not wait for it
          const lac = new AbortController()
          const give = window.setTimeout(() => lac.abort(), LOOK_WAIT_MS)
          // the server named the id: the project of that message is the one with it, not a stranger on the typed folder
          findProject(lac.signal, body.repo_path, slug(body.name), true)
            .then((found) => { if (found) setFail((f) => (f && f.token === token ? { ...f, to: `/p/${found.id}`, name: found.name, folder: found.repo_path } : f)) })
            .catch(() => { /* the lookup did not come either: the message stays, without a link */ })
            .finally(() => window.clearTimeout(give))
        }
      } else {  // no answer came (network, drop, or the wait ran out): the project may exist anyway
        setFail({ text: LOST_TEXT, token, lost: true, repo: body.repo_path, pid: slug(body.name), first: !!body.first_message })
      }
    } finally {
      window.clearTimeout(timer)
      window.removeEventListener('offline', offline)
      setCreating(false)
    }
  }

  // The Create press: when the draft still holds material Add has not taken, keep the person on this step and say so.
  // Nothing is dropped silently; clearing the fields (or pressing Add) makes the next press a plain create.
  const press = () => {
    if (draftWaits) { setSrcWait(true); return }
    setSrcWait(false)
    void submit()
  }

  // The answer was lost: the project may have been created before the connection dropped. Look for it once, and again
  // as soon as the connection is back; when it is found, offer it as a link in the message — never open it by itself.
  useEffect(() => {
    if (!fail || !fail.lost) return
    const { token, repo, pid, first } = fail
    let stopped = false
    const look = async () => {
      const ac = new AbortController()
      const give = window.setTimeout(() => ac.abort(), LOOK_WAIT_MS)  // a lookup that never answers is abandoned
      try {
        const found = await findProject(ac.signal, repo!, pid!)
        if (found && !stopped) setFail((f) => (f && f.token === token ? { ...f, to: first ? `/p/${found.id}/discovery` : `/p/${found.id}`, name: found.name, folder: found.repo_path } : f))
      } catch { /* the lookup did not come: the message stays, without a link */ }
      finally { window.clearTimeout(give) }
    }
    look()
    window.addEventListener('online', look)
    return () => { stopped = true; window.removeEventListener('online', look) }
    // The deps are the press, not the whole fail: a lookup that adds the link keeps them, so this does not restart.
  }, [fail?.token, fail?.lost])

  return (
    <div className="wiz">
      <PageHead title="New project" sub="Three steps to the stage" />
      <div className="steps" aria-label="Steps">
        {['Name and repo', 'Type and limits', 'What to build'].map((t, i) => (
          <div key={t} className={`s ${step === i + 1 ? 'on' : step > i + 1 ? 'done' : ''}`}>{i + 1}. {t}</div>
        ))}
      </div>
      <div className="card">
        {step === 1 && (
          <>
            <div className="field">
              <label htmlFor="w-name">Project name</label>
              <input id="w-name" type="text" value={name} disabled={looking} onChange={(e) => { setName(e.target.value); setOffer(null); setOfferAttach(null); setOfferErr('') }} placeholder="Invoice reconciler" autoFocus />
              {name.trim() && <span className="help">Project id: <code>{slug(name)}</code></span>}
            </div>
            <div className="field">
              <label htmlFor="w-repo">Repo folder (on {ON_COMPUTER ? 'this machine' : 'the moshpit computer'})</label>
              <div className="pick">
                <input id="w-repo" type="text" value={repo} disabled={looking} onChange={(e) => typeFolder(e.target.value)} placeholder="/home/you/projects/invoice-reconciler" />
                <button type="button" className="btn btn-line" disabled={picking || looking || !ON_COMPUTER} onClick={choose}><Icon name="folder" />{picking ? 'Waiting for the dialog' : 'Choose folder...'}</button>
              </div>
              {!ON_COMPUTER && <span className="help off-why" role="note">Only on the computer that runs moshpit: the button opens a window there. You can type the path here.</span>}
              {ON_COMPUTER && (narrow || picking) && <span className="help" role="note">The folder dialog opens on the moshpit computer.</span>}
              {pickErr && <span className="help pick-err" role="alert">{pickErr}</span>}
              <span className="help">The code lives here. moshpit adds a <code>.moshpit/</code> folder with roles, gates and the brief.</span>
            </div>
            <label className="check"><input type="checkbox" checked={create} onChange={(e) => setCreate(e.target.checked)} />Create the folder and run <code>git init</code> if it does not exist</label>
            {offer !== null && offer === repo.trim() && (
              <div className="note" style={{ marginTop: 12 }}>
                <div>This folder already has code. moshpit looks before it writes anything.</div>
                <div className="row wrap" style={{ marginTop: 10 }}>
                  <button type="button" className="btn btn-go" disabled={looking} onClick={lookFirst}>{looking ? 'Looking...' : 'Look at it first'}</button>
                  <button type="button" className="btn btn-line" disabled={looking} onClick={() => { setOffer(null); setOfferAttach(null); setOfferErr(''); setStep(step + 1) }}>Create the project anyway</button>
                </div>
                {offerErr && <span className="help pick-err" role="alert">{offerErr}</span>}
              </div>
            )}
          </>
        )}
        {step === 2 && (
          <>
            <div className="field">
              <span className="lbl">Project type</span>
              <span className="help">Pick every type that fits, for example Mobile app and LLM application. The analyst and the architect ask the questions of all of them.</span>
              {typesMissing && <div className="note">The type list comes from the backend and is not available yet. Showing the standard types.</div>}
              <div className="types" role="group" aria-label="Project type">
                {list.map((t) => (
                  <button key={t.id} type="button" className="opt" aria-pressed={picked.includes(t.id)} onClick={() => toggle(t.id)}>
                    <b>{t.name}</b><span>{t.description}</span>
                  </button>
                ))}
              </div>
              {picked.length === 0 && <span className="help" role="alert" style={{ color: 'var(--coral, inherit)' }}>Pick at least one type.</span>}
            </div>
            <div className="field">
              <label htmlFor="w-agents">Max agents at once</label>
              <input id="w-agents" type="number" min={1} max={200} step={1} value={maxAgents === null ? String(defaultAgents) : maxAgents} onChange={(e) => setMaxAgents(e.target.value === '' ? '' : Math.floor(Number(e.target.value)))} style={{ maxWidth: 140 }} />
              <span className="help">How many agents may work in this project at the same time. Each one uses memory and CPU on this machine. {globalLimitText(cap)}</span>
            </div>
            <details className="field">
              <summary>Advanced</summary>
              <label htmlFor="w-share">Priority against other projects</label>
              <select id="w-share" value={share} onChange={(e) => setShare(Number(e.target.value))} style={{ maxWidth: 220 }}>
                {PRIORITIES.map((p) => <option key={p.share} value={p.share}>{p.label}</option>)}
              </select>
              <span className="help">{PRIORITY_HELP}</span>
            </details>
          </>
        )}
        {step === 3 && (<>
          <div className="field">
            <label htmlFor="w-msg">What do you want to build?</label>
            <textarea id="w-msg" value={msg} onChange={(e) => setMsg(e.target.value)} rows={7} autoFocus
              placeholder="In a few lines: who is it for, what should it do, why now. The analyst will ask the rest." />
            <span className="help">This is your first message in Discovery. It starts the analyst and the architect{srcs.length ? ', right after the sources are fetched' : ''}. You can skip it and write later.</span>
          </div>
          <div className="field">
            <span className="lbl">Add material: notes, mails, files, links</span>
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
            <SourceForm kinds={kinds.data ?? []} have={srcs.map((x) => x.ref)} onAdd={(ds) => setSrcs([...srcs, ...ds])} draft={formDraft} onDraft={setDraft} />
          </div>
        </>)}
        {fail && (
          <ErrorBox error={fail.text} action={fail.to ? (
            <div style={{ display: 'flex', gap: 8, alignItems: 'baseline', flexWrap: 'wrap' }}>
              <Link to={fail.to} className="btn btn-line btn-sm">Open the project {fail.name}</Link>
              <span className="help">{fail.folder}</span>
            </div>
          ) : undefined} />
        )}
        {step === 3 && srcWait && draftWaits && (
          <span className="help" role="alert" style={{ color: 'var(--coral, inherit)' }}>What you typed on the {tabWord} {waitingTabs.length > 1 ? 'tabs' : 'tab'} is not added yet. Press Add to add it, or clear the fields to create without it.</span>
        )}
        <div className="row" style={{ marginTop: 16 }}>
          {step > 1 ? <button className="btn btn-line" onClick={() => setStep(step - 1)}>Back</button> : <Link to="/" className="btn btn-line">Cancel</Link>}
          <span className="grow" />
          {step < 3
            ? <button className="btn btn-go" disabled={(step === 1 && (!ok1 || offer !== null)) || (step === 2 && !ok2)} onClick={next}>Next<Icon name="chevron" /></button>
            : <button className="btn btn-go" disabled={creating || !ok1} onClick={press}><Icon name="play" />{creating ? 'Creating' : msg.trim() ? 'Create and start Discovery' : 'Create project'}</button>}
        </div>
      </div>
    </div>
  )
}
