import { useCallback, useEffect, useState } from 'react'
import { api, type ImportItem, type SessionInfo } from '../api'
import { useAsync, useInterval } from '../hooks'
import { ErrorBox, Modal, Time, useAction } from '../ui'

const MAX = 20  // as the server: flow/session_import.MAX_IDS
const POLL_MS = 1000

const size = (n: number) => n < 1024 * 1024 ? `${Math.max(1, Math.round(n / 1024))} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`

function State({ item }: { item: ImportItem }) {
  if (item.state === 'failed') return <span className="st bad">failed: {item.reason}</span>
  return <span className={`st ${item.state === 'done' ? 'ok' : ''}`}>{{ waiting: 'waiting', running: 'writing the note', done: 'note saved' }[item.state]}</span>
}

/** The pick screen: the project's Claude Code sessions, the person ticks some, moshpit writes one note on each.
 *  The import runs on the server, so closing the dialog does not stop it. */
export function SessionImport({ pid, picked, setPicked, settled, setSettled, onClose }: {  // the ticks outlive the dialog
  pid: string; picked: string[]; setPicked: (ids: string[]) => void
  settled: boolean; setSettled: (v: boolean) => void  // the ticks already follow how the last import ended
  onClose: () => void
}) {
  const list = useAsync(() => api.sessions(pid), [pid])
  const [progress, setProgress] = useState<ImportItem[] | null>(null)  // null: not known yet, so nothing can start
  const [pollError, setPollError] = useState<unknown>(null)
  const act = useAction()
  const running = !!progress?.some((i) => i.state === 'waiting' || i.state === 'running')

  const poll = useCallback(() => api.sessionImport(pid)
    .then((r) => { setProgress(r.items); setPollError(null) })
    .catch(setPollError), [pid])
  useEffect(() => { poll() }, [poll])
  useInterval(() => { if (running) poll() }, POLL_MS)
  // Once per import, when it ends: a saved session loses its tick and a failed one has it, so Import retries only those.
  useEffect(() => {
    if (settled || running || !progress?.length) return
    const failed = progress.filter((i) => i.state === 'failed').map((i) => i.id)
    const rest = picked.filter((id) => !progress.some((i) => i.id === id))
    setPicked([...rest, ...failed])
    setSettled(true)
  }, [progress, running, settled, picked, setPicked, setSettled])

  const sessions: SessionInfo[] = list.data?.items ?? []
  const chosen = picked.filter((id) => sessions.some((s) => s.id === id))  // one may be gone since it was ticked
  const start = async () => {
    const r = await act.run(() => api.sessionImportStart(pid, chosen))
    if (r) { setProgress(r.items); setSettled(false) }
  }
  // The result of the last import stands where the count does, until the person changes a tick.
  const count = (state: ImportItem['state']) => progress?.filter((i) => i.state === state).length ?? 0
  const saved = count('done'), failed = count('failed')
  const retry = sessions.filter((s) => progress?.some((i) => i.id === s.id && i.state === 'failed'))
  const untouched = chosen.length === retry.length && retry.every((s) => chosen.includes(s.id))
  const result = !running && untouched
    ? [saved && `${saved} note${saved === 1 ? '' : 's'} saved`, failed && `${failed} failed`].filter(Boolean).join(', ')
    : ''
  const error = list.error ?? pollError
  return (
    <Modal title="Import Claude Code sessions" wide onClose={onClose}>
      <p>The analyst reads what was said in each picked session and writes one note on it. The notes are saved as sources in the project repository.</p>
      {error ? <ErrorBox error={error} action={<button className="btn btn-line btn-sm" onClick={() => { list.reload(); poll() }}>Try again</button>} /> : null}
      {!list.data && !list.error && <p>Looking for sessions...</p>}
      {list.data && sessions.length === 0 && <p>No Claude Code sessions of this project were found for the account moshpit runs on.</p>}
      <div className="sessions">
        {sessions.map((s) => {
          const item = progress?.find((i) => i.id === s.id)
          const on = chosen.includes(s.id)
          return (
            <label key={s.id} className="check sess">
              <input type="checkbox" checked={on} disabled={running || (!on && chosen.length >= MAX)}
                onChange={() => setPicked(on ? chosen.filter((x) => x !== s.id) : [...chosen, s.id])} />
              <span className="what">
                <b>{s.title || 'Claude Code session'}</b>
                <span className="meta">{(s.ended || s.started) && <><Time ts={s.ended || s.started} /> · </>}{s.branch ? `${s.branch} · ` : ''}{size(s.bytes)}{s.live ? ' · in use now' : ''}</span>
                {item && <State item={item} />}
              </span>
            </label>
          )
        })}
      </div>
      {act.error && <ErrorBox error={act.error} />}
      {running && <p role="status">The import is running. You can close this window.</p>}
      <div className="row" style={{ flexWrap: 'wrap', marginTop: 10 }}>
        {(result || chosen.length > 0) && <span className="meta grow">{result || `${chosen.length} of at most ${MAX} picked`}</span>}
        <button className="btn btn-line" onClick={onClose}>Close</button>
        <button className="btn btn-go" disabled={!chosen.length || !progress || running || act.busy} onClick={start}>
          {chosen.length ? `Import ${chosen.length} session${chosen.length === 1 ? '' : 's'}` : 'Import'}
        </button>
      </div>
    </Modal>
  )
}
