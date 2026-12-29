import { useCallback, useRef, useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { api, type AgentDetail as Detail, type PromptKind } from '../api'
import { useAsync } from '../hooks'
import { ErrorBox, Loading, Modal, Time, useAction } from '../ui'
import { MODELS } from './AddAgent'
import { AgentTime } from './AgentTime'
import { PromptEditor } from './PromptEditor'
import { WRITER } from './Reviews'

const LIMITS: Record<string, string> = {
  max_turns: 'Max turns', usd_per_task: 'USD per task', gpu_hours_per_task: 'GPU hours per task',
  warn_at: 'Context warning at', handoff_at: 'Handoff at', max_sessions_per_task: 'Sessions per task',
}
const limit = (k: string, v: number) => (k.endsWith('_at') ? `${Math.round(v * 100)}%` : String(v))
const list = (items: string[]) => (items.length ? items.join(', ') : 'none')

const Row = ({ name, children }: { name: string; children: ReactNode }) => <><dt>{name}</dt><dd>{children}</dd></>

/** Text an agent or a project file wrote: shown as it is, never rendered. */
const Text = ({ name, text, empty = '(empty)' }: { name: string; text: string; empty?: string }) => (
  <details>
    <summary>{name}</summary>
    <pre>{text || empty}</pre>
  </details>
)

const LEFT = { justifyContent: 'flex-start', margin: 0 } // the dialog puts its button rows right

/** The agent's model, and the person's change of it. An empty choice is the role's model. */
function Model({ pid, a, onSaved }: { pid: string; a: Detail; onSaved: () => void }) {
  const [choice, setChoice] = useState<string | null>(null) // not null while the person chooses
  const act = useAction()
  const now = a.model === a.role.model ? '' : a.model
  const others = [...new Set([...MODELS, now])].filter((m) => m && m !== a.role.model)
  const save = () => act.run(async () => {
    await api.setModel(pid, a.id, choice || null)
    setChoice(null)
    onSaved()
  })
  if (choice === null) {
    return (
      <div className="row wrap" style={LEFT}>
        {a.model}
        {a.status !== 'retired' && <button className="btn btn-line btn-sm" type="button" onClick={() => setChoice(now)}>Change the model</button>}
      </div>
    )
  }
  return (
    <>
      <div className="row wrap" style={LEFT}>
        <select aria-label="New model" value={choice} disabled={act.busy} onChange={(e) => setChoice(e.target.value)}>
          <option value="">{a.role.model} (role default)</option>
          {others.map((m) => <option key={m} value={m}>{m}</option>)}
        </select>
        <button className="btn btn-go btn-sm" type="button" disabled={act.busy || choice === now} onClick={save}>Save</button>
        <button className="btn btn-line btn-sm" type="button" disabled={act.busy} onClick={() => setChoice(null)}>Cancel</button>
      </div>
      <p className="sub">The next run uses it. A run that is going keeps the old one.</p>
      {act.error ? <ErrorBox error={act.error} what="The model was not changed." /> : null}
    </>
  )
}

function Config({ pid, a, onEdit, onSaved }: { pid: string; a: Detail; onEdit: (kind: PromptKind) => void; onSaved: () => void }) {
  const { worktree: w, session: s } = a
  return (
    <>
      <dl>
        <Row name="Role">{a.role.name} ({a.role.id}). {a.role.purpose}</Row>
        <Row name="Status">{a.status}</Row>
        {a.step && <Row name="Step">{a.step}</Row>}
        <Row name="Model"><Model pid={pid} a={a} onSaved={onSaved} /></Row>
        <Row name="Seat">{a.seat}</Row>
        <Row name="Mode">{a.mode}</Row>
        <Row name="Tools allowed">{list(a.tools.allow)}</Row>
        {a.tools.added.length > 0 && <Row name="Added by moshpit in a task folder">{list(a.tools.added)}</Row>}
        <Row name="Tools denied">{list(a.tools.deny)}</Row>
        <Row name="MCP servers">{list(a.mcp_servers)}</Row>
        {Object.entries(a.limits).map(([k, v]) => <Row key={k} name={LIMITS[k] ?? k}>{limit(k, v)}</Row>)}
        <Row name="Worktree">{w ? `${w.path ?? 'not created yet'} (task ${w.task_id}, branch ${w.branch})` : 'none, no task'}</Row>
        <Row name="Last session">
          {s ? <>{s.run_id}, {s.status}, started <Time ts={s.started_at} />{s.ended_at && <>, ended <Time ts={s.ended_at} /></>}{s.id && <>, id {s.id}</>}</> : 'no run yet'}
        </Row>
      </dl>
      <h4>Prompt</h4>
      <p>Secrets and local paths that moshpit recognises are hidden. You can edit the role text and the extra instructions; moshpit adds the rest.</p>
      <div className="row">
        <button className="btn btn-line btn-sm" type="button" onClick={() => onEdit('role')}>Edit the role text</button>
        <button className="btn btn-line btn-sm" type="button" onClick={() => onEdit('agent')}>Extra instructions</button>
      </div>
      <Text name="System prompt added to Claude Code" text={a.prompt.system} />
      <Text name="Role file" text={a.prompt.role} />
      <Text name="Extra instructions" text={a.prompt.additions} empty="(empty: this agent has only its role text and the rules)" />
      {a.prompt.rules.map((r) => <Text key={r.id} name={`Rules: ${r.id}`} text={r.body} />)}
    </>
  )
}

export function AgentDetail({ pid, aid, name, onClose }: { pid: string; aid: string; name: string; onClose: () => void }) {
  const { data, error, reload } = useAsync(() => api.agent(pid, aid), [pid, aid])
  const [edit, setEdit] = useState<PromptKind | null>(null)
  const [leave, setLeave] = useState<(() => void) | null>(null)  // what the person wants to do while text is not saved
  const dirty = useRef(false)
  const onDirty = useCallback((d: boolean) => { dirty.current = d; if (!d) setLeave(null) }, [])
  const guard = useCallback((go: () => void) => { if (dirty.current) setLeave(() => go); else go() }, [])
  const close = useCallback(() => guard(onClose), [guard, onClose])  // stable: the dialog takes the focus again when it changes
  return (
    <Modal title={`${name}, ${aid}`} onClose={close} wide>
      <div className="agentview">
        <div className="row" style={{ justifyContent: 'flex-end' }}>
          {edit && <button className="btn btn-line btn-sm" type="button" onClick={() => guard(() => setEdit(null))}>Back to the configuration</button>}
          <button className="btn btn-line btn-sm" type="button" onClick={close}>Close</button>
        </div>
        {leave && (
          <div className="note unsaved" role="alert">
            Your text is not saved.
            <div className="row">
              <button className="btn btn-line btn-sm" type="button" onClick={() => setLeave(null)}>Keep editing</button>
              <button className="btn btn-no btn-sm" type="button" onClick={leave}>Discard my text</button>
            </div>
          </div>
        )}
        {error ? <ErrorBox error={error} what="Could not load this agent." /> : !data ? <Loading />
          : edit ? <PromptEditor key={edit} pid={pid} kind={edit} id={edit === 'role' ? data.role.id : aid} onDirty={onDirty} onSaved={reload} />
            : <>{data.role.id !== WRITER && <Link to={`/p/${pid}/reviews?agent=${encodeURIComponent(aid)}`}>Reviews of this agent</Link>}<AgentTime pid={pid} aid={aid} /><Config pid={pid} a={data} onEdit={setEdit} onSaved={reload} /></>}
      </div>
    </Modal>
  )
}
