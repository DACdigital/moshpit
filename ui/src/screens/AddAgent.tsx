import { useState } from 'react'
import { api, type Agent, type ProjectDetail } from '../api'
import { Avatar, Icon, specFor } from '../lib/avatar'
import { ErrorBox, Modal, useAction } from '../ui'

export const MODELS = ['haiku', 'sonnet', 'opus']
const newSeed = () => Math.floor(Math.random() * 10000)

export function AddAgent({ d, onClose, onCreated }: { d: ProjectDetail; onClose: () => void; onCreated: (a: Agent) => void }) {
  const roles = d.roles.filter((r) => r.status === 'active')
  const [roleId, setRoleId] = useState(roles[0]?.id ?? '')
  const [stage, setStage] = useState('')
  const [model, setModel] = useState('')
  const [extra, setExtra] = useState('')
  const [seed, setSeed] = useState(newSeed)
  const act = useAction()
  const role = roles.find((r) => r.id === roleId)
  const roleModel = role?.model ?? ''
  const name = stage.trim()
  const valid = !!role && name.length >= 1 && name.length <= 40 && extra.length <= 4000

  const submit = async () => {
    const a = await act.run(() => api.createAgent(d.id, {
      role: roleId, stage_name: name, seed,
      ...(model && model !== roleModel ? { model } : {}),
      ...(extra.trim() ? { prompt_additions: extra.trim() } : {}),
    }))
    if (a) onCreated(a)
  }

  return (
    <Modal title="Add agent" onClose={onClose}>
      <div className="row" style={{ marginBottom: 14, alignItems: 'center' }}>
        <Avatar spec={specFor(role, { avatar: { seed } })} size={80} />
        <button className="btn btn-line btn-sm" type="button" onClick={() => setSeed(newSeed())}><Icon name="shuffle" />Shuffle</button>
        <span className="muted" style={{ fontSize: 12 }}>Look {seed}</span>
      </div>
      <div className="field">
        <label htmlFor="aa-role">Role</label>
        <select id="aa-role" value={roleId} onChange={(e) => { setRoleId(e.target.value); setModel('') }}>
          {roles.map((r) => <option key={r.id} value={r.id}>{r.name}</option>)}
        </select>
      </div>
      <div className="field">
        <label htmlFor="aa-stage">Stage name</label>
        <input id="aa-stage" type="text" maxLength={40} value={stage} placeholder="Night Owl" onChange={(e) => setStage(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="aa-model">Model</label>
        <select id="aa-model" value={model || roleModel} onChange={(e) => setModel(e.target.value)}>
          {MODELS.map((m) => <option key={m} value={m}>{m}{m === roleModel ? ' (role default)' : ''}</option>)}
          {/* a role can run a model the list does not contain (e.g. a local one): show it as its own role default */}
          {roleModel && !MODELS.includes(roleModel) && <option value={roleModel}>{roleModel} (role default)</option>}
        </select>
      </div>
      <div className="field">
        <label htmlFor="aa-extra">Extra instructions</label>
        <textarea id="aa-extra" rows={4} maxLength={4000} value={extra} onChange={(e) => setExtra(e.target.value)} placeholder="Extra instructions for this agent only." />
      </div>
      {act.error && <div style={{ marginBottom: 12 }}><ErrorBox error={act.error} /></div>}
      <div className="row">
        <button className="btn btn-line" onClick={onClose}>Cancel</button>
        <button className="btn btn-go" disabled={!valid || act.busy} onClick={submit}>{act.busy ? 'Adding' : 'Add agent'}</button>
      </div>
    </Modal>
  )
}
