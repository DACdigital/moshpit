import { useMemo } from 'react'
import BS from './band.js'
import type { Agent, Role } from '../api'

export type AvatarState = 'working' | 'waiting' | 'stuck' | 'done' | 'paused'

/** An agent: family look + seeded variant. A custom role: parts. */
export interface AvatarSpec {
  family?: string; seed?: number
  base?: string; color?: string; glyph?: string; prop?: string; hair?: string; eyes?: string; accent?: string
}

// extra line icons (Lucide style, 2px stroke) not in the original sheet
Object.assign(BS.I, {
  menu: '<path d="M4 6h16M4 12h16M4 18h16"/>',
  play: '<polygon points="6 3 20 12 6 21 6 3"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  lock: '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
  chevron: '<path d="m9 18 6-6-6-6"/>',
  folder: '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.7-.9l-.8-1.2A2 2 0 0 0 7.9 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2z"/>',
  undo: '<path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 5.5 5.5 5.5 5.5 0 0 1-5.5 5.5H11"/>',
  shuffle: '<path d="M2 18h1.4c1.3 0 2.5-.6 3.3-1.7l6.1-8.6c.7-1.1 2-1.7 3.3-1.7H22"/><path d="m18 2 4 4-4 4"/><path d="M2 6h1.9c1.5 0 2.9.9 3.6 2.2"/><path d="M22 18h-5.9c-1.3 0-2.6-.7-3.3-1.8l-.5-.8"/><path d="m18 14 4 4-4 4"/>',
  list: '<path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/>',
  compare: '<rect x="3" y="3" width="7" height="18" rx="1"/><rect x="14" y="3" width="7" height="18" rx="1"/>',
})

const STATES = BS.STATES as Record<string, { name: string; plain: string; icon: string }>

/** Map moshpit role ids to the band families of the avatar sheet. */
const ROLE_FAMILY: Record<string, string> = {
  lead: 'lead', analyst: 'analyst', architect: 'architect', designer: 'designer', planner: 'planner',
  'backend-dev': 'backend', 'frontend-dev': 'frontend', reviewer: 'reviewer', qa: 'qa', devops: 'devops',
  'docs-writer': 'docs', 'agentic-engineer': 'synths', fetcher: 'scout', advisor: 'advisor',
}

const known = (map: Record<string, unknown>, k?: string) => (k && k in map ? k : undefined)

/** Build an avatar spec from a role (family parts) and the agent seed. Unknown parts fall back to the family. */
export function specFor(role: Pick<Role, 'id' | 'avatar_family'> | undefined, agent?: Pick<Agent, 'avatar'>): AvatarSpec {
  const seed = Number(agent?.avatar?.seed) || 0
  const fam = role ? ROLE_FAMILY[role.id] : undefined
  const parts = role && typeof role.avatar_family === 'object' && role.avatar_family ? role.avatar_family : {}
  if (fam) return { family: fam, seed }
  const spec: AvatarSpec = {
    base: known(BS.BASES, parts.base), color: known(BS.PAL, parts.color), glyph: known(BS.GLYPHS, parts.glyph), prop: known(BS.PROPS, parts.prop),
    seed,
  }
  if (!spec.base && !spec.color && !spec.glyph) spec.family = 'scout'
  return spec
}

export function Sprite() {
  const html = useMemo(
    () => `<defs>${BS.defs()}</defs>${BS.logo}` + Object.keys(BS.I).map((k) =>
      `<symbol id="i-${k}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${BS.I[k]}</symbol>`).join(''),
    [])
  return <svg width="0" height="0" style={{ position: 'absolute' }} aria-hidden="true" dangerouslySetInnerHTML={{ __html: html }} />
}

export function Icon({ name, className }: { name: string; className?: string }) {
  return <svg className={`i ${className || ''}`} aria-hidden="true"><use href={`#i-${name}`} /></svg>
}

export function Logo({ width = 236 }: { width?: number }) {
  return <svg viewBox="0 -2 360 100" width={width} height={width * 100 / 360} role="img" aria-label="moshpit"><use href="#bs-logo" width="360" height="100" /></svg>
}

/** Avatar with a state pin. Small sizes should sit next to a role label. */
export function Avatar({ spec, state, size = 56, title }: { spec: AvatarSpec; state?: AvatarState; size?: number; title?: string }) {
  const html = useMemo(() => BS.avatar(spec), [JSON.stringify(spec)]) // eslint-disable-line react-hooks/exhaustive-deps
  const st = state ? STATES[state] : undefined
  return (
    <span className={`av ${state ? 's-' + state : ''}`} style={{ ['--s' as string]: `${size}px` }} title={title}>
      <span style={{ display: 'contents' }} dangerouslySetInnerHTML={{ __html: html }} />
      {st && <span className="pin" title={st.plain}><Icon name={st.icon} /></span>}
    </span>
  )
}

/** Woven role chip in the family colour (the plain SE role), then the role's band name.
 *  The plain role title shows on hover. `bare` drops the band name (tight spots, filters). */
export function RoleTag({ role, label, bare }: { role?: Pick<Role, 'id' | 'label' | 'avatar_family'> & Partial<Pick<Role, 'name' | 'band_name'>>; label?: string; bare?: boolean }) {
  const fam = role ? ROLE_FAMILY[role.id] : undefined
  const f = fam ? BS.FAMILIES[fam] : undefined
  const parts = role && typeof role.avatar_family === 'object' ? role.avatar_family : {}
  const key = f?.color || parts.color || ''
  // ink is the badge colour of DEVOPS; as a chip on a dark page it would vanish, so it shows as steel
  const color = key === 'ink' ? BS.PAL.steel : BS.PAL[key] || BS.PAL.bone
  const text = label || role?.label || ''
  const chip = <span className="rl" style={{ ['--c' as string]: color }} title={role?.name}>{text}</span>
  if (bare || !role?.band_name) return chip
  return <span className="rlb" title={role.name ? `${role.name} (${role.band_name})` : undefined}>{chip}<span className="band">{role.band_name}</span></span>
}

/** Agent run status (db) to the avatar state. An agent that never ran has status 'done' in the
 *  database; pass its started_at so it shows as idle (no pin), not as finished. A live run between
 *  turns has status 'waiting' with step 'idle': it waits for a message, not for an approval, so it is idle too. */
export function stateOf(status?: string, startedAt?: string | null, step?: string | null): AvatarState | undefined {
  if (status === 'done' && !startedAt) return undefined
  if (status === 'waiting' && step === 'idle') return undefined
  if (status === 'starting' && step === 'queued') return 'waiting' // it has no slot yet
  switch (status) {
    case 'running': case 'starting': return 'working'
    case 'waiting': return 'waiting'
    case 'stuck': case 'failed': case 'stale': return 'stuck' // stale: its run has no process
    case 'paused': case 'stopped': return 'paused'
    case 'done': return 'done'
    default: return undefined
  }
}

export const STATE_INFO = STATES

export function stageNameFor(family: string): string { return BS.stageName(family) }
