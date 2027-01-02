import { api } from '../api'
import { useAsync } from '../hooks'
import { useAction } from '../ui'

/** A person's yes to the red tests a project already had, inside the card that names them (screens/FirstTests.tsx):
 * the button while there is a list to accept, what was accepted after it, else nothing. */
export function RedAccept({ pid, tick, listed, max }: { pid: string; tick: number; listed: string[]; max: number }) {
  const q = useAsync(() => api.knownRed(pid), [pid], tick)
  const run = useAction()
  const names = q.data?.offered ?? []
  const accepted = q.data?.accepted ?? []
  const count = accepted.length
  // The card lists the first run's red tests. When what is offered or accepted is not that list, it is named here too.
  const list = (title: string, said: string[]) => said.length === listed.length && said.every((n) => listed.includes(n))
    ? null : (
      <details open={said.length <= 5}>
        <summary>{title}</summary>
        <ul className="attach-files" aria-label={title}>{said.slice(0, max).map((n) => <li key={n}><code>{n}</code></li>)}</ul>
        {said.length > max && <p>and {said.length - max} more</p>}
      </details>
    )
  if (!names.length) {
    if (!count) return null
    return (<>
      <p className="detail">You accepted {count === 1 ? 'this 1 test. It' : `these ${count} tests. They`} may stay red.</p>
      {list('Accepted tests', accepted)}
    </>)
  }
  return (
    <>
      {list('Tests you can accept', names)}
      <p className="detail">Accept them and they may stay red when moshpit checks and merges work. The list only gets
        shorter.</p>
      <p className="detail">If your test command does more after these tests, that part may not run while they are
        red, and moshpit cannot check it.</p>
      {run.error && <p className="errbox" role="alert">{run.error}</p>}
      <button className="btn btn-go" disabled={run.busy} onClick={() => run.run(async () => {
        await api.acceptRed(pid, names)
        q.reload()
      })}>Accept this list</button>
    </>
  )
}
