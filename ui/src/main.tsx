import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { HashRouter, Navigate, Route, Routes } from 'react-router-dom'
import Shell from './Shell'
import { StoreProvider } from './store'
import PhoneDoor from './PhoneDoor'
import Home from './screens/Home'
import Wizard from './screens/Wizard'
import ProjectHome from './screens/ProjectHome'
import Approvals from './screens/Approvals'
import SpecReview from './screens/SpecReview'
import Outcomes from './screens/Outcomes'
import OrderView from './screens/OrderView'
import Round from './screens/Round'
import Roadmap from './screens/Roadmap'
import Inbox from './screens/Inbox'
import Questions from './screens/Questions'
import Chat from './screens/Chat'
import Discovery from './screens/Discovery'
import DesignReview from './screens/DesignReview'
import Runs, { RunView } from './screens/Runs'
import Gates from './screens/Gates'
import Audit from './screens/Audit'
import Crew from './screens/Crew'
import Compare from './screens/Compare'
import Time from './screens/Time'
import Notes from './screens/Notes'
import Reviews from './screens/Reviews'
import Phones from './screens/Phones'
import Attached from './screens/Attached'
import Built from './screens/Built'
import WhereNext from './screens/WhereNext'
import './base.css'
import './app.css'

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <PhoneDoor><StoreProvider>
      <HashRouter>
        <Routes>
          <Route element={<Shell />}>
            <Route path="/" element={<Home />} />
            <Route path="/new" element={<Wizard />} />
            <Route path="/attach/:aid" element={<Attached />} />
            <Route path="/attach/:aid/built" element={<Built />} />
            <Route path="/phones" element={<Phones />} />
            <Route path="/notes" element={<Notes />} />
            <Route path="/p/:pid/notes" element={<Notes />} />
            <Route path="/p/:pid" element={<ProjectHome />} />
            <Route path="/p/:pid/approvals" element={<Approvals />} />
            <Route path="/p/:pid/spec-review" element={<SpecReview />} />
            <Route path="/p/:pid/roadmap" element={<Roadmap />} />
            <Route path="/p/:pid/where-next" element={<WhereNext />} />
            <Route path="/p/:pid/round" element={<Round />} />
            <Route path="/p/:pid/roadmap/order" element={<OrderView />} />
            <Route path="/p/:pid/outcomes" element={<Outcomes />} />
            <Route path="/p/:pid/outcomes/:item" element={<Outcomes />} />
            <Route path="/p/:pid/inbox" element={<Inbox />} />
            <Route path="/p/:pid/questions" element={<Questions />} />
            <Route path="/p/:pid/chat" element={<Chat />} />
            <Route path="/p/:pid/discovery" element={<Discovery />} />
            <Route path="/p/:pid/design" element={<DesignReview />} />
            <Route path="/p/:pid/crew" element={<Crew />} />
            <Route path="/p/:pid/compare" element={<Compare />} />
            <Route path="/p/:pid/time" element={<Time />} />
            <Route path="/p/:pid/reviews" element={<Reviews />} />
            <Route path="/p/:pid/reviews/:rv" element={<Reviews />} />
            <Route path="/p/:pid/runs" element={<Runs />} />
            <Route path="/p/:pid/runs/:rid" element={<RunView />} />
            <Route path="/p/:pid/gates" element={<Gates />} />
            <Route path="/p/:pid/audit" element={<Audit />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Route>
        </Routes>
      </HashRouter>
    </StoreProvider></PhoneDoor>
  </StrictMode>,
)
