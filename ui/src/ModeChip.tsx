import { useEffect, useRef, useState, type CSSProperties } from 'react'
import { useLocation } from 'react-router-dom'
import { api, errText, type Autonomy } from './api'
import { Icon } from './lib/avatar'

export const MODES: { id: Autonomy; name: string; icon: string; means: string; short: string }[] = [
  { id: 'supervised', name: 'Crowd control', icon: 'lock', means: 'You decide every gate. Agents wait for your pass.', short: 'You approve plans and merges' },
  { id: 'autonomous', name: 'Let it rip', icon: 'flame', means: 'The lead agent decides most gates for you. Task branches are pushed once push is set up.', short: 'The lead agent decides, you can step in' },
]

/** One try to change the mode. The project is read again after it, whatever the answer was. */
export function useModeChange(pid: string, onChanged: () => void, onError: (text: string) => void) {
  const [saving, setSaving] = useState<string[]>([])  // the projects whose change is on its way
  const busy = saving.includes(pid)
  const choose = async (mode: Autonomy) => {
    // Sent even for the mode shown: it can be the one before the last change, not yet read again.
    setSaving((s) => [...s, pid])
    try {
      await api.setAutonomy(pid, mode)
    } catch (e) {
      onError(`Could not confirm the mode change: ${errText(e)}`)  // the server can have applied it
    }
    onChanged()
    setSaving((s) => s.filter((p) => p !== pid))
  }
  return { busy, choose }
}

const place = (chip: HTMLElement) => ({ x: chip.offsetLeft, y: chip.offsetTop + chip.offsetHeight })

/** The project's mode in the top bar, and the small menu that changes it. The mode shown is the one last read from
 *  the project, so it is read again after every try. */
export function ModeChip({ pid, autonomy, onChanged, onError }: { pid: string; autonomy: Autonomy; onChanged: () => void; onError: (text: string) => void }) {
  const [at, setAt] = useState<{ x: number; y: number } | null>(null)  // where the menu hangs; null: closed
  const { busy, choose } = useModeChange(pid, onChanged, onError)
  const chip = useRef<HTMLButtonElement>(null)
  const menu = useRef<HTMLDivElement>(null)
  const open = at !== null
  const now = MODES.find((m) => m.id === autonomy)!
  const { pathname } = useLocation()
  useEffect(() => { setAt(null) }, [pathname])
  useEffect(() => {
    if (!open) return
    menu.current?.querySelector<HTMLElement>('[aria-pressed="true"]')?.focus()
    const key = (e: KeyboardEvent) => { if (e.key === 'Escape') { setAt(null); chip.current?.focus() } }
    const outside = (e: PointerEvent) => {
      const t = e.target as Node
      if (!menu.current?.contains(t) && !chip.current?.contains(t)) setAt(null)
    }
    document.addEventListener('keydown', key)
    document.addEventListener('pointerdown', outside)
    return () => { document.removeEventListener('keydown', key); document.removeEventListener('pointerdown', outside) }
  }, [open])
  useEffect(() => { // the bar re-lays itself out under an open menu (a late font or reading, a resize): it follows the chip
    if (!open) return
    let frame = 0
    const follow = () => {
      if (!chip.current) return  // the chip is off the page, the effect's cleanup is still to come
      const next = place(chip.current)
      setAt((was) => (was && (was.x !== next.x || was.y !== next.y) ? next : was))
      frame = requestAnimationFrame(follow)
    }
    follow()
    return () => cancelAnimationFrame(frame)
  }, [open])
  const pick = async (mode: Autonomy) => { await choose(mode); setAt(null); chip.current?.focus() }
  // the menu hangs from the bar, not from the chip: the chip cuts what overflows it
  const toggle = () => setAt(open ? null : place(chip.current!))
  return (
    <>
      <button ref={chip} type="button" className={`chip mode-chip ${autonomy === 'autonomous' ? 'gold' : ''}`} aria-expanded={open} onClick={toggle}
        title={autonomy === 'autonomous' ? 'Let it rip: autonomous. The lead agent decides most gates. Change it here.' : 'Crowd control: supervised. You decide the gates. Change it here.'}>
        <Icon name={now.icon} />{now.name}<Icon name="chevron" />
      </button>
      {at && (
        <div ref={menu} className="mode-menu" role="group" aria-label="Mode" style={{ '--x': `${at.x}px`, '--y': `${at.y}px` } as CSSProperties}>
          {MODES.map((m) => (
            <button key={m.id} type="button" className="opt" aria-pressed={m.id === autonomy} disabled={busy} onClick={() => pick(m.id)}>
              <b><Icon name={m.icon} /> {m.name} {m.id === autonomy && <Icon name="check" />}</b>
              <span>{m.means}</span>
            </button>
          ))}
        </div>
      )}
    </>
  )
}
