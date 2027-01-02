import { useEffect, useState } from 'react'
import { api, type AttachArea, type ReadingView } from '../api'
import { useAction } from '../ui'

const WORD: Record<string, string> = { read: 'Read', reading: 'Reading', waiting: 'Waiting', not_read: 'Not read', failed: 'Failed' }
const POLL_MS = 2000

const money = (n: number) => `$${n.toFixed(2)}`
const files = (n: number) => (n === 1 ? '1 file' : `${n} files`)

/** What reading `n` areas costs at API prices: a reader for each, their join when there is more than one, a check. */
function estimate(price: NonNullable<ReadingView['price_usd']>, n: number): string {
  const [lo, hi] = [0, 1].map((i) => n * price.reader[i] + price.check[i] + (n > 1 ? price.join : 0))
  return `${money(lo)} to ${money(hi)}`
}

/** The first reading of an attached folder: before it starts, the areas with tick boxes, what it costs and the two
 * ways to start; then a bar for each area, the cost so far, the stop and "Read the rest". `listing` holds the files
 * of each area before a start, in the same order as the reading's areas. */
export default function AttachReading({ aid, view, listing, poll, reload }: {
  aid: string; view: ReadingView; listing: AttachArea[]
  poll: () => void  // must keep its identity between renders, else typing on the page holds the next look back
  reload: () => void
}) {
  const run = useAction()
  const [unticked, setUnticked] = useState<string[]>([])
  // the total the reading may cost: the person's figure stays for "Read the rest", also after the page is opened again
  const [limit, setLimit] = useState(String(view.limit_usd ?? 10))
  const areas = view.areas ?? []
  const price = view.price_usd!
  const running = view.state === 'running'

  useEffect(() => {
    if (!running) return
    const t = setInterval(poll, POLL_MS)
    return () => clearInterval(t)
  }, [running, poll])

  const act = (fn: () => Promise<unknown>) => run.run(async () => {
    try { await fn() } finally { reload() }
  })
  const limitUsd = Number(limit)
  const spent = view.cost_usd ?? 0
  const left = limitUsd - spent  // what the next start may spend
  const limitOk = left > 0 && limitUsd <= 1000
  const seat = 'On a Claude seat nothing is billed, but it uses the plan’s limit.'
  const readOnly = 'The readers only read: nothing of your project is run or changed.'
  const limitField = (label: string) => <label className="read-limit">{label}
    <input type="number" min="1" max="1000" value={limit} disabled={run.busy} onChange={(e) => setLimit(e.target.value)} />
  </label>

  if (view.state === null) {
    const ticked = areas.filter((a) => !unticked.includes(a.name)).map((a) => a.name)
    return (
      <section className="panel attach-reading" aria-label="Areas of your project">
        <h2>Areas of your project</h2>
        {areas.length === 0 && <p>No source files found.</p>}
        <ul className="attach-areas">
          {areas.map((a, i) => (
            <li key={a.name}>
              <label className="check read-tick">
                <input type="checkbox" checked={ticked.includes(a.name)} disabled={run.busy}
                  onChange={(e) => setUnticked((u) => e.target.checked ? u.filter((n) => n !== a.name) : [...u, a.name])} />
                <b>{a.name}</b><span>{files(a.files)}</span>
              </label>
              {listing[i] && <details className="attach-area">
                <summary className="read-which">Which files</summary>
                <ul className="attach-files">{listing[i].files.map((f) => <li key={f}><code>{f}</code></li>)}</ul>
                {listing[i].files.length < a.files && <p className="attach-more">and {a.files - listing[i].files.length} more</p>}
              </details>}
            </li>
          ))}
        </ul>
        {areas.length > 0 && <>
          {ticked.length > 0 && <p className="read-estimate">Reading {ticked.length === 1 ? '1 area' : `${ticked.length} areas`} costs
            about <b>{estimate(price, ticked.length)}</b> at API prices. A quick look by one reader
            costs about <b>{estimate(price, 1)}</b>. {seat}</p>}
          {limitField('Start no new reader after $')}
          <p>{readOnly}</p>
          {run.error && <p className="errbox" role="alert">{run.error}</p>}
          <div className="read-acts">
            <button className="btn btn-go" disabled={run.busy || !limitOk || ticked.length === 0}
              onClick={() => act(() => api.startReading(aid, { areas: ticked.length === areas.length ? null : ticked, limit_usd: limitUsd }))}>
              {ticked.length === areas.length ? 'Read all areas' : 'Read the ticked areas'}</button>
            <button className="btn btn-line" disabled={run.busy || !limitOk}
              onClick={() => act(() => api.startReading(aid, { quick: true, limit_usd: limitUsd }))}>Quick look</button>
          </div>
        </>}
      </section>
    )
  }

  const done = areas.filter((a) => a.state === 'read').length
  const rest = areas.filter((a) => a.state === 'not_read' || a.state === 'failed').length
  return (
    <section className="panel attach-reading" aria-label="Reading by area">
      <h2>Reading by area</h2>
      <ul className="read-areas">
        {areas.map((a) => (
          <li key={a.name} className={`read-area ${a.state}`}>
            <b>{a.name}</b><span>{files(a.files)}</span>
            <div className="read-bar" aria-hidden="true"><i /></div><span>{WORD[a.state!] ?? a.state}</span>
            {a.state === 'read' && <small>Opened {a.opened} of {a.files}</small>}
          </li>
        ))}
      </ul>
      <p role="status">{done} of {areas.length === 1 ? '1 area' : `${areas.length} areas`} read. {readOnly}</p>
      <p>Cost so far: <b>{money(view.cost_usd ?? 0)}</b>, estimated at API prices. No new reader starts
        after {money(view.limit_usd ?? 0)}.</p>
      {run.error && <p className="errbox" role="alert">{run.error}</p>}
      {running && <button className="btn btn-line" disabled={run.busy} onClick={() => act(() => api.stopReading(aid))}>
        Stop and use what is read</button>}
      {!running && rest > 0 && <>
        <p>{view.stored ? 'What was read is kept. Reading the rest'
          : done ? 'Reading the rest' : 'Nothing was read yet. Reading all areas'} costs about {estimate(price, rest)}.</p>
        {!done && view.stopped && <p>The reading was stopped.</p>}
        {limitField('Start no new reader after a total of $')}
        {left <= 0 && <p>{money(spent)} is already spent: type a higher total to {done ? 'read the rest' : 'try again'}.</p>}
        <button className="btn btn-go" disabled={run.busy || !limitOk}
          onClick={() => act(() => api.startReading(aid, { limit_usd: left }))}>{done ? 'Read the rest' : 'Try again'}</button>
      </>}
    </section>
  )
}
