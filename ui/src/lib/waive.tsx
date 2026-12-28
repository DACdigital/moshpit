import { useState } from 'react'
import { api, WAIVE_REASON, type Waivable } from '../api'
import { Icon } from './avatar'
import { ErrorBox, useAction } from '../ui'

/** A person lets an item merge without its acceptance check, with a note. */
export function WaiveAcceptance({ pid, item, onDone }: { pid: string; item: string; onDone: () => void }) {
  const [note, setNote] = useState('')
  const run = useAction()
  return (
    <section className="card" aria-label={`Waive the acceptance of ${item}`} style={{ marginTop: 14 }}>
      <label className="plain" htmlFor="waive">Why {item} may merge without acceptance tests</label>
      <textarea id="waive" rows={2} maxLength={2000} value={note} onChange={(e) => setNote(e.target.value)} />
      {run.error && <ErrorBox error={run.error} />}
      <button className="btn btn-go" disabled={run.busy || !note.trim()} onClick={() => run.run(async () => { await api.waiveAcceptance(pid, item, note.trim()); onDone() })}>Merge without this check<Icon name="check" /></button>
    </section>
  )
}

/** A person lets one merge of a task go on although scenarios of earlier items do not pass. */
export function WaiveScenarios({ pid, task, offered, onDone }: { pid: string; task: string; offered: Waivable[]; onDone: () => void }) {
  const [note, setNote] = useState('')
  const run = useAction()
  const what = offered.map((o) => `${o.item} ${o.scenarios.join(', ')} (${WAIVE_REASON[o.reason]})`).join('; ')
  const go = () => run.run(async () => {
    for (const o of offered) await api.waiveScenarios(pid, task, o, note.trim())
    await api.retryReview(pid, task)
    onDone()
  })
  return (
    <section className="card" aria-label={`Merge ${task} with failing scenarios`} style={{ marginTop: 14 }}>
      <p className="detail">The merge check did not pass these scenarios of earlier items: <b>{what}</b></p>
      <label className="plain" htmlFor="waive-scenarios">Why {task} may merge with them failing</label>
      <textarea id="waive-scenarios" rows={2} maxLength={2000} value={note} onChange={(e) => setNote(e.target.value)} />
      {run.error && <ErrorBox error={run.error} />}
      <button className="btn btn-line" disabled={run.busy || !note.trim()} onClick={go}>Ask to merge anyway<Icon name="check" /></button>
      <p className="detail">Only for the commit that was checked. It does not cover failures of the task's own item. The merge approval still waits for a person and lists them.</p>
    </section>
  )
}
