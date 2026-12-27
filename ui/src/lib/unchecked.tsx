import { Link } from 'react-router-dom'
import { type Unchecked } from '../api'

/** Quiet lines about merges without an acceptance check, with the way to the Crew page where that helps. */
export function UncheckedNotes({ pid, lines }: { pid: string; lines?: Unchecked[] }) {
  return (
    <>
      {lines?.map((u) => (
        <div key={u.text} className="note" role="note" style={{ marginBottom: 14 }}>{u.text}{u.crew && <> <Link to={`/p/${pid}/crew`}>Add an agent</Link></>}</div>
      ))}
    </>
  )
}
