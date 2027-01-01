import { api } from '../api'
import { useAsync } from '../hooks'
import { useAction } from '../ui'

/** A person's yes to the red tests a project already had, inside the card that names them (screens/FirstTests.tsx):
 * the button while there is a list to accept, what was accepted after it, else nothing. */
export function RedAccept({ pid, tick }: { pid: string; tick: number }) {
  const q = useAsync(() => api.knownRed(pid), [pid], tick)
  const run = useAction()
  const names = q.data?.offered ?? []
  const accepted = q.data?.accepted?.length ?? 0
  if (!names.length) {
    if (!accepted) return null
    return <p className="detail">You accepted {accepted === 1 ? 'this 1 test. It' : `these ${accepted} tests. They`} may stay red.</p>
  }
  return (
    <>
      <p className="detail">Accept them and they may stay red when moshpit checks and merges work. The list only gets
        shorter.</p>
      <p className="detail">moshpit judges only what the test run printed: anything the command runs after the tests
        does not run while they are red.</p>
      {run.error && <p className="errbox" role="alert">{run.error}</p>}
      <button className="btn btn-go" disabled={run.busy} onClick={() => run.run(async () => {
        await api.acceptRed(pid, names)
        q.reload()
      })}>Accept this list</button>
    </>
  )
}
