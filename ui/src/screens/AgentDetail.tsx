import type { ReactNode } from 'react'
import { api, type AgentDetail as Detail } from '../api'
import { useAsync } from '../hooks'
import { ErrorBox, Loading, Modal, Time } from '../ui'

const LIMITS: Record<string, string> = {
  max_turns: 'Max turns', usd_per_task: 'USD per task', gpu_hours_per_task: 'GPU hours per task',
  warn_at: 'Context warning at', handoff_at: 'Handoff at', max_sessions_per_task: 'Sessions per task',
}
const limit = (k: string, v: number) => (k.endsWith('_at') ? `${Math.round(v * 100)}%` : String(v))
const list = (items: string[]) => (items.length ? items.join(', ') : 'none')

const Row = ({ name, children }: { name: string; children: ReactNode }) => <><dt>{name}</dt><dd>{children}</dd></>

/** Text an agent or a project file wrote: shown as it is, never rendered. */
const Text = ({ name, text }: { name: string; text: string }) => (
  <details>
    <summary>{name}</summary>
    <pre>{text || '(empty)'}</pre>
  </details>
)

function Config({ a }: { a: Detail }) {
  const { worktree: w, session: s } = a
  return (
    <>
      <dl>
        <Row name="Role">{a.role.name} ({a.role.id}). {a.role.purpose}</Row>
        <Row name="Status">{a.status}</Row>
        <Row name="Model">{a.model}</Row>
        <Row name="Seat">{a.seat}</Row>
        <Row name="Mode">{a.mode}</Row>
        <Row name="Tools allowed">{list(a.tools.allow)}</Row>
        <Row name="Tools denied">{list(a.tools.deny)}</Row>
        <Row name="MCP servers">{list(a.mcp_servers)}</Row>
        {Object.entries(a.limits).map(([k, v]) => <Row key={k} name={LIMITS[k] ?? k}>{limit(k, v)}</Row>)}
        <Row name="Worktree">{w ? `${w.path ?? 'not created yet'} (task ${w.task_id}, branch ${w.branch})` : 'none, no task'}</Row>
        <Row name="Last session">
          {s ? <>{s.run_id}, {s.status}, started <Time ts={s.started_at} />{s.ended_at && <>, ended <Time ts={s.ended_at} /></>}{s.id && <>, id {s.id}</>}</> : 'no run yet'}
        </Row>
      </dl>
      <h4>Prompt</h4>
      <p>Secrets and local paths that moshpit recognises are hidden.</p>
      <Text name="System prompt added to Claude Code" text={a.prompt.system} />
      <Text name="Role file" text={a.prompt.role} />
      <Text name="Agent additions" text={a.prompt.additions} />
      {a.prompt.rules.map((r) => <Text key={r.id} name={`Rules: ${r.id}`} text={r.body} />)}
    </>
  )
}

export function AgentDetail({ pid, aid, name, onClose }: { pid: string; aid: string; name: string; onClose: () => void }) {
  const { data, error } = useAsync(() => api.agent(pid, aid), [pid, aid])
  return (
    <Modal title={`${name}, ${aid}`} onClose={onClose} wide>
      <div className="agentview">
        <div className="row" style={{ justifyContent: 'flex-end' }}>
          <button className="btn btn-line btn-sm" type="button" onClick={onClose}>Close</button>
        </div>
        {error ? <ErrorBox error={error} what="Could not load this agent." /> : data ? <Config a={data} /> : <Loading />}
      </div>
    </Modal>
  )
}
