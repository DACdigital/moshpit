import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useLocation } from 'react-router-dom'
import type { Autonomy } from './api'
import { Icon } from './lib/avatar'
import { MODES, useModeChange } from './ModeChip'

/** The phone's bottom menu stands where this is true, and no top bar: the same limit as in app.css. */
const PHONE = '(max-width: 900px)'

export function usePhone() {
  const [phone, setPhone] = useState(() => matchMedia(PHONE).matches)
  useEffect(() => {
    const query = matchMedia(PHONE)
    const read = () => setPhone(query.matches)
    query.addEventListener('change', read)
    read()
    return () => query.removeEventListener('change', read)
  }, [])
  return phone
}

interface Mode { pid: string; autonomy: Autonomy; onChanged: () => void; onError: (text: string) => void }

function ModeChoice({ autonomy, busy, choose }: { autonomy: Autonomy; busy: boolean; choose: (mode: Autonomy) => void }) {
  return (
    <div className="panel-modes" role="group" aria-label="Mode">
      {MODES.map((m) => (
        <button key={m.id} type="button" className="opt" aria-pressed={m.id === autonomy} disabled={busy} onClick={() => choose(m.id)}>
          <b><Icon name={m.icon} /> {m.name}</b>
          <span>{m.short}</span>
        </button>
      ))}
    </div>
  )
}

/** The strip above the bottom menu, and the panel that slides up from it. `children` are the panel's rows. */
export function PhoneStrip({ open, setOpen, counts, mode, canKill, onKill, children }: {
  open: boolean; setOpen: (open: boolean) => void; counts: string; mode?: Mode; canKill: boolean; onKill: () => void; children: ReactNode
}) {
  const strip = useRef<HTMLButtonElement>(null)
  const panel = useRef<HTMLDivElement>(null)
  const { pathname } = useLocation()
  // held here, not in the panel: a panel closed and opened again takes no second choice while the first is saved
  const { busy, choose } = useModeChange(mode?.pid ?? '', mode?.onChanged ?? (() => {}), mode?.onError ?? (() => {}))
  useEffect(() => { setOpen(false) }, [pathname, setOpen])
  const close = () => { setOpen(false); strip.current?.focus() }
  useEffect(() => {
    if (!open) return
    const box = panel.current!  // the choice that is on: the mode comes first, a list of both selectors would not
    const on = box.querySelector<HTMLElement>('[aria-pressed="true"]')
    ;(on?.matches(':disabled') ? box : on ?? box.querySelector('button'))?.focus()  // while a change is saved: the panel
    const key = (e: KeyboardEvent) => { if (e.key === 'Escape') close() }
    document.addEventListener('keydown', key)
    const prev = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => { document.removeEventListener('keydown', key); document.body.style.overflow = prev }
  }, [open]) // eslint-disable-line react-hooks/exhaustive-deps
  const now = mode && MODES.find((m) => m.id === mode.autonomy)
  const kill = () => { if (open) close(); onKill() }  // the dialog gives the focus back to what had it: the strip
  return (
    <>
      <div className="phone-strip">
        <button ref={strip} type="button" className="strip-open" aria-label="Show controls" aria-describedby="strip-words" aria-expanded={open} onClick={() => setOpen(true)}>
          <span id="strip-words" className="strip-words">
            <b>{counts}</b>
            {now && <span className={mode.autonomy === 'autonomous' ? 'gold' : ''}><Icon name={now.icon} /> {now.name}</span>}
          </span>
          <Icon name="chevron" />
        </button>
        <button type="button" className="strip-stop" aria-label="Kill the amps" disabled={!canKill} onClick={kill}><Icon name="power" /></button>
      </div>
      {open && (
        <>
          <div className="panel-scrim" onClick={close} aria-hidden="true" />
          <div ref={panel} className="phone-panel" role="dialog" aria-label="Controls" tabIndex={-1}>
            {mode && <ModeChoice autonomy={mode.autonomy} busy={busy} choose={choose} />}
            {children}
            <button type="button" className="btn btn-kill" disabled={!canKill} onClick={kill}><Icon name="power" />Kill the amps</button>
            <button type="button" className="sr-only" onClick={close}>Close controls</button>
          </div>
        </>
      )}
    </>
  )
}
