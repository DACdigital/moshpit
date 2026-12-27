import { Link } from 'react-router-dom'

type Ran = { item: string; passed: number; total: number; own?: boolean; waiting?: string[] }

/** What the merge check ran on the merged code: the project's tests and the acceptance scenarios, item by item. An item
 * whose tests are not due yet says when they run: nothing of it has passed. */
export function MergeChecks({ pid, p }: { pid: string; p?: { merged_with_main?: string; acceptance?: Ran[] } }) {
  const items = Array.isArray(p?.acceptance) ? p.acceptance : []
  if (!p?.merged_with_main && !items.length) return null
  return (
    <ul className="merge-checks" aria-label="Checks of the merged code">
      {p?.merged_with_main === 'tests pass' && <li>Project tests: passed</li>}
      {items.map((i) => (
        <li key={i.item}>
          Acceptance <Link to={`/p/${pid}/outcomes/${encodeURIComponent(i.item)}`}>{i.item}</Link>{i.own ? ' (this task)' : ''}:{' '}
          {i.waiting
            ? `not due yet. Runs when its last code task merges${i.waiting.length ? ` (waiting for ${i.waiting.join(', ')})` : ''}.`
            : `${i.passed} of ${i.total} passed`}
        </li>
      ))}
    </ul>
  )
}
