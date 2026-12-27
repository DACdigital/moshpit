import { Link } from 'react-router-dom'

type Ran = { item: string; passed: number; total: number; own?: boolean; not_run?: boolean }

/** What the merge check ran on the merged code: the project's tests and the acceptance scenarios, item by item. An item
 * whose tests did not run says so: it has not passed. */
export function MergeChecks({ pid, p }: { pid: string; p?: { merged_with_main?: string; acceptance?: Ran[] } }) {
  const items = Array.isArray(p?.acceptance) ? p.acceptance : []
  if (!p?.merged_with_main && !items.length) return null
  return (
    <ul className="merge-checks" aria-label="Checks of the merged code">
      {p?.merged_with_main === 'tests pass' && <li>Project tests: passed</li>}
      {items.map((i) => (
        <li key={i.item} className={i.not_run ? 'not-run' : undefined}>
          Acceptance <Link to={`/p/${pid}/outcomes/${encodeURIComponent(i.item)}`}>{i.item}</Link>{i.own ? ' (this task)' : ''}:{' '}
          {i.not_run ? `not run, ${i.total} scenario${i.total === 1 ? '' : 's'}` : `${i.passed} of ${i.total} passed`}
        </li>
      ))}
    </ul>
  )
}
