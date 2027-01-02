import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { api } from '../api'
import { useAsync } from '../hooks'
import { Icon } from '../lib/avatar'
import { ErrorBox, Loading, PageHead, screenPath, useAction } from '../ui'
import './built.css'
import './where-next.css'

const STEPS = ['Read', 'What’s built', 'Where next', 'Milestone', 'Build']
const CURRENT = 2  // the step this page is
const POLL_MS = 2000
const MAX_WISH = 2000
const MAX_OWN = 500

type Mode = 'suggest' | 'wish'

/** How many rough features a direction has, in words; nothing when it has none. */
const featureWords = (n: number) => (n === 0 ? '' : n === 1 ? 'about 1 feature' : `about ${n} features`)

/** A direction row: tick it to keep it as a milestone, in the order the person ticks. Each row names how many rough
 * features it has. */
function Row({ row, checked, onTick }: { row: { name: string; goal: string; features: string[] }; checked: boolean; onTick: (name: string, checked: boolean) => void }) {
  const words = featureWords(row.features.length)
  return (
    <label className="wn-row">
      <input type="checkbox" aria-label={`Keep ${row.name}`} checked={checked} onChange={(e) => onTick(row.name, e.target.checked)} />
      <span>
        <b>{row.name}</b>
        <span className="wy">{row.goal}</span>
        {words && <span className="mt"><span className="sx">{words}</span></span>}
      </span>
    </label>
  )
}

/** The "Where next?" page of a project that came in with its code: after the reading is signed or skipped, the person
 * chooses what moshpit works on. The lead proposes directions from what it read, or splits the person's own wish into
 * milestones; ticking a row keeps it as a milestone, in the person's order, on the roadmap. */
