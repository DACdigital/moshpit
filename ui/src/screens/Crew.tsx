import { useCallback, useState } from 'react'
import { Navigate } from 'react-router-dom'
import type { Agent } from '../api'
import { AddAgent } from './AddAgent'
import { AgentDetail } from './AgentDetail'
import { Avatar, Icon, RoleTag, specFor } from '../lib/avatar'
import { useProject } from '../Shell'
import { Empty, ErrorBox, Loading, PageHead } from '../ui'
import { CrewCard, CREW_STATES, crewSorted, crewState, type CrewState } from './CrewCard'

export default function Crew() {
  const { pid, detail, detailError, reload } = useProject()
  const [adding, setAdding] = useState(false)
  const [state, setState] = useState<CrewState>('All')
  const [open, setOpen] = useState<Agent | null>(null)
  const close = useCallback(() => setOpen(null), [])  // stable: the dialog takes the focus again when it changes
  if (!pid) return <Navigate to="/" replace />
  if (detailError) return <ErrorBox error={detailError} what="Could not load the crew." />
  if (!detail) return <Loading />
  const crew = crewSorted(detail)
  const shown = state === 'All' ? crew : crew.filter((a) => crewState(a) === state)
  const countOf = (s: CrewState) => (s === 'All' ? crew.length : crew.filter((a) => crewState(a) === s).length)
  return (
    <>
      <PageHead title="Crew" sub="The band">
        <button className="btn btn-line" onClick={() => setAdding(true)}><Icon name="userplus" />Add agent</button>
      </PageHead>
      {open && <AgentDetail pid={pid} aid={open.id} name={open.stage_name} onClose={close} />}
      {adding && <AddAgent d={detail} onClose={() => setAdding(false)} onCreated={() => { setAdding(false); reload() }} />}
      <div className="note" style={{ marginBottom: 14 }}>Agents are defined in <code>.moshpit/agents/</code> and roles in <code>.moshpit/roles/</code> in the project repo. Every agent shows its job label (BACKEND, QA...) next to its stage name.</div>
      {crew.length === 0
        ? <Empty icon="users" title="No agents yet">Agents show up here with a stage name, job label and live state. Sync the project and the default crew appears.</Empty>
        : <>
            <div className="tabs" role="tablist" aria-label="Filter the crew by state">
              {CREW_STATES.map((s) => (
                <button key={s} role="tab" aria-selected={state === s} onClick={() => setState(s)}>{s} {countOf(s)}</button>
              ))}
            </div>
            {shown.length === 0
              ? <Empty icon="users" title="No agents in this state">Pick All to see the whole crew.</Empty>
              : <div className="crewgrid">{shown.map((a) => <CrewCard key={a.id} a={a} d={detail} onOpen={setOpen} />)}</div>}
          </>}
      <h2 className="sec">Roles <small>the jobs</small></h2>
      <div className="grid cards">
        {detail.roles.map((r) => (
          <div key={r.id} className="card m">
            <Avatar spec={specFor(r)} size={48} />
            <div style={{ minWidth: 0 }}>
              <div className="nm">{r.name}</div>
              <div className="sub"><RoleTag role={r} /><span>{r.worker} / {r.model}</span><span>{r.mode} mode</span></div>
              <div className="ln">{r.purpose}</div>
            </div>
          </div>
        ))}
      </div>
    </>
  )
}
