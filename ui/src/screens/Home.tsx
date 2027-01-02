import { Link, useNavigate } from 'react-router-dom'
import { Icon } from '../lib/avatar'
import { splitText } from '../lib/limits'
import { useStore } from '../store'
import { Bar, Empty, ErrorBox, Loading, PageHead, PhaseBar, screenPath } from '../ui'
import { agentWords, waitingWords } from '../lib/counts'

export default function Home() {
  const { overview, overviewError, overviewLoading, fallback } = useStore()
  const nav = useNavigate()
  const list = overview?.projects ?? []
  const notStarted = overview?.not_started ?? []
  return (
    <>
      <PageHead title="All projects" sub="The whole tour at a glance">
        <Link to="/new" className="btn btn-go"><Icon name="plus" />New project</Link>
      </PageHead>
      {overviewError && <ErrorBox error={overviewError} what="Could not load projects." />}
      {overview?.settings_problem && <div className="errbox" role="alert" style={{ marginBottom: 14 }}><Icon name="alert" /><div>{overview.settings_problem}</div></div>}
      {overviewLoading && !overview && <Loading />}
      {fallback && <div className="note" style={{ marginBottom: 14 }}>The backend has no overview endpoint yet, so progress and next actions are simplified.</div>}
      {overview && list.length === 0 && notStarted.length === 0 && (
        <Empty icon="disc" title="No tour dates yet"
          action={<Link to="/new" className="btn btn-go btn-big"><Icon name="plus" />Start a new project</Link>}>
          Every project you create shows up here as a card with its phase, progress, waiting approvals and the one thing to do next. The wizard takes three steps.
        </Empty>
      )}
      <div className="grid cards">
        {list.map((p) => {
          // before the signature the project takes no write, so its card offers none: it opens the reading's page
          if (p.unsigned) return <FolderCard key={p.id} aid={p.unsigned} name={p.name} state="Not signed yet" />
          const pct = p.progress.total ? Math.round((p.progress.done / p.progress.total) * 100) : 0
          const split = splitText(overview?.queue?.split, p.id)  // only while two or more projects are busy
          return (
            <article key={p.id} className="card pcard">
              <div className="row">
                <h3><Link to={`/p/${p.id}`}>{p.name}</Link></h3>
                <span className="grow" />
                <span className="chip" title={p.autonomy === 'autonomous' ? 'Let it rip: autonomous' : 'Crowd control: supervised'}>
                  <Icon name={p.autonomy === 'autonomous' ? 'flame' : 'lock'} />{p.autonomy === 'autonomous' ? 'Let it rip' : 'Crowd control'}
                </span>
              </div>
              {p.stopped && <div className="note" role="note"><Icon name="power" /> {p.stopped}</div>}
              <PhaseBar phases={p.phases} small />
              <div>
                <div className="row" style={{ marginBottom: 4 }}>
                  <span className="plain">Progress</span><span className="grow" />
                  <span className="plain" style={{ color: 'var(--text)' }}>{p.progress.total ? `${p.progress.done} of ${p.progress.total}` : 'not started'}{p.progress.total ? ` (${pct}%)` : ''}</span>
                </div>
                <Bar value={p.progress.done} total={p.progress.total} />
                {p.progress.label && <div className="muted" style={{ fontSize: 12.5, marginTop: 4 }}>{p.progress.label}</div>}
              </div>
              <div className="stats">
                <span title="Approvals: passes. Questions: Open questions and the PO inbox. Proposals: the PO inbox."><Icon name="ticket" className="" /> <b>{waitingWords(p)}</b></span>
                <span title="Agents now. Idle: never ran, or its run waits for a message."><Icon name="zap" /> <b>{agentWords([p])}</b> · {p.agents_total} agents</span>
                {split && <span title="Your share of the agent slots while other projects are busy too">{split}</span>}
              </div>
              <div className="next">
                <span className="plain">{p.next.on_break ? 'On a break' : p.waiting_on === 'agents' ? 'The band is playing' : 'Your move'}</span>
                <span className="t">{p.next.title}</span>
                <div>
                  <button className="btn btn-go" onClick={() => nav(screenPath(p.id, p.next.screen ?? 'home'))}>{p.next.primary ?? 'Open'}</button>
                </div>
              </div>
            </article>
          )
        })}
        {notStarted.map((f) => <FolderCard key={f.id} aid={f.id} name={f.name} state="Not started yet" />)}
      </div>
    </>
  )
}

// An attached folder that is not a working project yet: its name opens the folder's page.
function FolderCard({ aid, name, state }: { aid: string; name: string; state: string }) {
  return (
    <article className="card fcard">
      <div className="row">
        <h3><Link to={`/attach/${aid}`}>{name}</Link></h3>
        <span className="grow" />
        <span className="chip">{state}</span>
      </div>
    </article>
  )
}
