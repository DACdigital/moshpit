import { useState } from 'react'
import { Link, Navigate } from 'react-router-dom'
import { api } from '../api'
import { useAsync, useCardFonts } from '../hooks'
import { useProject } from '../Shell'
import { useStore } from '../store'
import { Empty, Guard, PageHead, Stale } from '../ui'
import { PassCard } from './Pass'
import { isOpenQuestion } from './Questions'

export default function Approvals() {
  const { pid, detail, detailError, tick } = useProject()
  const { overviewLoading } = useStore()
  const fonts = useCardFonts()
  const [anyway, setAnyway] = useState<string>()  // the project whose cards the person asked for at once
  const q = useAsync(() => api.approvals(pid!, undefined, false), [pid], tick)
  if (!pid) return <Navigate to="/" replace />
  // The header and the card change height with these two answers and with the card's web fonts: a button shown before them
  // would move under a click.
  const frameLate = anyway !== pid && (!fonts || (!detail && !detailError) || overviewLoading)
  const items = q.data?.items ?? []
  const open = items.filter((a) => a.status === 'open')
  const asks = open.filter(isOpenQuestion)  // answered in one list, on the Open questions screen
  const unmerged = items.filter((a) => a.merge_retry)  // approved, but the merge still waits for the person
  const mine = [...unmerged, ...open.filter((a) => a.mode === 'human' && !isOpenQuestion(a))]
  const lead = open.filter((a) => a.mode !== 'human')
  const decided = items.filter((a) => a.status !== 'open' && !a.merge_retry)
  const specs = mine.filter((a) => a.gate === 'spec').length
  return (
    <>
      <PageHead title="Approvals" sub="Backstage passes"><span className="plain">Approval = backstage pass</span></PageHead>
      {frameLate && <p><button className="btn btn-line" onClick={() => setAnyway(pid)}>Show approvals now</button></p>}
      {/* A failed reload keeps the list: the error shows above, not instead of. */}
      <Guard loading={q.loading || frameLate} error={q.data ? null : q.error} what="approvals">
        {q.data && q.error ? <Stale error={q.error} what="approvals" retry={q.reload} /> : null}
        <h2 className="sec">Waiting for you <small>{mine.length}</small></h2>
        {asks.length > 0 && <p className="note"><Link to={`/p/${pid}/questions`}>{asks.length} agent {asks.length === 1 ? 'question waits' : 'questions wait'} for your answer in Open questions</Link></p>}
        {specs > 1 && <p><Link className="btn btn-line btn-sm" to={`/p/${pid}/spec-review`}>Review {specs} specs in one view, with what changed</Link></p>}
        {mine.length === 0
          ? asks.length > 0 ? null : <Empty icon="ticket" title="No passes waiting">When an agent needs a yes, a question answered or a risky action allowed, a pass lands here. Start Discovery or send work to the crew and they will show up.</Empty>
          : <div className="stack">{mine.map((a) => <PassCard key={a.id} a={a} d={detail} pid={pid} onDone={q.reload} />)}</div>}
        <h2 className="sec">Waiting for the lead <small>{lead.length}</small></h2>
        {lead.length === 0
          ? <div className="note">Nothing is with the lead agent. In Let it rip mode (autonomous) the lead decides most passes and they wait here until it does. You can take one over.</div>
          : <div className="stack">{lead.map((a) => <PassCard key={a.id} a={a} d={detail} pid={pid} onDone={q.reload} />)}</div>}
        <h2 className="sec">Decided <small>{decided.length}</small></h2>
        {decided.length === 0
          ? <div className="note">Decided passes appear here with who decided and why.</div>
          : <div className="stack">{decided.map((a) => <PassCard key={a.id} a={a} d={detail} pid={pid} onDone={q.reload} />)}</div>}
      </Guard>
    </>
  )
}
