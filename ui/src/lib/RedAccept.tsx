import { api } from '../api'
import { useAsync } from '../hooks'
import { useAction } from '../ui'

/** The red tests a project already had, waiting for a person's yes. Shows nothing when there is nothing to accept. */
export function RedAccept({ pid }: { pid: string }) {
  const q = useAsync(() => api.knownRed(pid), [pid])
  const run = useAction()
  const names = q.data?.offered ?? []
  if (!names.length) return null
  const many = names.length === 1 ? '1 test was' : `${names.length} tests were`
  return (
    <section className="card" aria-label="Tests that were already red" style={{ marginBottom: 14 }}>
      <div className="eyebrow">{many} already red on main</div>
      <p className="detail">Accept them and moshpit merges work that makes nothing worse: these tests may stay red, every
        other test must pass. The list only gets shorter.</p>
      <details>
        <summary>Show the names</summary>
        <ul>{names.map((n) => <li key={n}><code style={{ overflowWrap: 'anywhere' }}>{n}</code></li>)}</ul>
      </details>
      {run.error && <p className="errbox" role="alert">{run.error}</p>}
      <button className="btn btn-go" disabled={run.busy} onClick={() => run.run(async () => {
        await api.acceptRed(pid, names)
        q.reload()
      })}>Accept this list</button>
    </section>
  )
}
