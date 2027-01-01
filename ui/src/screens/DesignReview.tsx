import { useEffect, useState } from 'react'
import { Link, Navigate, useNavigate } from 'react-router-dom'
import { api } from '../api'
import { useAsync } from '../hooks'
import { Icon } from '../lib/avatar'
import { Md } from '../lib/md'
import { useProject } from '../Shell'
import { Confirm, Empty, ErrorBox, Guard, NoteDialog, PageHead, useAction } from '../ui'

const FEAS: Record<string, { cls: string; text: string }> = {
  ok: { cls: 'ok', text: 'The architect says this is buildable' },
  concerns: { cls: 'warn', text: 'The architect has concerns' },
  blocker: { cls: 'bad', text: 'The architect sees a blocker' },
}

const CLICKABLE = [
  'Make this design clickable. Keep the look.',
  'Link the screens with <a href="<screen-id>.html">, so that every main journey can be clicked from start to end.',
  'Show simple states (dialog open, list empty, saved) with <details>, or with #name and CSS :target.',
  'No scripts, and no forms that submit.',
].join('\n')

const MAX_DEAD = 20  // GET /design sends no more than this many dead links

export default function DesignReview() {
  const { pid, detail, tick } = useProject()
  const nav = useNavigate()
  const q = useAsync(() => api.design(pid!), [pid], tick)
  const [ver, setVer] = useState<number | null>(null)
  const versions = q.data?.versions ?? []
  const v = versions.find((x) => x.version === (ver ?? q.data?.current)) ?? versions[versions.length - 1]
  const cm = useAsync(() => (v ? api.designComments(pid!, v.version) : Promise.resolve({ items: [] })), [pid, v?.version], tick)
  const [draft, setDraft] = useState<{ screen: string; x: number; y: number } | null>(null)
  const [dtext, setDtext] = useState('')
  const [dlg, setDlg] = useState<null | 'changes' | 'clickable' | 'approve'>(null)
  const act = useAction()
  useEffect(() => { setDraft(null) }, [v?.version])
  if (!pid) return <Navigate to="/" replace />

  const comments = cm.data?.items ?? []
  const open = comments.filter((c) => c.status === 'open')
  const place = (screen: string, e: React.MouseEvent<HTMLImageElement>) => {
    const r = e.currentTarget.getBoundingClientRect()
    setDraft({ screen, x: Math.round(((e.clientX - r.left) / r.width) * 1000) / 10, y: Math.round(((e.clientY - r.top) / r.height) * 1000) / 10 })
    setDtext('')
  }
  const addPin = async () => {
    if (!draft || !dtext.trim() || !v) return
    if (await act.run(() => api.designAddComment(pid, { ...draft, text: dtext.trim(), version: v.version }))) { setDraft(null); cm.reload(); q.reload() }
  }
  const feas = v?.feasibility
  const designOpen = !!q.data?.open  // the Design phase, or a milestone's round in Build
  const start = () => act.run(() => api.designStart(pid)).then(q.reload)
  const round = q.data?.round
  const copyOf = round?.copy_of  // the current version is still that one: starting the designer is the next move
  const offerStart = !!round && v?.version === q.data?.current && v.screens.length > 0 && !q.data.start_refused
  const askChanges = (note?: string) => { setDlg(null); act.run(() => api.designRequestChanges(pid, note)).then(() => { q.reload(); cm.reload() }) }
  const dead = v?.dead_links ?? []

  return (
    <>
      <PageHead title="Design review" sub="Album art: look at the mockups">
        {v && <>
          {offerStart && <button className={`btn ${copyOf ? 'btn-go' : 'btn-line'}`} disabled={act.busy} onClick={start} title="The designer changes these screens for the new milestone"><Icon name="play" />Start the design</button>}
          <button className="btn btn-line" disabled={act.busy || open.length === 0} onClick={() => setDlg('changes')} title="Send the open pins to the designer for the next version"><Icon name="rework" />Request changes{open.length ? ` (${open.length})` : ''}</button>
          <button className="btn btn-line" disabled={act.busy || !designOpen || v.version !== q.data?.current || v.screens.length === 0} onClick={() => setDlg('clickable')} title="Ask the designer to link the screens in the next version"><Icon name="play" />Make it clickable</button>
          <button className={`btn ${copyOf ? 'btn-line' : 'btn-go'}`} disabled={act.busy || v.screens.length === 0} onClick={() => setDlg('approve')} title={v.screens.length === 0 ? 'Nothing to approve: this version has no screens' : undefined}><Icon name="check" />Approve v{v.version}</button>
        </>}
      </PageHead>
      {round && <p className="muted" style={{ overflowWrap: 'anywhere' }}>For milestone {round.name}.{copyOf ? ` v${q.data?.current} is still a copy of v${copyOf}${offerStart ? ': start the design to change it' : ''}.` : ''}</p>}
      <Guard loading={q.loading && !q.data} error={q.error} what="the design">
        {versions.length === 0 ? (
          <Empty icon="image" title="No mockups yet"
            action={<button className="btn btn-go btn-big" disabled={act.busy || !designOpen} onClick={start}><Icon name="play" />Start the design</button>}>
            The designer makes clickable mockups from the signed brief, and screenshots show here as versions you can pin notes on.
            {!designOpen && <> The project is still in {detail?.current_phase ?? 'an earlier phase'}. Sign the brief first.</>}
          </Empty>
        ) : v && (
          <>
            <div className="row wrap" style={{ marginBottom: 14 }}>
              <span className="lbl">Versions</span>
              {versions.map((x) => (
                <button key={x.version} className="btn btn-sm" style={{ background: x.version === v.version ? 'var(--gold)' : 'transparent', color: x.version === v.version ? 'var(--ink)' : 'var(--text)', borderColor: x.version === v.version ? 'var(--ink-hard)' : 'var(--text-2)' }}
                  onClick={() => setVer(x.version)} aria-pressed={x.version === v.version}>v{x.version}{x.accepted ? ' (accepted)' : ''}{x.comments_open ? `, ${x.comments_open} open` : ''}</button>
              ))}
            </div>
            <div className="card" style={{ marginBottom: 14 }}>
              <div className="row wrap"><b>Feasibility</b><span className="plain">architect's check</span>
                {feas ? <span className={`pill ${FEAS[feas.verdict]?.cls ?? ''}`}>{FEAS[feas.verdict]?.text ?? feas.verdict}</span> : <span className="pill">Not checked yet</span>}</div>
              {feas?.notes
                ? <Md className="muted" text={feas.notes} />
                : <div className="muted" style={{ marginTop: 6 }}>When a new version is saved, the architect checks it against the architecture and leaves a note here.</div>}
            </div>
            {v.screens.length === 0 ? <Empty icon="image" title="No screens in this version"
              action={v.version !== q.data?.current || !designOpen ? undefined : q.data.start_refused
                ? <Link className="btn btn-line btn-big" to={`/p/${pid}/runs`}>Open Runs</Link>
                : <button className="btn btn-go btn-big" disabled={act.busy} onClick={start}><Icon name="play" />Start the design</button>}>
              Nothing to approve yet: screenshots appear when the designer saves screens.
              {v.version === q.data?.current && designOpen && q.data.start_refused && <div style={{ marginTop: 6 }}>No new start now: {q.data.start_refused}.</div>}</Empty> : (
              <>
              {dead.length > 0 && <div className="note" style={{ marginBottom: 14, overflowWrap: 'anywhere' }}>{dead.length === 1 ? '1 link leads' : `${dead.length}${dead.length >= MAX_DEAD ? ' or more' : ''} links lead`} nowhere: {dead.map((d) => `${d.from} -> ${d.to}`).join(', ')} (a link needs {'<screen-id>.html'})</div>}
              <div className="shots">
                {v.screens.map((s) => {
                  const key = s.id
                  return (
                    <figure key={key} className="shot" style={{ margin: 0 }}>
                      <div style={{ position: 'relative' }}>
                        <img src={s.png_url} alt={`Mockup ${s.title}. Click to pin a note.`} onClick={(e) => place(key, e)} />
                        {comments.filter((c) => c.screen === key).map((c, i) => <span key={c.uid} className={`pinmark ${c.status !== 'open' ? 'done' : ''}`} style={{ left: `${c.x}%`, top: `${c.y}%` }} title={c.text}><span>{i + 1}</span></span>)}
                        {draft?.screen === key && <span className="pinmark" style={{ left: `${draft.x}%`, top: `${draft.y}%` }}><span>+</span></span>}
                      </div>
                      <figcaption className="cap">{s.title} {s.html_url && <a href={s.html_url} target="_blank" rel="noreferrer" style={{ float: 'right' }}>Click through from here</a>}</figcaption>
                    </figure>
                  )
                })}
              </div>
              </>
            )}
            {draft && (
              <div className="card hi" style={{ marginTop: 14 }}>
                <div className="field"><label htmlFor="pin-t">New pin on {draft.screen} ({draft.x}%, {draft.y}%)</label>
                  <textarea id="pin-t" value={dtext} onChange={(e) => setDtext(e.target.value)} autoFocus placeholder="What should change here?" /></div>
                <div className="row"><button className="btn btn-go btn-sm" disabled={act.busy || !dtext.trim()} onClick={addPin}>Pin it</button><button className="btn btn-line btn-sm" onClick={() => setDraft(null)}>Cancel</button></div>
              </div>
            )}
            <h2 className="sec">Pin comments <small>{open.length} open of {comments.length}</small></h2>
            {comments.length === 0 ? <div className="note">Click on a screenshot to drop a pin with a note. Open pins go to the designer when you request changes.</div> : (
              <div className="stack">
                {comments.map((c, i) => (
                  <div key={c.uid} className="card row">
                    <span className={`pill ${c.status === 'open' ? 'warn' : 'ok'}`}>{i + 1}. {c.status}</span><span className="plain">{c.screen}</span>
                    <span className="grow">{c.text}</span>
                    {c.status === 'open'
                      ? <><button className="btn btn-line btn-sm" onClick={() => act.run(() => api.designCommentStatus(pid, c.uid, 'done')).then(cm.reload)}>Done</button><button className="btn btn-line btn-sm" onClick={() => act.run(() => api.designCommentStatus(pid, c.uid, 'wontfix')).then(cm.reload)}>Won't fix</button></>
                      : <button className="btn btn-line btn-sm" onClick={() => act.run(() => api.designCommentStatus(pid, c.uid, 'open')).then(cm.reload)}>Reopen</button>}
                  </div>
                ))}
              </div>
            )}
            {act.error && <div style={{ marginTop: 10 }}><ErrorBox error={act.error} /></div>}
          </>
        )}
      </Guard>
      {dlg === 'changes' && <NoteDialog title="Request changes" text={`${open.length} open pin${open.length === 1 ? '' : 's'} go to the designer. Add a note if you want.`} ok="Send to designer" onCancel={() => setDlg(null)} onOk={(n) => askChanges(n || undefined)} />}
      {dlg === 'clickable' && <NoteDialog title="Make it clickable" ok="Send to designer" onCancel={() => setDlg(null)} onOk={(n) => askChanges(n ? `${CLICKABLE}\n\n${n}` : CLICKABLE)}
        text={<>The designer gets this{open.length ? `, with ${open.length} open pin${open.length === 1 ? '' : 's'}` : ''}. Add a note if you want.<span className="note" style={{ display: 'block', marginTop: 8, whiteSpace: 'pre-wrap' }}>{CLICKABLE}</span></>} />}
      {dlg === 'approve' && v && <Confirm title={`Approve design v${v.version}?`} ok="Raise the pass" text={<>This raises the phase approval for Design{open.length ? ` (${open.length} pins are still open)` : ''}. You decide on it in <Link to={`/p/${pid}/approvals`}>Approvals</Link>.</>} onCancel={() => setDlg(null)} onOk={() => { setDlg(null); act.run(() => api.designApprove(pid, v.version)).then((r) => { if (r !== undefined) nav(`/p/${pid}/approvals`) }) }} />}
    </>
  )
}
