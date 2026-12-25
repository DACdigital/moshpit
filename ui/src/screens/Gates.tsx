import { Navigate } from 'react-router-dom'
import { api, type Autonomy } from '../api'
import { Icon } from '../lib/avatar'
import { useProject } from '../Shell'
import { useStore } from '../store'
import { Empty, ErrorBox, Loading, PageHead, useAction } from '../ui'
import { GATE_INFO } from './Pass'

const MODE: Record<string, string> = { human: 'You decide', lead: 'Lead agent decides', reviewer: 'Reviewer agent decides', auto: 'Automatic', deny: 'Always refused' }

export default function Gates() {
  const { pid, detail, detailError, reload } = useProject()
  const { refresh } = useStore()
  const act = useAction()
  if (!pid) return <Navigate to="/" replace />
  if (detailError) return <ErrorBox error={detailError} what="Could not load the project." />
  if (!detail) return <Loading />
  const set = async (a: Autonomy) => { if (a === detail.autonomy) return; await act.run(() => api.setAutonomy(pid, a)); reload(); refresh() }
  const rules = [...detail.gate_rules].sort((a: any, b: any) => String(a.gate).localeCompare(String(b.gate)) || Number(a.level) - Number(b.level))
  return (
    <>
      <PageHead title="Gates" sub="Who decides what" />
      <h2 className="sec">Autonomy <small>crowd control or let it rip</small></h2>
      <div className="switch2" role="group" aria-label="Autonomy">
        <button className="opt" aria-pressed={detail.autonomy === 'supervised'} disabled={act.busy} onClick={() => set('supervised')}>
          <b><Icon name="lock" /> Crowd control</b><span className="plain">Supervised</span>
          <span>You decide every gate: phase approvals, specs, merges, budget and risky actions. Agents wait for your pass. Safest, and the default.</span>
        </button>
        <button className="opt" aria-pressed={detail.autonomy === 'autonomous'} disabled={act.busy} onClick={() => set('autonomous')}>
          <b><Icon name="flame" /> Let it rip</b><span className="plain">Autonomous</span>
          <span>The lead agent decides most gates for you and escalates the ones it is unsure about. You still see every decision in Approvals and can take one over or reverse it. Task branches are pushed to your git server once the push is set up.</span>
        </button>
      </div>
      {act.error && <div style={{ marginTop: 10 }}><ErrorBox error={act.error} /></div>}

      <h2 className="sec">Gate rules <small>read only, from .moshpit/gates.yaml</small></h2>
      {rules.length === 0 ? (
        <Empty icon="sliders" title="No gate rules loaded">Rules appear here when the project is synced. Edit <code>.moshpit/gates.yaml</code> in the repo and sync to change them.</Empty>
      ) : (
        <div className="card">
          <table className="t">
            <thead><tr><th>Gate</th><th>Applies to</th><th>Decides</th><th>Level</th></tr></thead>
            <tbody>
              {rules.map((r: any) => {
                const g = GATE_INFO[r.gate]
                return (
                  <tr key={r.uid ?? `${r.gate}-${r.role_id}-${r.action_pattern}-${r.level}`}>
                    <td><b>{g?.plain ?? r.gate}</b> <span className="plain">{g?.fun}</span>
                      {r.gate === 'role' && <div>Prompt changes too. Automatic also applies the lead's prompt changes for other agents, and new roles with no more tools or budget than the lead has, with nobody looking first.</div>}</td>
                    <td>{r.role_id || r.action_pattern ? <>{r.role_id && <>role {r.role_id} </>}{r.action_pattern && <code>{r.action_pattern}</code>}</> : 'everything'}</td>
                    <td>{MODE[r.mode] ?? r.mode}{r.reviewer_role ? ` (${r.reviewer_role})` : ''}</td>
                    <td className="num">{r.level}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </>
  )
}
