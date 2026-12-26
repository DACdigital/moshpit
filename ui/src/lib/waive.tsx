import { useState } from 'react'
import { api } from '../api'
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
