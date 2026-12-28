import { useCallback, useEffect, useState, type FormEvent, type ReactNode } from 'react'
import { api, ApiError, errText, keepPhoneKey, ON_COMPUTER, phoneKey, SIGNED_OUT_EVENT } from './api'
import { Icon, Logo, Sprite } from './lib/avatar'
import { ErrorBox, Loading, Toast, useAction } from './ui'

const LINK = /^#\/phone\/([^/]+)$/  // what the computer's QR code opens
const codeInLink = () => LINK.exec(location.hash)?.[1] ?? null
/** Once signed in the app does this: its router replaces an address it does not know. */
const clearLink = () => { if (codeInLink()) history.replaceState(null, '', '#/') }

/** A name to start from. Browsers no longer tell the model of an Android phone, so this is mostly the kind. */
function kindOfPhone(): string {
  const [, kind] = /(iPhone|iPad|Android)/.exec(navigator.userAgent) ?? []
  return kind === 'Android' ? 'Android phone' : kind ?? 'Phone'
}

/** Stands before the whole app. On the computer it is not there; on a phone the app starts only when it is signed in. */
export default function PhoneDoor({ children }: { children: ReactNode }) {
  return ON_COMPUTER ? <>{children}</> : <Door>{children}</Door>
}

type State = { at: 'asking' | 'in' } | { at: 'code'; code: string } | { at: 'out'; why?: string } | { at: 'failed'; error: unknown }

function Door({ children }: { children: ReactNode }) {
  const [state, setState] = useState<State>({ at: 'asking' })
  const [fresh, setFresh] = useState(false)

  const ask = useCallback(() => {
    const signIn = () => { const code = codeInLink(); setState(code ? { at: 'code', code } : { at: 'out' }) }
    setState({ at: 'asking' })
    if (!phoneKey()) return signIn()  // the cookie alone cannot write
    api.thisPhone()
      .then(() => setState({ at: 'in' }))
      .catch((e) => (e instanceof ApiError && e.status === 401 ? signIn() : setState({ at: 'failed', error: e })))
  }, [])
  useEffect(ask, [ask])
  useEffect(() => { // the link of a new code can open in the page that is already there
    const onHash = () => { if (codeInLink()) ask() }
    window.addEventListener('hashchange', onHash)
    return () => window.removeEventListener('hashchange', onHash)
  }, [ask])
  useEffect(() => {
    if (state.at !== 'in') return
    const out = () => { keepPhoneKey(null); setState({ at: 'out' }) }
    window.addEventListener(SIGNED_OUT_EVENT, out)
    return () => window.removeEventListener(SIGNED_OUT_EVENT, out)
  }, [state.at])
  const seen = useCallback(() => setFresh(false), [])

  if (state.at === 'in') return <>{children}{fresh && <Toast text="This phone is signed in." onDone={seen} />}</>
  return (
    <>
      <Sprite />
      <main className="signin">
        <Logo width={210} />
        {state.at === 'asking' && <Loading />}
        {state.at === 'failed' && <ErrorBox error={state.error} action={<button className="btn btn-line" onClick={ask}>Try again</button>} />}
        {state.at === 'out' && <SignedOut why={state.why} />}
        {state.at === 'code' && <SignIn code={state.code}
          onIn={() => { setFresh(true); setState({ at: 'in' }) }}
          onRefused={(why) => { clearLink(); setState({ at: 'out', why }) }} />}
      </main>
    </>
  )
}

function SignIn({ code, onIn, onRefused }: { code: string; onIn: () => void; onRefused: (why: string) => void }) {
  const [name, setName] = useState(kindOfPhone)
  const act = useAction()
  const go = (e: FormEvent) => {
    e.preventDefault()
    void act.run(async () => {
      try {
        keepPhoneKey((await api.signInPhone(code, name)).key)
      } catch (err) {
        if (err instanceof ApiError && err.code === 'PHONE_CODE_REFUSED') return onRefused(err.message)
        throw err
      }
      onIn()
    })
  }
  return (
    <form onSubmit={go}>
      <h1>Sign in this phone</h1>
      <p>After this, moshpit works here as it does on your computer: approve, answer, chat and stop.</p>
      <div className="field">
        <label htmlFor="phone-name">Name of this phone</label>
        <input id="phone-name" type="text" maxLength={40} autoComplete="off" value={name} onChange={(e) => setName(e.target.value)} />
        <span className="help">Shown on your computer, so that you know which one to end.</span>
      </div>
      {act.error && <ErrorBox error={act.error} />}
      <button className="btn btn-go btn-big" disabled={act.busy || !name.trim()}><Icon name="phone" />Sign in this phone</button>
      <div className="note"><b>Only on a network you trust.</b> The connection is not encrypted.</div>
      <p className="small">Stays signed in for up to 90 days, and ends after 30 days without use. You can also end it on your computer, under Phones.</p>
    </form>
  )
}

function SignedOut({ why }: { why?: string }) {
  return (
    <>
      <h1>This phone is not signed in</h1>
      {why && <ErrorBox error={why} />}
      <p>On the computer that runs moshpit:</p>
      <ol>
        <li>Open moshpit and choose <b>Phones</b>.</li>
        <li>Press <b>New code</b>.</li>
        <li>Point this phone's camera at it.</li>
      </ol>
    </>
  )
}

/** On a phone, in place of the link to the Phones page. */
export function SignOut({ onError }: { onError: (text: string) => void }) {
  const [busy, setBusy] = useState(false)
  const go = async () => {
    setBusy(true)
    try { await api.signOutPhone(); window.dispatchEvent(new Event(SIGNED_OUT_EVENT)) } catch (e) { onError(errText(e)) }
    setBusy(false)
  }
  return <button className="btn btn-line btn-sm" disabled={busy} onClick={go}><Icon name="phone" />Sign out this phone</button>
}
