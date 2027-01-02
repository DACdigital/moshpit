import type { Approval } from '../api'
import { sendsBack } from './sendBack'

/** The mark on the option the agent or the lead suggests. */
const MARK = ' (recommended)'

type Fields = Record<string, unknown>

const text = (v: unknown) => (v === undefined || v === null ? '' : String(v))
const list = (v: unknown) => (Array.isArray(v) ? v.map(text) : [])

/** One option and what answering it does. */
export type Option = { option: string; effect: string }

/** What a person reads on a question card.
 *
 *  `plain` is the version written for the person who has not read the code: its question, why it is theirs, its
 *  options, one effect per option and the recommendation. It is stored when the lead escalates a question
 *  (`payload.plain`). An ask that goes straight to a person carries `why` and `option_effects` at the top level of
 *  the payload instead, so with no `plain` the card reads the agent's own fields. Either way the agent's own text
 *  stays behind the one closed line of `AgentWords`. */
export function reading(a: Approval) {
  const p: Fields = a.payload || {}
  const plain = p.plain && typeof p.plain === 'object' ? (p.plain as Fields) : null
  const src: Fields = plain ?? p
  const options = list(src.options)
  const effects = list(src.option_effects)
  const items: Option[] = options
    .map((option, i) => ({ option, effect: effects[i] ?? '' }))
    .filter((x) => x.option || x.effect)
  return {
    plain: Boolean(plain),
    question: text(src.question),
    why: text(src.why),
    items,
    rec: text(plain ? plain.recommendation : p.recommendation ?? p.suggested_answer),
    asProposed: text(plain?.as_proposed),  // a spec approval: the option that approves
  }
}

/** The agent's own words behind one closed line: the question it wrote, its context, its options and its
 *  suggestion. Nothing of it is outside the line, in a heading or in an aria-label. */
export function AgentWords({ a }: { a: Approval }) {
  const p: Fields = a.payload || {}
  const question = text(p.question)
  const context = text(p.context)
  const opts = list(p.options).filter(Boolean)
  const rec = text(p.recommendation ?? p.suggested_answer)
  if (!question && !context && !opts.length && !rec) return null
  return (
    <details className="qfold">
      <summary>What the agent wrote</summary>
      {question && <p className="detail">{question}</p>}
      {context && <p className="detail">{context}</p>}
      {opts.length > 0 && <ul className="detail qagent">{opts.map((o, i) => <li key={i}>{o}</li>)}</ul>}
      {rec && <p className="detail">Agent suggests: {rec}</p>}
    </details>
  )
}

/** Every option as a button, with what answering it does under the button and the suggested one marked. A click
 *  puts the option text in the answer box, as before. */
export function Options({ a, answer, onPick }: { a: Approval; answer: string; onPick: (option: string) => void }) {
  const { items, rec } = reading(a)
  return (
    <div className="qopts">
      {items.map(({ option, effect }, i) => (
        <div className="qopt" key={i}>
          <button type="button" className={`btn btn-sm qopt-btn ${answer === option ? 'btn-go' : 'btn-no'}`}
                  aria-pressed={answer === option} onClick={() => onPick(option)}>
            {option}{rec && option === rec ? MARK : ''}
          </button>
          {effect && <p className="detail qeff">{effect}</p>}
        </div>
      ))}
    </div>
  )
}

/** The options of an approval the lead passed on, each with what happens and the suggested one marked. With `pick`
 *  they are the buttons that decide, and each says before the click what it does. */
export function Choices({ a, autonomy, busy, pick }: { a: Approval; autonomy?: string; busy?: boolean; pick?: (option: string, approves: boolean) => void }) {
  const { items, rec, asProposed } = reading(a)
  const back = sendsBack(a, autonomy)
  return (
    <div className="qopts">
      {items.map(({ option, effect }, i) => {
        const approves = option === asProposed
        const label = `${option}${rec && option === rec ? MARK : ''}`
        return (
          <div className="qopt" key={i}>
            {pick
              ? <button type="button" className={`btn btn-sm qopt-btn ${approves ? 'btn-go' : 'btn-no'}`} disabled={busy}
                        onClick={() => pick(option, approves)}>{label}</button>
              : <p className="detail qname">{label}</p>}
            {effect && <p className="detail qeff">{effect}</p>}
            {pick && <p className="detail qeff">{approves ? 'This approves it as it stands.' : `This asks for changes. ${back}`}</p>}
          </div>
        )
      })}
    </div>
  )
}
