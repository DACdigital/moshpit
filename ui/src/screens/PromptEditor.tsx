import { useEffect, useRef, useState } from 'react'
import { api, ApiError, type PromptKind, type PromptView } from '../api'
import { useAsync } from '../hooks'
import { Diff, ErrorBox, Loading, Time, useAction } from '../ui'

const FIELD: Record<PromptKind, string> = { role: 'Role text', agent: 'Extra instructions' }

function Reach({ v }: { v: PromptView }) {
  const names = v.agents.map((a) => `${a.stage_name} (${a.id})`).join(', ')
  return (
    <p>
      {v.kind === 'role'
        ? <>Every agent of the role {v.name} gets this text: {names || 'none now'}.</>
        : <>Only {names} gets these instructions, after the role text.</>}
      {' '}A change counts from the next run; a run that is live keeps the old text. Tools, limits, permissions and gates stay as they are.
    </p>
  )
}

function Versions({ v, disabled, onUse }: { v: PromptView; disabled: boolean; onUse: (text: string, reason: string) => void }) {
  return (
    <>
      <h4>Versions</h4>
      {v.template !== null && v.template !== v.text && (
        <button className="btn btn-line btn-sm" type="button" disabled={disabled} onClick={() => onUse(v.template!, v.kind === 'role' ? 'Back to the moshpit template text' : 'Remove the extra instructions')}>
          {v.kind === 'role' ? 'Use the moshpit template text' : 'Remove the extra instructions'}
        </button>
      )}
      <ol className="versions">
        {v.history.map((h, i) => (
          <li key={h.commit}>
            <div><Time ts={h.at} />, {h.who ?? 'changed outside this editor'}{h.reason && <>: {h.reason}</>}{i === 0 && ' (current)'}</div>
            {h.text === null
              ? <div>This text cannot be shown here.</div>
              : <details><summary>Text</summary><pre>{h.text || '(empty)'}</pre></details>}
            {i > 0 && h.text !== null && h.text !== v.text && (
              <button className="btn btn-line btn-sm" type="button" disabled={disabled} onClick={() => onUse(h.text!, `Back to version ${h.commit.slice(0, 7)}`)}>Go back to this text</button>
            )}
          </li>
        ))}
      </ol>
    </>
  )
}

/** Edit a role text or one agent's instructions: change, look at the difference, save. `onDirty` tells the dialog that
 *  there is text to lose. */
export function PromptEditor({ pid, kind, id, onDirty, onSaved }: { pid: string; kind: PromptKind; id: string; onDirty: (dirty: boolean) => void; onSaved: () => void }) {
  const first = useAsync(() => api.prompt(pid, kind, id), [pid, kind, id])
  const [fresh, setFresh] = useState<PromptView | null>(null)
  const [typed, setTyped] = useState<string | null>(null)  // null: nothing typed yet
  const [reason, setReason] = useState('')
  const [diff, setDiff] = useState<string | null>(null)
  const [note, setNote] = useState<'saved' | 'changed' | null>(null)
  const answer = useRef<HTMLDivElement>(null)  // the newest answer: it can be far from the button that asked for it
  const failed = useRef<HTMLDivElement>(null)
  const start = useRef<HTMLElement | null>(null)  // the text field, or the note that says why there is none
  const act = useAction()
  useEffect(() => { if (note || diff !== null) answer.current?.scrollIntoView({ block: 'nearest' }) }, [note, diff])
  useEffect(() => { if (act.error) failed.current?.scrollIntoView({ block: 'nearest' }) }, [act.error])
  const v = fresh ?? first.data
  const ready = !!v && !act.busy
  useEffect(() => {  // a button that went away or was switched off lost the focus: it would be behind the dialog
    const at = document.activeElement
    if (ready && (!at || at === document.body || at.matches(':disabled'))) start.current?.focus({ preventScroll: true })
  }, [ready])
  const dirty = typed !== null && !!v && typed !== v.text
  useEffect(() => { onDirty(dirty); return () => onDirty(false) }, [dirty, onDirty])

  if (first.error) return <ErrorBox error={first.error} what="Could not load this text." />
  if (!v) return <Loading />
  const text = typed ?? v.text ?? ''
  const show = (t: string) => act.run(async () => setDiff((await api.previewPrompt(pid, kind, id, t)).diff))
  const use = (t: string, why: string) => { setTyped(t); setReason(why); setNote(null); setDiff(null); void show(t) }
  const save = (text: string, reason: string) => act.run(async () => {
    try {
      setFresh(await api.savePrompt(pid, kind, id, { text, base: v.base!, reason }))
      setTyped(null); setReason(''); setNote('saved')
      onSaved()
    } catch (e) {
      if (!(e instanceof ApiError && e.code === 'PROMPT_CHANGED')) throw e
      setFresh(await api.prompt(pid, kind, id))  // the typed text stays
      setTyped(text); setNote('changed')
    }
    setDiff(null)
  })
  return (
    <>
      <Reach v={v} />
      {v.problem && !dirty && (  /* a save of typed text loads that text, so the notice is about an unchanged one */
        <div className="note" role="alert" tabIndex={-1} ref={(e) => { if (e && v.text === null) start.current = e }}>
          {v.problem}
          {v.text !== null && (
            <div className="row">
              <button className="btn btn-line btn-sm" type="button" disabled={act.busy} onClick={() => save(v.text!, 'Load the text of the project repo')}>Save this text again</button>
            </div>
          )}
        </div>
      )}
      {note === 'saved' && <div className="note" role="status" ref={answer}>Saved. The next run gets this text.</div>}
      {note === 'changed' && (
        <div className="note" role="alert" ref={diff === null ? answer : undefined}>
          Not saved: the text changed since you opened it. Your text is kept below. Read the new text, then look at the difference again.
          {v.text !== null && <pre>{v.text || '(empty)'}</pre>}
        </div>
      )}
      {v.text !== null && (
        <>
          <div className="field">
            <label htmlFor="prompt-text">{FIELD[kind]}</label>
            <textarea id="prompt-text" ref={(e) => { if (e) start.current = e }} rows={12} value={text} disabled={act.busy} onChange={(e) => { setTyped(e.target.value); setDiff(null); if (note === 'saved') setNote(null) }} />
          </div>
          <div className="field">
            <label htmlFor="prompt-why">Why this change</label>
            <input id="prompt-why" type="text" maxLength={200} value={reason} disabled={act.busy} onChange={(e) => setReason(e.target.value)} />
          </div>
          {diff !== null && <div ref={answer}>{diff ? <Diff text={diff} /> : <p>No difference to the current text.</p>}</div>}
          <div className="row">
            {diff
              ? <button className="btn btn-go" type="button" disabled={act.busy || !reason.trim()} onClick={() => save(text, reason)}>{reason.trim() ? 'Save' : 'Say why to save'}</button>
              : <button className="btn btn-go" type="button" disabled={act.busy || !dirty} onClick={() => show(text)}>Show the difference</button>}
          </div>
        </>
      )}
      {act.error && <div ref={failed}><ErrorBox error={act.error} /></div>}
      <Versions v={v} disabled={act.busy || v.text === null} onUse={use} />
    </>
  )
}
