import type { ReactNode } from 'react'
import { api, type FirstTestRun } from '../api'
import { useAsync } from '../hooks'
import { RedAccept } from '../lib/RedAccept'
import { ErrorBox, Time } from '../ui'

const MAX_NAMES = 200  // names shown; the count stays true

/** The test run of an existing project on its main (flow/first_tests.py), or nothing when none ran. The names of the
 * red tests are listed where moshpit could read them; otherwise the end of the red run is shown. */
export default function FirstTests({ pid, tick }: { pid: string; tick: number }) {
  const q = useAsync(() => api.firstTests(pid), [pid], tick)
  if (q.error && !q.data) return <ErrorBox error={q.error} what="Could not load the test run on main." />
  const ran = q.data?.first_tests
  return ran ? <Run ran={ran} accept={<RedAccept pid={pid} tick={tick} listed={ran.red ?? []} max={MAX_NAMES} />} /> : null
}

function Run({ ran, accept }: { ran: FirstTestRun; accept: ReactNode }) {
  const red = ran.outcome === 'red' ? ran.red : null
  const unnamed = ran.outcome === 'red' && !red
  const head = <h2 className="sec">Tests before the first task</h2>
  const label = 'Tests before the first task'
  if (ran.outcome === 'green') {
    return <>{head}<section className="card" aria-label={label}><p className="detail">All tests passed on main.</p></section></>
  }
  return (<>
    {head}
    <section className="card ran" aria-label={label}>
      {ran.outcome === 'not_run' && <p className="detail">The tests did not run on main, so nothing is known about them: {ran.reason}.</p>}
      {red && <>
        <p className="detail">{red.length === 1 ? '1 test is red' : `${red.length} tests are red`} on main.</p>
        <p className="detail">{red.length === 1 ? 'It was' : 'They were'} red before moshpit changed anything.</p>
        <details open={red.length <= 5}>
          <summary>Red tests</summary>
          <ul className="attach-files">{red.slice(0, MAX_NAMES).map((n) => <li key={n}><code>{n}</code></li>)}</ul>
          {red.length > MAX_NAMES && <p>and {red.length - MAX_NAMES} more</p>}
        </details>
        {accept}
      </>}
      {unnamed && <p className="detail">The tests failed on main. moshpit could not read which tests are red, so here is the end of the run.</p>}
      {ran.log_tail && <details open={unnamed}>
        <summary>End of the run</summary>
        <pre>{ran.log_tail}</pre>
      </details>}
      <p className="detail"><code>{ran.command}</code>{ran.setup && <> after <code>{ran.setup}</code></>}, version {ran.commit.slice(0, 7)}, <Time ts={ran.ran_at} /></p>
    </section>
  </>)
}
