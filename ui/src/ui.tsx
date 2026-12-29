import { useEffect, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { errText, isMissing, type PhaseInfo } from './api'
import { Icon } from './lib/avatar'
import { formatStamp } from './lib/time'
import { PHASE_FUN } from './store'

export function Empty({ icon = 'disc', title, children, action }: { icon?: string; title: string; children?: ReactNode; action?: ReactNode }) {
  return (
    <div className="card empty">
      <div className="ic"><Icon name={icon} /></div>
      <h3>{title}</h3>
      {children && <p>{children}</p>}
      {action}
    </div>
  )
}

export function ErrorBox({ error, what, action }: { error: unknown; what?: string; action?: ReactNode }) {
  return (
    <div className="errbox" role="alert">
      <Icon name="alert" />
      <div>{what ? <b>{what} </b> : null}{errText(error)}{action && <div style={{ marginTop: 8 }}>{action}</div>}</div>
    </div>
  )
}

/** Shown when an endpoint of the spec is not on the running backend yet (404). */
export function NotBuilt({ what, error }: { what: string; error?: unknown }) {
  return (
    <Empty icon="alert" title="Not on this backend yet">
      {what} is part of the M4 API and the running moshpit does not serve it. Update and restart the backend, then reload.
      {error ? <span className="plain" style={{ display: 'block', marginTop: 6 }}>{errText(error)}</span> : null}
    </Empty>
  )
}

/** A unified diff, as git gives it. The header of a file, up to its first @@, gets no colour. A new file can come
 *  as + lines alone, with no header. */
export function Diff({ text }: { text: string }) {
  let body = !/^(diff |--- )/.test(text)
  return (
    <pre className="diff">
      {text.split('\n').map((l, i) => {
        if (l.startsWith('@@')) body = true
        else if (l.startsWith('diff ')) body = false
        return <span key={i} className={body && l.startsWith('+') ? 'add' : body && l.startsWith('-') ? 'del' : ''}>{l}{'\n'}</span>
      })}
    </pre>
  )
}

export function Loading({ text = 'Tuning up' }: { text?: string }) {
  return <div className="spin" role="status">{text}...</div>
}

/** A reload failed and the screen still shows what it had: say so, and offer the reload again. */
export function Stale({ error, what, retry }: { error: unknown; what: string; retry: () => void }) {
  return (
    <>
      <ErrorBox error={error} what={`Could not load ${what}.`} />
      <p className="note">This is the list from before. It may be out of date. <button className="btn btn-line btn-sm" onClick={retry}>Try again</button></p>
    </>
  )
}

export function Guard({ loading, error, what, children }: { loading: boolean; error: unknown; what: string; children: ReactNode }) {
  if (error && isMissing(error)) return <NotBuilt what={what} error={error} />
  if (error) return <ErrorBox error={error} what={`Could not load ${what}.`} />
  if (loading) return <Loading />
  return <>{children}</>
}

export function Modal({ title, children, onClose, wide }: { title: string; children: ReactNode; onClose: () => void; wide?: boolean }) {
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const prev = document.activeElement as HTMLElement | null
    ref.current?.querySelector<HTMLElement>('button, textarea, input')?.focus()
    const k = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    document.addEventListener('keydown', k)
    return () => { document.removeEventListener('keydown', k); prev?.focus() }
  }, [onClose])
  return createPortal(
    <div className="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose() }}>
      <div className="modal" role="dialog" aria-modal="true" aria-label={title} ref={ref} style={wide ? { width: 'min(720px,100%)' } : undefined}>
        <h3>{title}</h3>
        {children}
      </div>
    </div>,
    document.body,
  )
}

/** In-page confirm dialog (never window.confirm). */
export function Confirm({ title, text, ok, danger, onOk, onCancel }: { title: string; text: ReactNode; ok: string; danger?: boolean; onOk: () => void; onCancel: () => void }) {
  return (
    <Modal title={title} onClose={onCancel}>
      <p>{text}</p>
      <div className="row">
        <button className="btn btn-line" onClick={onCancel}>Cancel</button>
        <button className={`btn ${danger ? 'btn-kill' : 'btn-go'}`} onClick={onOk}>{ok}</button>
      </div>
    </Modal>
  )
}

