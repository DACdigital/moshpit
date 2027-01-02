import { useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { api, type Approval, type ProjectDetail, WAIVE_REASON, type WaiveReason } from '../api'
import { Avatar, Icon, RoleTag, specFor, stateOf } from '../lib/avatar'
import { FullPlan } from '../lib/fullPlan'
import { MergeChecks } from '../lib/mergeChecks'
import { AgentWords, Choices, Options, reading } from '../lib/question'
import { ChangesDialog, sendsBack } from '../lib/sendBack'
import { UncheckedNotes } from '../lib/unchecked'
import { Diff, ErrorBox, NoteDialog, Time, useAction } from '../ui'

/** Gate kinds in band words, with the plain term always shown. */
export const GATE_INFO: Record<string, { fun: string; plain: string; cls: string; icon: string }> = {
  stuck: { fun: 'Mic check', plain: 'Question', cls: 'g-mic', icon: 'mic' },
  risky: { fun: 'Pyro', plain: 'Risky action', cls: 'g-pyro', icon: 'flame' },
  merge: { fun: 'Press it', plain: 'Merge', cls: 'g-press', icon: 'disc' },
  budget: { fun: 'Bar tab', plain: 'Budget', cls: 'g-tab', icon: 'coins' },
  role: { fun: 'Audition', plain: 'New role', cls: 'g-aud', icon: 'userplus' },
  phase: { fun: 'Backstage pass', plain: 'Phase approval', cls: 'g-pass', icon: 'ticket' },
  spec: { fun: 'Backstage pass', plain: 'Spec approval', cls: 'g-pass', icon: 'scroll' },
  scenario_change: { fun: 'Set change', plain: 'Scenario change', cls: 'g-pass', icon: 'scroll' },
}

/** Where the whole change of a merge card can be read. */
function whereToRead(p: any): string {
  return `${p.github_main ? "on GitHub's main" : `on the branch ${p.branch}`} (commit ${String(p.github_main || p.head).slice(0, 12)}) before you approve.`
}

/** File names of a task, as the server cleans those of GitHub's main (`hygiene.display_keys`): the payload has them whole. */
function plainNames(names: unknown[]): string[] {
  const shown = names.slice(0, 20).map((n) => String(n).replace(/[^\p{L}\p{N}_ .:/~@+-]/gu, '?')).map((n) => (n.length > 80 ? `${n.slice(0, 77)}...` : n))
  return names.length > 20 ? [...shown, `and ${names.length - 20} more`] : shown
}

function summary(a: Approval): string {
  const p = a.payload || {}
  const deps = Array.isArray(p.dependency_files) ? (p.github_main ? p.dependency_files : plainNames(p.dependency_files)) : []
  if (a.gate === 'stuck') {
    const q = reading(a)  // a question written for a person is the title of the card; the agent's words are folded
    return q.plain ? '' : q.question
  }
  if (a.gate === 'risky') return [p.tool || p.action, typeof p.input === 'string' ? p.input : p.command].filter(Boolean).join(': ')
  if (a.gate === 'phase' && Array.isArray(p.checks)) {
    const name = (c: any) => String(c.id).replace(/_/g, ' ')
    const bad = p.checks.filter((c: any) => !c.ok && !c.warning)
    const warn = p.checks.filter((c: any) => !c.ok && c.warning)
    const parts = [
      p.override ? `Override: ${p.override_reason}.` : '',
      p.override && p.verdict?.best === false ? `The lead says not yet: ${String(p.verdict.summary).slice(0, 300)}` : '',
      bad.length ? `${bad.length} check${bad.length > 1 ? 's' : ''} failing: ${bad.map(name).join(', ')}` : 'All required checks pass.',
      warn.length ? `Warning: ${warn.map(name).join(', ')}.` : '',
    ]
    return parts.filter(Boolean).join(' ')
  }
  if (a.gate === 'phase' && Array.isArray(p.incomplete) && p.incomplete.length) return `Open sections: ${p.incomplete.join(', ')}`
  if (a.gate === 'merge') {
    const parts = [
      p.since_review?.unknown ? `What changed since the review could not be worked out. Read the branch ${whereToRead(p)}` : '',
      p.since_review?.solved?.length ? `A conflict with main was solved by hand: ${p.since_review.solved.join(', ')}.` : '',
      p.since_review?.files ? `Changed since the review: ${p.since_review.files.join(', ')}. No reviewer read these changes.` : '',
      p.reopened ? 'The last approval does not count for this merge.' : '',
      Array.isArray(p.config_changed) && p.config_changed.length
        ? `This change edits files that decide what the agents are told and may run, or that can start programs on your computer: ${p.config_changed.join(', ')}. A person must read them before the merge, whatever the approval mode.` : '',
      deps.length
        ? `This change edits dependency files: ${deps.join(', ')}. Read them ${whereToRead(p)}` : '',
      Array.isArray(p.gates_changed) && p.gates_changed.length ? `This change edits gate rules: ${p.gates_changed.join(', ')}` : '',
      Array.isArray(p.outside_owns) && p.outside_owns.length ? `Changes files outside its owns: ${p.outside_owns.join(', ')}` : '',
      p.tests_with ? `Checked with the acceptance tests of ${p.tests_with.task}, which were not on main yet.` : '',
      Array.isArray(p.tests_outside) && p.tests_outside.length ? `The tests also change files outside tests/acceptance, which this merge does not bring: ${plainNames(p.tests_outside).join(', ')}` : '',
      Array.isArray(p.waived) && p.waived.length ? `A person let these scenarios of earlier items fail: ${p.waived.map((w: { item: string; scenarios: string[]; note: string; reason: WaiveReason }) => `${w.item} ${w.scenarios.join(', ')}, ${WAIVE_REASON[w.reason]} (${w.note})`).join('; ')}` : '',
      Array.isArray(p.test_setup) && p.test_setup.length ? `Changes files that steer the test run: ${plainNames(p.test_setup).join(', ')}` : '',
    ].filter(Boolean)
    if (parts.length) return parts.join(' ')
  }
  return ''
}

/** A recorded answer as text: the answer to a questions list is a dict, shown as one "question: answer" line each. */
export function answerText(v: unknown): string {
  if (typeof v === 'string') return v
  if (!v || typeof v !== 'object' || Array.isArray(v)) return JSON.stringify(v)
  return Object.entries(v).map(([q, x]) => `${q}: ${typeof x === 'string' ? x : JSON.stringify(x)}`).join('\n')
}

/** What a decided question card appends after "by …", leading dots and all, or "" when there is nothing to show.
 *  The answer of a person is the whole story. A decision that is not a person's keeps the reason it left beside the
 *  answer, because that answer does not say why. The recommendation of whoever escalated the question is never shown
 *  here. Two sentences are joined with one full stop, also when a reason already ends with one. */
export function reasonLine(a: Approval): string {
  if (a.decider_kind === 'human' && a.answer) return `. Answer: ${answerText(a.answer)}`
  const parts = [a.decision_note ? `Why: ${a.decision_note}` : '', a.answer ? `Answer: ${answerText(a.answer)}` : '']
  let line = ''
  for (const part of parts) {
    if (!part) continue
    line = line ? `${line}${line.endsWith('.') ? '' : '.'} ${part}` : `. ${part}`
  }
  return line
}

export function PassCard({ a, d, pid, onDone, readOnly }: { a: Approval; d: ProjectDetail | null; pid: string; onDone: () => void; readOnly?: boolean }) {
  const prompt = a.gate === 'role' ? a.payload?.prompt : undefined  // a proposed prompt text, not a new role
  const gate = GATE_INFO[a.gate] || { fun: a.gate, plain: a.gate, cls: 'g-pass', icon: 'ticket' }
  const newRole = a.gate === 'role' ? a.payload?.new_role : undefined  // a role the lead proposed, as a file
  const info = prompt ? { ...gate, fun: 'New lyrics', plain: 'Prompt change' } : newRole?.base ? { ...gate, plain: 'Role change' } : gate
  const agent = d?.agents.find((x) => x.id === a.agent_id)
  const role = d?.roles.find((r) => r.id === (agent?.role_id || a.payload?.role))
  const act = useAction()
  const [dlg, setDlg] = useState<null | 'reject' | 'reverse' | 'withdraw'>(null)
  const [answer, setAnswer] = useState('')
  // A card whose call went through takes no second one while the list reloads. The reload brings a new `a`, and
  // with it the card is usable again, also when nothing changed (a merge that has to be retried once more).
  const [sentFor, setSentFor] = useState<Approval | null>(null)
  const busy = act.busy || sentFor === a
  const latest = useRef(a)  // the list may reload while a call runs: what is marked is the newest `a`
  latest.current = a
  const open = a.status === 'open'
  const signs = a.gate === 'phase' && a.payload?.phase_id === 'discovery'  // signed where the text is read
  const r = reading(a)  // the version written for this person, or the agent's own fields
  const title = r.plain && r.question ? r.question : a.title  // a question a person reads: not the agent's title
  const go = async (fn: () => Promise<unknown>) => { await act.run(async () => { await fn(); setSentFor(latest.current) }); onDone() }
  const back = sendsBack(a, d?.autonomy)  // '' where a rejection ends it
  // the lead's options decide a spec approval, each named for what it does; every other card keeps its buttons
  const picks = open && !readOnly && a.mode === 'human' && a.gate === 'spec' && !!r.asProposed
  const asWritten = a.gate !== 'stuck' && r.plain  // an approval the lead passed on: its question is the title
  // From the approval itself, so it shows after a reload, in another tab and for another person.
  const notices = open || !a.decision_warning ? [] : [a.decision_warning]
  const waitingLead = open && a.mode !== 'human'
  // approve once and remember it for the same narrow kind of gate
  const [remember, setRemember] = useState(false)
  const [covers, setCovers] = useState(() => suggestCovers(a))
  const canRemember = ['risky', 'spec', 'merge'].includes(a.gate) && !(a.gate === 'spec' && a.payload?.changed) && !!suggestCovers(a)
  const coveredBy: string | undefined = a.payload?.covered_by
  const approve = () => go(() => api.decide(pid, a.id, 'approve', undefined, undefined, remember ? covers.trim() : undefined))
  const pick = (option: string, approves: boolean) => approves ? approve() : go(() => api.decide(pid, a.id, 'reject', option))

  return (
    <article className={`pass ${open || a.merge_retry ? '' : 'done'} ${info.cls}`} aria-label={`${info.plain}: ${title}`}>
      <div className="strip"><span className="hole" /><Icon name={info.icon} /><span className="vt" title={info.fun}>{info.plain}</span><span className="hole" /></div>
      <div className="body">
        <div className="top2">
          {agent && <Avatar spec={specFor(role, agent)} size={28} state={stateOf(agent.status, agent.started_at, agent.step)} />}
          {agent && <span>{agent.stage_name}</span>}
          {role && <RoleTag role={role} />}
          <span title={info.plain}>{info.fun}</span>
          <span className="age"><Time ts={open ? a.created_at : a.decided_at} /></span>
        </div>
        <div className="t">{title}</div>
        {asWritten && <p className="detail">{a.title}</p>}
        {summary(a) && <p className="detail">{summary(a)}</p>}
        {r.why && <p className="detail">Why it matters: {r.why}</p>}
        {r.plain && a.gate === 'stuck' && <AgentWords a={a} />}
        {asWritten && <Choices a={a} autonomy={d?.autonomy} busy={busy || (remember && !covers.trim())} pick={picks ? pick : undefined} />}
        {asWritten && a.gate === 'spec' && a.payload?.item_id && a.payload.kind !== 'scenarios' && <FullPlan pid={pid} item={String(a.payload.item_id)} />}
        {a.gate === 'merge' && a.task_id && a.payload?.evidence && (
          <p className="detail">Builder's report: {String(a.payload.evidence)}. <Link to={`/p/${pid}/outcomes?task=${encodeURIComponent(a.task_id)}`}>Read the report</Link></p>
        )}
        {a.gate === 'stuck' && !r.plain && a.payload?.recommendation && <p className="detail">Agent suggests: {String(a.payload.recommendation)}</p>}
        {notices.map((m) => <div key={m} className="note warn-note" role="alert">{m}</div>)}
        {a.merge_wait && <div className="note warn-note" role="status">{a.merge_wait.text}</div>}
        {prompt && <PromptChange a={a} d={d} />}
        {a.gate === 'merge' && <MergeChecks pid={pid} p={a.payload} />}
        {a.gate === 'merge' && <UncheckedNotes pid={pid} lines={a.payload?.unchecked} />}
        {newRole && <RoleChange a={a} d={d} />}
        {a.gate === 'merge' && a.payload?.config_diff && <ShownChange p={a.payload} diff={a.payload.config_diff} cut={a.payload.config_cut} hidden={a.payload.config_hidden} />}
        {a.gate === 'merge' && a.payload?.since_review?.diff && <ShownChange p={a.payload} title="Changes since the review" {...a.payload.since_review} />}
        {a.gate === 'spec' && a.payload?.kind === 'scenarios' && <ScenarioList a={a} pid={pid} />}
        {a.gate === 'scenario_change' && <ScenarioChange item={a.payload?.earlier_item} {...a.payload} />}
        {a.gate === 'merge' && Array.isArray(a.payload?.scenario_changes) && (
          <>
            {a.payload.scenario_changes.some((c: any) => c.item) && <p className="detail">Changes scenarios of earlier items. Their new tests passed on the merged code and go to main with it.</p>}
            {a.payload.scenario_changes.some((c: any) => !c.item) && <p className="detail">Changes test files of the project. The project's test command passed on the merged code; a file that command does not collect did not run. The files go to main with the code.</p>}
            {a.payload.scenario_changes.map((c: any) => <ScenarioChange key={c.id} {...c} />)}
          </>
        )}
        {!open && (
          <div className="row wrap">
            <span className={`verdict ${a.status}`}><Icon name={a.status === 'rejected' || a.status === 'expired' ? 'x' : a.status === 'withdrawn' ? 'undo' : 'check'} />{a.status}</span>
            <span className="detail" style={{ margin: 0, whiteSpace: 'pre-line' }}>
              by {coveredBy && a.decided_by === 'lead' ? `moshpit (covered by ${coveredBy})`
                : <>{a.decider_kind === 'human' ? 'you' : a.decider_kind || 'moshpit'}{a.decided_by && a.decider_kind !== 'human' ? ` (${a.decided_by})` : ''}</>}
              {/* A question shows what the person answered, not the recommendation of whoever escalated it; a decision
                  that is not a person's keeps the reason it left beside the answer (reasonLine). */}
              {(a.gate === 'stuck' || a.gate === 'question') ? reasonLine(a) || '. No reason given.'
                : a.decision_note ? `. Why: ${a.decision_note}` : a.answer ? `. Answer: ${answerText(a.answer)}` : '. No reason given.'}
            </span>
            {coveredBy && (
              <Link className="chip" to={`/p/${pid}/inbox`} title={`Answered from decision ${coveredBy}. To stop this, replace that decision in the inbox.`}>
                <Icon name="check" />Answered by {coveredBy}
              </Link>
            )}
            {!readOnly && a.merge_retry && a.task_id && (
              <button className="btn btn-go" disabled={busy} onClick={() => go(() => api.mergeTask(pid, a.task_id!))}><Icon name="disc" />{a.merge_wait ? 'Try again' : 'Retry merge'}</button>
            )}
            {!readOnly && (a.status === 'approved' || a.status === 'rejected') && a.gate !== 'stuck' && a.decider_kind !== 'human' && !(prompt && a.status === 'rejected') && !(newRole && a.status === 'approved') && (
              <button className="btn btn-no btn-sm" disabled={busy} onClick={() => setDlg('reverse')}><Icon name="undo" />Reverse</button>
            )}
          </div>
        )}
        {open && !readOnly && a.mode === 'human' && (
          <>
            {a.gate === 'stuck' && (
              <div className="stack" style={{ marginBottom: 8 }}>
                {r.items.length > 0 && <Options a={a} answer={answer} onPick={setAnswer} />}
                <textarea value={answer} onChange={(e) => setAnswer(e.target.value)} placeholder="Your answer" rows={2} aria-label="Your answer" style={{ background: 'var(--card-2)', color: 'var(--card-text)' }} />
              </div>
            )}
            <div className="acts">
              {signs
                ? <Link className="btn btn-go" to={`/p/${pid}/discovery`}><Icon name="pen" />Read and sign</Link>
                : a.gate === 'stuck'
                ? <button className="btn btn-go" disabled={busy || !answer.trim()} onClick={() => go(() => api.decide(pid, a.id, 'answer', undefined, answer.trim()))}><Icon name="send" />Answer</button>
                : !picks && <button className="btn btn-go" disabled={busy || (remember && !covers.trim())} onClick={approve}><Icon name="check" />Approve</button>}
              <button className="btn btn-no" disabled={busy} onClick={() => setDlg('reject')}><Icon name={back ? 'pen' : 'x'} />{back ? 'Ask for changes' : 'Reject'}</button>
              <button className="btn btn-no" disabled={busy} onClick={() => setDlg('withdraw')} title="Raised by mistake: close it with no other effect"><Icon name="undo" />Withdraw</button>
            </div>
            {canRemember && (
              <div className="remember">
                <label><input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} /> Remember: answer matching gates the same way</label>
                {remember && <input value={covers} onChange={(e) => setCovers(e.target.value)} aria-label="Covers" title="One command or one spec, e.g. risky Bash(npm install*) or spec T-3" />}
              </div>
            )}
          </>
        )}
        {waitingLead && !readOnly && (
          <div className="acts">
            <span className="detail" style={{ margin: 0 }}>The lead agent is deciding.</span>
            <button className="btn btn-no btn-sm" disabled={busy} onClick={() => go(() => api.takeOver(pid, a.id))} title="Take the decision away from the lead agent"><Icon name="user" />Take over</button>
          </div>
        )}
        {sentFor === a && <p className="detail" role="status">Sent.</p>}
        {act.error && <ErrorBox error={act.error} />}
      </div>
      {dlg === 'reject' && back && <ChangesDialog text={back} onCancel={() => setDlg(null)} onOk={(n) => { setDlg(null); go(() => api.decide(pid, a.id, 'reject', n)) }} />}
      {dlg === 'reject' && !back && <NoteDialog title="Reject with a note" text={a.payload?.github_main ? "GitHub's main stays out of the project, and moshpit does not ask again for the same commit. To take it after all, push another commit there or merge it yourself." : 'The agent gets your note and can try again.'} ok="Reject" required onCancel={() => setDlg(null)} onOk={(n) => { setDlg(null); go(() => api.decide(pid, a.id, 'reject', n)) }} />}
      {dlg === 'withdraw' && <NoteDialog title="Withdraw this gate" text="Use this when the gate should never have been raised. Nothing is sent to any agent and there is no replan." ok="Withdraw" onCancel={() => setDlg(null)} onOk={(n) => { setDlg(null); go(() => api.decide(pid, a.id, 'withdraw', n)) }} />}
      {dlg === 'reverse' && <NoteDialog title="Reverse this decision" text={prompt ? 'The text from before comes back, unless somebody changed it again. The next run gets it.' : 'The decision is undone and the approval opens again if it is still possible.'} ok="Reverse" onCancel={() => setDlg(null)} onOk={(n) => { setDlg(null); go(() => api.reverse(pid, a.id, n)) }} />}
    </article>
  )
}

/** A narrow Covers line for this gate: one command (first two words) or one task. Empty when none fits. */
export function suggestCovers(a: Approval): string {
  if (a.gate === 'risky') {
    const m = /Allow (\w+)\((.*)\)/s.exec(a.title || '')
    if (!m || m[1] === 'SandboxNetworkAccess') return ''  // a yes for a host is for one run: nothing to remember
    if (m[1] !== 'Bash') return `risky ${m[1]}(${m[2]})`
    if (/&&|\|\||[;|`]|\$\(|\n/.test(m[2])) return ''  // a chain: no one-command cover fits
    const words = m[2].trim().split(/\s+/)
    if (words.length < 2 || words[1].startsWith('-')) return words.length === 1 ? `risky Bash(${words[0]})` : ''
    return `risky Bash(${words.slice(0, 2).join(' ')}*)`
  }
  const id = a.task_id || a.payload?.item_id
  return id ? `${a.gate} ${id}` : ''
}

/** A proposed prompt text: who proposed it, who will get it, why, and all of the difference. */
function PromptChange({ a, d }: { a: Approval; d: ProjectDetail | null }) {
  const p = a.payload.prompt
  const name = (x: { id: string; stage_name: string }) => `${x.stage_name} (${x.id})`
  const by = d?.agents.find((x) => x.id === a.agent_id)
  const to = (d?.agents ?? []).filter((x) => (p.kind === 'role' ? x.role_id : x.id) === p.id)
  return (
    <div className="promptchange">
      <p className="detail">Proposed by {by ? name(by) : a.agent_id}. Why: {p.reason}</p>
      <p className="detail">{to.length ? `Goes to ${to.map(name).join(', ')}.` : `No agent has the role ${p.id} now.`} An approval counts from the next run. A run that is live now keeps the old text.</p>
      <Diff text={p.diff} />
    </div>
  )
}

const gwt = (s: any) => <>Given {s.given}; when {s.when}; then {s.then}</>

/** A wanted change of scenarios of an earlier item: old and new text, why, and the person's words it rests on. */
function ScenarioChange({ item, changes, reason, source, quote, question, said, source_problem, files, others }: any) {
  // a spec, a recorded note and a planning wish are a person's words, but no answer to a question
  const answered = /^AP-/.test(source || '') || question !== source && /^D-/.test(source || '') || source === 'brief'
  return (
    <div className="stack" style={{ gap: 6, marginBottom: 8, overflowWrap: 'anywhere' }}>
      {(Array.isArray(changes) ? changes : []).map((c: any) => (
        <div key={c.id}>
          <p className="detail"><b>{item} {c.id}</b> {c.old?.title}</p>
          <dl className="gwt">
            <dt>Now</dt><dd>{gwt(c.old || {})}</dd>
            <dt>New</dt><dd>{c.new ? gwt(c.new) : 'Removed'}</dd>
          </dl>
        </div>
      ))}
      <p className="detail">Why: {String(reason || '')}</p>
      {quote && <p className="detail">Quoted words: "{String(quote)}"</p>}
      {said && <p className="detail">{answered ? `${question ? `Asked: ${question}. ` : ''}Answered: ` : `From ${question}: `}{String(said)}</p>}
      {source_problem && <div className="note warn-note">Not checked against a person's words: {String(source_problem)}.</div>}
      {Array.isArray(others) && others.length > 0 && (
        <div className="note warn-note">{item ? 'Also changes tests that no changed scenario names' : 'Tests it changes'}: {others.join('; ')}.</div>
      )}
      {Array.isArray(files) && <p className="detail">Test files: {files.join('; ')}</p>}
    </div>
  )
}

/** A proposed role: who proposed it, why only a person may approve it, and all of the file. */
function RoleChange({ a, d }: { a: Approval; d: ProjectDetail | null }) {
  const p = a.payload.new_role
  const by = d?.agents.find((x) => x.id === a.agent_id)
  const why: string[] = p.why_person
  return (
    <div className="promptchange">
      <p className="detail">Proposed by {by ? `${by.stage_name} (${by.id})` : a.agent_id}. Approve saves .moshpit/roles/{p.id}.md in the project repo.</p>
      {why.length > 0 && <div className="note warn-note" style={{ marginBottom: 8 }}>Only you can approve this: {why.join('; ')}.</div>}
      {p.base && <p className="detail">A run that is live now keeps the old rights until its next session. The settings are written anew, so comments in them are lost.</p>}
      <Diff text={p.diff} />
    </div>
  )
}

/** Changed lines of the project setup, or since the review, as plain text: an agent wrote them. */
function ShownChange({ p, title, diff, cut = [], hidden = [] }: { p: any; title?: string; diff: string; cut?: string[]; hidden?: string[] }) {
  const where = whereToRead(p)
  return (
    <div className="promptchange">
      {title && <p className="detail">{title}</p>}
      <Diff text={String(diff)} />
      {cut.length > 0 && <div className="note warn-note" style={{ marginBottom: 8 }}>Not all changed lines are shown: the change is too long for this card. Not shown in full: {cut.join(', ')}. Read the rest {where}</div>}
      {hidden.length > 0 && <div className="note warn-note" style={{ marginBottom: 8 }}>Some lines are not shown because they can hold a key, a password, a login or a home folder. A line that is not shown can be a command. Files: {hidden.join(', ')}. Read these lines {where}</div>}
    </div>
  )
}

/** The scenarios to approve, in plain Given/When/Then, with any spec criteria they leave out. */
function ScenarioList({ a, pid }: { a: Approval; pid: string }) {
  const p = a.payload || {}
  const sc: any[] = Array.isArray(p.scenarios) ? p.scenarios : []
  const unc: number[] = Array.isArray(p.uncovered) ? p.uncovered : []
  return (
    <div className="stack" style={{ gap: 8, marginBottom: 8 }}>
      {p.no_criteria && <div className="note warn-note">The spec has no acceptance criteria, so the PO agent wrote no scenarios. {String(p.note || '')}</div>}
      {unc.length > 0 && <div className="note warn-note">No scenario covers criteria {unc.join(', ')} of the spec.</div>}
      {sc.map((s) => (
        <details key={s.id} className="scn">
          <summary><b>{s.id}</b> {s.title}{Array.isArray(s.covers) && s.covers.length ? ` (criteria ${s.covers.join(', ')})` : ''}</summary>
          <dl className="gwt"><dt>Given</dt><dd>{s.given}</dd><dt>When</dt><dd>{s.when}</dd><dt>Then</dt><dd>{s.then}</dd></dl>
        </details>
      ))}
      {p.item_id && <Link className="detail" to={`/p/${pid}/outcomes/${encodeURIComponent(String(p.item_id))}`}>Open the outcome page for {String(p.item_id)}</Link>}
      {a.status === 'open' && <p className="detail">Ask for changes to send them back to the PO agent; it revises the same file.</p>}
    </div>
  )
}
