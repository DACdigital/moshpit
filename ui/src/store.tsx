import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
import { api, isMissing, type MeterSeat, type NextAction, type Overview, type OverviewProject, type PhaseInfo } from './api'
import { useInterval } from './hooks'

export type Theme = 'neon' | 'jacket'

interface Ctx {
  theme: Theme
  toggleTheme: () => void
  overview: Overview | null
  overviewError: Error | null
  overviewLoading: boolean
  refresh: () => void
  meter: MeterSeat[] | null
  meterLoading: boolean
  fallback: boolean // true when /v1/overview is not available and the client built the list itself
}

const C = createContext<Ctx>(null as unknown as Ctx)
export const useStore = () => useContext(C)

export const PHASE_FUN: Record<string, string> = { discovery: 'Soundcheck', intake: 'Soundcheck', design: 'Album art', build: 'The tour' }

const prefersReduced = () => typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches

/** Build the overview from today's endpoints when /v1/overview is not there yet. */
async function overviewFallback(): Promise<Overview> {
  const { items } = await api.projects()
  const projects: OverviewProject[] = await Promise.all(
    items.map(async (p) => {
      const [detail, open] = await Promise.all([api.project(p.id), api.approvals(p.id, 'open').catch(() => ({ items: [] }))])
      const humans = open.items.filter((a) => a.mode === 'human')
      const phases: PhaseInfo[] = detail.phases.map((ph) => ({
        id: ph.id, name: ph.name, fun: PHASE_FUN[ph.id],
        status: ph.id === detail.current_phase ? 'active' : detail.phases.findIndex((x) => x.id === detail.current_phase) > ph.position ? 'done' : 'todo',
      }))
      const running = detail.agents.filter((a) => a.status === 'running' || a.status === 'starting').length
      const next: NextAction = humans.length
        ? { kind: 'approve', title: `Check ${humans.length} backstage pass${humans.length > 1 ? 'es' : ''}`, screen: 'approvals', count: humans.length, primary: 'Open passes' }
        : { kind: 'idle', title: 'Open the project', screen: 'home', primary: 'Open' }
      return {
        id: p.id, name: p.name, phase: detail.current_phase, phases, progress: { done: 0, total: 0 },
        pending_approvals: humans.length, agents_running: running, agents_total: detail.agents.length, autonomy: detail.autonomy, next,
      }
    }),
  )
  // /v1/health carries the sandbox status; best effort, the banner is simply absent if it fails
  const sandbox = await api.health().then((h) => h.sandbox).catch(() => undefined)
  return { projects, sandbox }
}

export function StoreProvider({ children }: { children: ReactNode }) {
  const [theme, setTheme] = useState<Theme>(() => (document.documentElement.getAttribute('data-theme') as Theme) || 'neon')
  const [overview, setOverview] = useState<Overview | null>(null)
  const [overviewError, setOverviewError] = useState<Error | null>(null)
  const [overviewLoading, setLoading] = useState(true)
  const [fallback, setFallback] = useState(false)
  const [meter, setMeter] = useState<MeterSeat[] | null>(null)
  const [meterLoading, setMeterLoading] = useState(true)  // until the first answer, also a failed one

  const toggleTheme = useCallback(() => {
    setTheme((t) => {
      const n: Theme = t === 'neon' ? 'jacket' : 'neon'
      document.documentElement.setAttribute('data-theme', n)
      try { localStorage.setItem('bs-theme', n) } catch { /* ignore */ }
      return n
    })
  }, [])

  useEffect(() => { document.documentElement.toggleAttribute('data-reduced-motion', prefersReduced()) }, [])

  const refresh = useCallback(() => {
    api.overview()
      .then((o) => { setOverview(o); setFallback(false); setOverviewError(null) })
      .catch(async (e) => {
        if (isMissing(e)) {
          try { setOverview(await overviewFallback()); setFallback(true); setOverviewError(null) } catch (e2) { setOverviewError(e2 as Error) }
        } else setOverviewError(e)
      })
      .finally(() => setLoading(false))
  }, [])
  useEffect(refresh, [refresh])
  useInterval(refresh, 15000)

  const loadMeter = useCallback(() => { api.meter().then((m) => setMeter(m.seats)).catch(() => setMeter(null)).finally(() => setMeterLoading(false)) }, [])
  useEffect(loadMeter, [loadMeter])
  useInterval(loadMeter, 30000)

  const value = useMemo(() => ({ theme, toggleTheme, overview, overviewError, overviewLoading, refresh, meter, meterLoading, fallback }),
    [theme, toggleTheme, overview, overviewError, overviewLoading, refresh, meter, meterLoading, fallback])
  return <C.Provider value={value}>{children}</C.Provider>
}
