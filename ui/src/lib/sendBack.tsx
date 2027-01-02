import type { Approval } from '../api'
import { NoteDialog } from '../ui'

/** Who changes the work when a person does not approve it, for the approvals where the answer is sent back, changed
 *  and approved again. null: a rejection ends it. */
function changer(a: Approval): [string, string] | null {
  const p = a.payload || {}
  if (a.gate === 'spec') return p.kind === 'scenarios' ? ['The PO agent changes the scenarios', 'asks'] : ['The planner changes the plan', 'asks']
  if (a.gate === 'merge' && a.task_id && !p.github_main) return ['The builder changes the code', 'asks']
  if (a.gate === 'phase' && p.phase_id === 'discovery') return ['The analyst and the architect change the documents', 'ask']
  if (a.gate === 'proposal' && p.milestone_round) return ['The analyst changes the proposal', 'asks']
  return null
}

/** The sentence a person reads before they ask for changes, or '' where a rejection ends it. Only a supervised
 *  project is sure to ask the person again: in an autonomous one the lead may decide the new version. */
export function sendsBack(a: Approval, autonomy?: string): string {
  const found = changer(a)
  if (!found) return ''
  const [who, asks] = found
  return autonomy === 'supervised' && a.configured_mode !== 'lead'
    ? `${who} and ${asks} you again.`
    : `${who}. The new version needs approval again, and the lead agent may give it.`
}

export function ChangesDialog({ text, onOk, onCancel }: { text: string; onOk: (note: string) => void; onCancel: () => void }) {
  return <NoteDialog title="What should change?" text={text} ok="Send" required onCancel={onCancel} onOk={onOk} />
}