export default function WhereNext() {
  const { pid } = useParams()
  const navigate = useNavigate()
  const q = useAsync(() => api.directions(pid!), [pid])
  const rv = useAsync(() => api.roadmapView(pid!), [pid])
  const askAct = useAction()
  const [mode, setMode] = useState<Mode>('suggest')
  const [wish, setWish] = useState('')
  const [own, setOwn] = useState('')
  const [override, setOverride] = useState<Record<string, boolean>>({})  // a tick made just now, ahead of the roadmap landing
  const [keepBusy, setKeepBusy] = useState(false)
  const [keepErr, setKeepErr] = useState<unknown>(null)
  // keeps run one after another: a double click or five ticks in one step keep in the tick order, not in a race
  const chain = useRef<Promise<unknown>>(Promise.resolve())
  const pending = useRef(0)
  const localIds = useRef<Record<string, string>>({})  // the id each tick just kept, so an untick removes that row

  const d = q.data
  const failed = !!d?.failed && !d.answered
  const waiting = !!d?.request && !d.answered && !failed
  const phases = rv.data?.phases ?? []

  // the kept milestones, in the order the person ticked them (the roadmap holds them in position order)
  const kept = useMemo(() => {
    const m = new Map<string, { id: string; goal: string }>()
    for (const p of phases) if (p.future) m.set(p.name, { id: p.id, goal: p.goal ?? '' })
    return m
  }, [phases])

  // a wish the server already holds opens the wish side, filled in
  useEffect(() => { if (d?.wish) { setMode('wish'); setWish((w) => w || d.wish) } }, [d?.request])
  // the lead is writing: look again until its answer lands
  useEffect(() => {
    if (!waiting) return
    const t = setInterval(() => q.reload(), POLL_MS)
    return () => clearInterval(t)
  }, [waiting, q.reload])
  // the roadmap landed: the ticks made just now are spent
  useEffect(() => { setOverride({}) }, [rv.data])

  const isKept = (name: string) => override[name] ?? kept.has(name)

  const enqueue = (fn: () => Promise<void>) => {
    pending.current += 1
    setKeepBusy(true)
    setKeepErr(null)
    chain.current = chain.current.then(fn).catch((e) => { setKeepErr(e) }).finally(() => {
      pending.current -= 1
      if (pending.current === 0) setKeepBusy(false)
    })
  }

  const ask = (text: string) => askAct.run(async () => {
    await api.askDirections(pid!, text ? { wish: text } : {})
    q.reload()
  })

  const switchMode = (m: Mode) => { setMode(m); askAct.clear() }

  const tick = (name: string, checked: boolean) => {
    setOverride((o) => ({ ...o, [name]: checked }))
    const row = d?.directions.find((x) => x.name === name)
    enqueue(async () => {
      try {
        if (checked && row) {
          const r = await api.addFuture(pid!, { name, goal: row.goal, features: row.features })
          localIds.current[name] = r.id
        } else if (!checked) {
          const mid = localIds.current[name] ?? kept.get(name)?.id
          if (mid) await api.removeFuture(pid!, mid)
          delete localIds.current[name]
        }
        rv.reload()
      } catch (e) {
        setOverride((o) => { const n = { ...o }; delete n[name]; return n })  // the roadmap did not take it: show the truth again
        throw e
      }
    })
  }

  const addOwn = () => {
    const text = own.trim()
    if (!text) return
    enqueue(async () => {
      await api.addFuture(pid!, { name: text.split('\n')[0].trim().slice(0, 80), goal: text, features: [] })
      setOwn('')
      rv.reload()
    })
  }

  const head = <PageHead title="Where next?" sub="Choose what moshpit works on" />
  if (q.loading && !d) return <>{head}<Loading /></>
  if (!d) return <>{head}<ErrorBox error={q.error} /></>

  const suggestAnswered = !!d.request && d.wish === '' && d.answered
  const wishAnswered = !!d.request && d.wish !== '' && d.answered

  return (
    <>
      {head}
      <ol className="built-steps">
        {STEPS.map((s, i) => <li key={s} className={i < CURRENT ? 'ok' : i === CURRENT ? 'on' : ''} aria-current={i === CURRENT ? 'step' : undefined}>{s}</li>)}
      </ol>
      <div className="ch" role="group" aria-label="How to choose">
        <button type="button" aria-pressed={mode === 'suggest'} onClick={() => switchMode('suggest')}>
          <Icon name="zap" /><span><b>Suggest directions</b><small>The lead proposes, from what it read</small></span>
        </button>
        <button type="button" aria-pressed={mode === 'wish'} onClick={() => switchMode('wish')}>
          <Icon name="msg" /><span><b>I know what I want</b><small>You write it, the lead splits it into milestones</small></span>
        </button>
      </div>
      {failed && (
        <section className="built-box wy-fail" aria-label="The lead did not answer">
          <div className="built-head"><h2>The lead did not answer</h2></div>
          {d.reason && <p className="mu">{d.reason}</p>}
          <p>Ask again, or write what you want: what you typed stays in the box. The lead can also answer in <Link to={screenPath(pid!, 'chat')}>Chat</Link>.</p>
          <div className="built-acts">
            <button type="button" className="btn btn-go btn-sm" disabled={askAct.busy} onClick={() => ask(mode === 'wish' ? wish.trim() : '')}>Try again</button>
          </div>
        </section>
      )}
      <div className="wn">
        <div className="wn-col">
          {mode === 'suggest' ? (
            <section className="built-box" aria-label="Directions from the lead">
              <div className="built-head">
                <h2>{suggestAnswered ? `${d.directions.length} directions from the lead` : 'Directions from the lead'}</h2>
                {!waiting && (suggestAnswered
                  ? <button type="button" className="btn btn-line btn-sm" disabled={askAct.busy} onClick={() => ask('')}>Suggest others</button>
                  : <button type="button" className="btn btn-go" disabled={askAct.busy} onClick={() => ask('')}>Suggest directions</button>)}
              </div>
              {!d.request && <p>The lead proposes directions from what it read. You pick, and nothing is built until you do.</p>}
              {waiting && <p className="mu" role="status">The lead is writing directions…</p>}
              {suggestAnswered && d.directions.map((row) => <Row key={row.name} row={row} checked={isKept(row.name)} onTick={tick} />)}
              {askAct.error && <ErrorBox error={askAct.error} action={<button type="button" className="btn btn-line btn-sm" onClick={() => switchMode('wish')}>Write what you want</button>} />}
            </section>
          ) : (
            <>
              <section className="built-box" aria-label="What do you want?">
                <div className="built-head"><h2>What do you want?</h2></div>
                <textarea aria-label="What do you want?" rows={4} maxLength={MAX_WISH} placeholder="For example: customers should pay by card"
                  value={wish} onChange={(e) => setWish(e.target.value)} />
                {waiting && <p className="mu" role="status">The lead is splitting your wish into milestones…</p>}
                <div className="built-acts">
                  <button type="button" className="btn btn-go btn-sm" disabled={askAct.busy || !wish.trim()} onClick={() => ask(wish.trim())}>Ask the lead</button>
                </div>
                {askAct.error && <ErrorBox error={askAct.error} />}
              </section>
              {wishAnswered && (
                <section className="built-box">
                  <div className="built-head"><h2>The lead understood {d.directions.length} milestones</h2></div>
                  {d.directions.map((row) => <Row key={row.name} row={row} checked={isKept(row.name)} onTick={tick} />)}
                </section>
              )}
            </>
          )}
        </div>
        <div className="wn-col">
          <section className="built-box" aria-label="Your next milestones">
            <div className="built-head"><h2>Your next milestones</h2></div>
            {kept.size === 0
              ? <p className="mu">Nothing kept yet.</p>
              : <ol className="ml">{[...kept.entries()].map(([name], i) => <li key={name}><b>{name}</b><span className="mu">{i === 0 ? 'First. A few questions, then you sign.' : 'Kept for later on the roadmap'}</span></li>)}</ol>}
            <p className="mu">You can change the order on the roadmap.</p>
          </section>
          {mode === 'suggest' && (
            <section className="built-box" aria-label="Add your own">
              <div className="built-head"><h2>Add your own</h2></div>
              <textarea aria-label="What should change?" rows={3} maxLength={MAX_OWN} placeholder="What should change?"
                value={own} onChange={(e) => setOwn(e.target.value)} />
              <div className="built-acts">
                <button type="button" className="btn btn-line btn-sm" disabled={keepBusy || !own.trim()} onClick={addOwn}>Add to the list</button>
              </div>
              {keepErr != null && <ErrorBox error={keepErr} />}
            </section>
          )}
          <section className="built-box built-sign" aria-label="Start the first one">
            <h2>Start the first one</h2>
            <p>The lead asks only about this change. Nothing is built before you sign it.</p>
            <button type="button" className="btn btn-go" disabled={kept.size === 0 || keepBusy} onClick={() => navigate(`/p/${pid}/roadmap`)}>
              Start<Icon name="chevron" />
            </button>
          </section>
        </div>
      </div>
    </>
  )
}
