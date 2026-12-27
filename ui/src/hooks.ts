import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError } from './api'

export interface Async<T> { data: T | null; error: ApiError | Error | null; loading: boolean; reload: () => void }

/** Load data, reload when deps change, and reload (debounced) when `live` ticks (SSE). */
export function useAsync<T>(fn: () => Promise<T>, deps: unknown[], live?: unknown): Async<T> {
  const [data, setData] = useState<T | null>(null)
  const [error, setError] = useState<ApiError | Error | null>(null)
  const [loading, setLoading] = useState(true)
  const [n, setN] = useState(0)
  const fnRef = useRef(fn)
  fnRef.current = fn
  const have = useRef(false)
  useEffect(() => { have.current = false; setData(null); setError(null) }, deps) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    let dead = false
    if (!have.current) setLoading(true)
    fnRef.current()
      .then((d) => { if (!dead) { have.current = true; setData(d); setError(null) } })
      .catch((e) => { if (!dead) setError(e) })
      .finally(() => { if (!dead) setLoading(false) })
    return () => { dead = true }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, n])
  useEffect(() => {
    if (live === undefined) return
    const t = setTimeout(() => setN((x) => x + 1), 250)
    return () => clearTimeout(t)
  }, [live])
  const reload = useCallback(() => setN((x) => x + 1), [])
  return { data, error, loading, reload }
}

export interface ProjectEvent { kind: string; project_id: string; run_id?: string | null; seq?: number; payload?: Record<string, any>; [k: string]: unknown }

const KINDS = ['run_event', 'approval', 'task', 'agent', 'brief', 'design', 'discovery', 'roadmap', 'plan', 'phase', 'project', 'autonomy', 'queue', 'usage', 'review', 'spec', 'checks', 'commands', 'push', 'acceptance', 'chat']

/** One SSE stream per project. Calls `onEvent` for every named event. Reconnects by itself (EventSource). */
export function useProjectEvents(pid: string | undefined, onEvent: (e: ProjectEvent) => void, runId?: string) {
  const ref = useRef(onEvent)
  ref.current = onEvent
  useEffect(() => {
    if (!pid) return
    const url = `/v1/projects/${encodeURIComponent(pid)}/events${runId ? `?run_id=${encodeURIComponent(runId)}` : ''}`
    const es = new EventSource(url)
    const h = (ev: MessageEvent) => {
      try { ref.current(JSON.parse(ev.data)) } catch { /* ignore a bad frame */ }
    }
    KINDS.forEach((k) => es.addEventListener(k, h as EventListener))
    return () => es.close()
  }, [pid, runId])
}

/** A counter that goes up on every project event, for `useAsync(..., live)`. */
export function useEventTick(pid: string | undefined, filter?: (e: ProjectEvent) => boolean): number {
  const [tick, setTick] = useState(0)
  useProjectEvents(pid, (e) => { if (!filter || filter(e)) setTick((t) => t + 1) })
  return tick
}

export function useLocal<T>(key: string, initial: T): [T, (v: T) => void] {
  const [v, setV] = useState<T>(() => {
    try { const s = localStorage.getItem(key); return s === null ? initial : (JSON.parse(s) as T) } catch { return initial }
  })
  const set = (x: T) => { setV(x); try { localStorage.setItem(key, JSON.stringify(x)) } catch { /* private mode */ } }
  return [v, set]
}

export function useInterval(fn: () => void, ms: number) {
  const ref = useRef(fn)
  ref.current = fn
  useEffect(() => { const t = setInterval(() => ref.current(), ms); return () => clearInterval(t) }, [ms])
}

const FONT_WAIT_MS = 3000
// The faces a pass card draws with (its text and title, its role band, state and buttons) and the headings above it.
const CARD_FONTS = ['400 16px Barlow', '700 16px Barlow', '600 14px "Barlow Condensed"', '700 14px "Barlow Condensed"',
  '400 16px "Metal Mania"']

let fontsGivenUp = false // a font that never comes is waited for once, not by every page that draws with it

/** True once the fonts of a pass card are loaded or have failed, or after FONT_WAIT_MS. Text in the fallback font wraps
 *  differently, so a card drawn before its fonts changes height when they land and its buttons move. */
export function useCardFonts(): boolean {
  const [ready, setReady] = useState(() => fontsGivenUp || CARD_FONTS.every((f) => document.fonts.check(f)))
  useEffect(() => {
    if (ready) return
    const giveUp = setTimeout(() => { fontsGivenUp = true; setReady(true) }, FONT_WAIT_MS)
    // Each font is asked for by name: `document.fonts.ready` does not wait for one that no text has used yet.
    Promise.allSettled(CARD_FONTS.map((f) => document.fonts.load(f))).then(() => setReady(true))
    return () => clearTimeout(giveUp)
  }, [ready])
  return ready
}
