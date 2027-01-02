import { Link } from 'react-router-dom'

type Ran = { item: string; passed: number; total: number; own?: boolean; waived?: number; waiting?: string[] }

/** What the merge check ran on the merged code: the project's tests and the acceptance scenarios, item by item. Scenarios
 * a person waived did not pass and are counted beside them. An item whose tests are not due yet says what happens next:
 * the tasks that build it, or that nothing will build it on its own. */
export function MergeChecks({ pid, p }: { pid: string; p?: { merged_with_main?: string; acceptance?: Ran[]; red_left_out?: string[] } }) {
  const items = Array.isArray(p?.acceptance) ? p.acceptance : []
  const red = Array.isArray(p?.red_left_out) ? p.red_left_out : []
  if (!p?.merged_with_main && !items.length) return null
  return (
    <ul className="merge-checks" aria-label="Checks of the merged code">
      {p?.merged_with_main === 'tests pass' && !red.length && <li>Project tests: passed</li>}
      {p?.merged_with_main === 'tests pass' && red.length > 0 && (
        <li>
          Project tests: passed, but {red.length === 1 ? '1 test is' : `${red.length} tests are`} still red, as before
          <details><summary>Show the names</summary><ul>{red.map((n) => <li key={n}><code style={{ overflowWrap: 'anywhere' }}>{n}</code></li>)}</ul></details>
        </li>
      )}
      {items.map((i) => (
        <li key={i.item}>
          Acceptance <Link to={`/p/${pid}/outcomes/${encodeURIComponent(i.item)}`}>{i.item}</Link>{i.own ? ' (this task)' : ''}:{' '}
          {i.waiting
            ? (i.waiting.length
              ? `not due yet. Runs when its last code task merges (waiting for ${i.waiting.join(', ')}).`
              : 'No open task builds this item, so these tests will not run on their own.')
            : `${i.passed} of ${i.total} passed${i.waived ? `, ${i.waived} waived` : ''}`}
        </li>
      ))}
    </ul>
  )
}