/** Dialog with a note field (reject with a reason, request changes). */
export function NoteDialog({ title, text, ok, required, initial = '', onOk, onCancel }: { title: string; text?: ReactNode; ok: string; required?: boolean; initial?: string; onOk: (note: string) => void; onCancel: () => void }) {
  const [note, setNote] = useState(initial)
  return (
    <Modal title={title} onClose={onCancel}>
      {text && <p>{text}</p>}
      <div className="field">
        <label htmlFor="note-f">Note</label>
        <textarea id="note-f" value={note} onChange={(e) => setNote(e.target.value)} />
      </div>
      <div className="row">
        <button className="btn btn-line" onClick={onCancel}>Cancel</button>
        <button className="btn btn-go" disabled={required && !note.trim()} onClick={() => onOk(note.trim())}>{ok}</button>
      </div>
    </Modal>
  )
}

export function Bar({ value, total, hot }: { value: number; total: number; hot?: boolean }) {
  const pct = total > 0 ? Math.min(100, Math.round((value / total) * 100)) : 0
  return <div className="pbar" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}><i className={hot ? 'hot' : ''} style={{ width: `${pct}%` }} /></div>
}

/** Phase bar: plain names visible, the metal name on hover and focus. */
export function PhaseBar({ phases, small }: { phases: PhaseInfo[]; small?: boolean }) {
  return (
    <div className={`legs ${small ? 'small' : ''}`} role="list">
      {phases.map((p, i) => {
        const fun = p.fun || PHASE_FUN[p.id]
        const status = p.status || 'todo'
        return (
          <div key={p.id} className={`leg ${status}`} role="listitem" tabIndex={0} title={fun ? `${fun} (${p.name})` : p.name}>
            <Icon name={status === 'done' ? 'check' : status === 'active' ? 'zap' : 'clock'} />
            <span className="nm">{p.name}</span>
            {!small && <span className="plain" style={{ color: 'inherit', opacity: .7 }}>{i + 1}</span>}
            {fun && !small && <span className="hc" role="tooltip"><b>{fun}</b><br />{p.name} phase, {status === 'active' ? 'on now' : status === 'done' ? 'done' : 'not started'}.</span>}
          </div>
        )
      })}
    </div>
  )
}

export function ago(ts?: string | null): string {
  if (!ts) return ''
  const d = Date.parse(ts)
  if (Number.isNaN(d)) return ts
  const s = Math.max(0, Math.round((Date.now() - d) / 1000))
  if (s < 60) return 'just now'
  if (s < 3600) return `${Math.floor(s / 60)} min ago`
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`
  return `${Math.floor(s / 86400)} d ago`
}

/** The exact time ("19 Dec 22:41", local time). The relative time is the hover text. */
export function Time({ ts, className }: { ts?: string | null; className?: string }) {
  if (!ts) return null
  const ms = Date.parse(ts)
  if (Number.isNaN(ms)) return <>{ts}</>
  return <time className={className} dateTime={new Date(ms).toISOString()} title={ago(ts)}>{formatStamp(ts)}</time>
}

export function Toast({ text, kind = 'ok', n, onDone }: { text: string; kind?: 'ok' | 'err'; n?: number; onDone: () => void }) {
  const done = useRef(onDone)
  done.current = onDone // Shell hands a new closure every render: the timer calls the newest one, but re-renders from live events do not restart it
  useEffect(() => { const t = setTimeout(() => done.current(), kind === 'err' ? 8000 : 3500); return () => clearTimeout(t) }, [text, kind, n]) // n is Shell's number for the message: a new message, the same words included, gets a new timer; the text restarts the boxes that carry no number
  return <div className="toast" role="status">{kind === 'err' ? <div className="errbox"><Icon name="alert" /><div>{text}</div></div> : <div className="note" style={{ background: 'var(--card)', color: 'var(--card-text)' }}>{text}</div>}</div>
}

/** Small hook: run an async action with busy state and an error message. */
export function useAction() {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const run = async <T,>(fn: () => Promise<T>): Promise<T | undefined> => {
    setBusy(true); setError(null)
    try { return await fn() } catch (e) { setError(errText(e)); return undefined } finally { setBusy(false) }
  }
  return { busy, error, run, clear: () => setError(null) }
}

export function PageHead({ title, sub, children }: { title: string; sub?: string; children?: ReactNode }) {
  return <div className="page-h"><h1>{title}</h1>{sub && <span className="sub">{sub}</span>}<span className="grow" />{children}</div>
}

/** Map action.screen of /next to a route. */
export function screenPath(pid: string, screen: string): string {
  const s = screen.replace(/^\//, '')
  if (!s || s === 'home') return `/p/${pid}`
  return `/p/${pid}/${s}`
}
