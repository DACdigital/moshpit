import type { Approval, ProjectDetail } from '../api'

const KEPT = 'Your answer is kept as a decision for later work.'

/** What happens to the work while a question waits for a person, or null when a person does not hold it up.
 *  Each line says what the server does: see `ask_po`, `ask_batch`, `ask` and `_gate_request` in runs/manager.py. */
export function waitLine(a: Approval, d: ProjectDetail | null): string | null {
  const p = a.payload || {}
  const asks = a.gate === 'question' || (a.gate === 'stuck' && (!!p.question || (Array.isArray(p.questions) && p.questions.length > 0)))
  if (!asks || a.status !== 'open' || a.mode !== 'human') return null
  const role = d?.agents.find((x) => x.id === a.agent_id)?.role_id
  if (a.asker_gone) {
    // a PO question and a numbered one reach the next planner, a plain moshpit_ask does not (flow/service.py)
    return role === 'planner' && (a.gate === 'question' || p.number)
      ? "The planner's run has ended. A different answer starts it again."
      : `The run that asked has ended. ${KEPT}`
  }
  const suggestion = a.gate === 'question' ? p.recommendation : p.number ? p.suggested_answer : undefined
  if (a.gate === 'question' ? !p.blocking : !!p.number) {
    return suggestion ? `Work goes on with the suggestion. ${KEPT}` : `Work goes on without waiting. ${KEPT}`
  }
  if (a.gate === 'question') {
    if (a.task_id) return 'The task waits for your answer.'
    if ((role === 'analyst' || role === 'architect') && d?.current_phase === 'discovery') return 'Discovery waits for your answer.'
    if (role === 'designer' || (role === 'architect' && d?.current_phase === 'design')) return 'Design waits for your answer.'
    return 'The agent waits for your answer.'
  }
  // RunManager.ask_wait_s: after it the agent is told to go on, and the answer comes as a message
  return p.question ? 'The agent waits 4 minutes for your answer, then it may go on with other work.' : 'The agent waits for your answer.'
}
