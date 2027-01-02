import { useState } from 'react'
import { api } from '../api'
import { useAsync } from '../hooks'
import { ErrorBox, Loading, Modal } from '../ui'
import { Md } from './md'

function Text({ pid, item }: { pid: string; item: string }) {
  const q = useAsync(() => api.spec(pid, item), [pid, item])
  if (q.data) return <Md text={q.data.body} />
  return q.error ? <ErrorBox error={q.error} what="Could not load the plan." /> : <Loading />
}

/** The whole text a spec approval is about, as it stands now. */
export function FullPlan({ pid, item }: { pid: string; item: string }) {
  const [open, setOpen] = useState(false)
  return (
    <>
      <p className="detail"><button type="button" className="btn btn-no btn-sm" onClick={() => setOpen(true)}>Read the full plan</button></p>
      {open && (
        <Modal title={`Full plan of ${item}`} onClose={() => setOpen(false)} wide>
          <Text pid={pid} item={item} />
          <div className="row"><button className="btn btn-line" onClick={() => setOpen(false)}>Close</button></div>
        </Modal>
      )}
    </>
  )
}
