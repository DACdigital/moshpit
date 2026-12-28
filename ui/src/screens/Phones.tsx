import { useEffect, useRef, useState } from 'react'
import { api, type Phone, type PhoneCode, type Phones as List } from '../api'
import { useAsync, useInterval } from '../hooks'
import { Icon } from '../lib/avatar'
import { ErrorBox, Guard, PageHead, Time, Toast, useAction } from '../ui'
import { copy } from './Discovery'

const stamp = (seconds: number) => new Date(seconds * 1000).toISOString()

/** On the computer: a code for a new phone, and the phones that are signed in. */
export default function Phones() {
  const q = useAsync(api.phones, [])
  const act = useAction()
  const [code, setCode] = useState<PhoneCode | null>(null)
  const [left, setLeft] = useState(0)
  const [said, setSaid] = useState<string | null>(null)
  const known = useRef<string[]>([])  // the phones there were when the code was made: a new one has used it
  const items = q.data?.items

  useInterval(() => { if (code) q.reload() }, 2000)
  useInterval(() => { if (code) setLeft(Math.max(0, code.ends_at - Math.floor(Date.now() / 1000))) }, 500)
  useEffect(() => {
    const now = code && items?.find((p) => !known.current.includes(p.id))
    if (now) { setCode(null); setSaid(`${now.name} is signed in.`) }
  }, [items, code])

  const newCode = () => act.run(async () => {
    known.current = (await api.phones()).items.map((p) => p.id)
    const made = await api.newPhoneCode()
    setLeft(made.ends_at - Math.floor(Date.now() / 1000))
    setCode(made)
  })
  const end = (ending: () => Promise<List>) => act.run(async () => { await ending(); q.reload() })

  return (
    <div className="phones">
      <PageHead title="Phones" sub="Use moshpit on your phone" />
      <Guard loading={q.loading} error={q.error} what="the phones">
        {q.data?.address ? (
          <section className="card hi qrbox" aria-label="Sign in a phone">
            {code && left > 0 ? <img className="qr" src={code.qr} alt="QR code of the link" /> : <div className="qr none"><Icon name="phone" /></div>}
            <div className="stack">
              <h3>Sign in a phone</h3>
              <ol>
                <li>Connect the phone to the same Wi-Fi as this computer.</li>
                {!code && <li>Press <b>New code</b>.</li>}
                <li>Point its camera at the code and open the link.</li>
                <li>Tap <b>Sign in this phone</b>.</li>
              </ol>
              {code && left > 0 && (
                <div className="linkrow">
                  <code aria-label="Link for the phone">{code.link}</code>
                  <button className="btn btn-line" onClick={() => act.run(async () => { await copy(code.link); setSaid('Link copied.') })}>Copy link</button>
                </div>
              )}
              <div className="row wrap">
                {code && (left > 0
                  ? <span className="chip gold"><Icon name="clock" />Works once, {Math.floor(left / 60)}:{String(left % 60).padStart(2, '0')} left</span>
                  : <span className="chip">This code is over</span>)}
                <button className={`btn btn-sm ${code ? 'btn-line' : 'btn-go'}`} disabled={act.busy} onClick={newCode}><Icon name="refresh" />New code</button>
              </div>
              <div className="muted">From a terminal: <code>moshpit phone</code></div>
              <div className="muted">If the phone cannot open the link, the firewall of this computer may block port {new URL(q.data.address).port || 80}.</div>
            </div>
          </section>
        ) : (
          <section className="card" aria-label="Sign in a phone">Phones cannot connect now. Stop moshpit and start it with <code>moshpit serve --phone</code>.</section>
        )}
        {act.error && <ErrorBox error={act.error} />}
        <div className="note"><b>Only on a network you trust.</b> The connection is not encrypted. Someone who can read the traffic of your Wi-Fi could use moshpit as you, until you end that phone here.</div>
        <h2 className="sec">Signed-in phones <small>{items?.length}</small></h2>
        {items?.length ? (
          <>
            <ul className="card phone-list">{items.map((p) => <Row key={p.id} phone={p} busy={act.busy} onEnd={() => end(() => api.endPhone(p.id))} />)}</ul>
            <div className="row end-all"><button className="btn btn-line btn-sm" disabled={act.busy} onClick={() => end(api.endAllPhones)}>End all phones</button></div>
          </>
        ) : <div className="card">No phone is signed in.</div>}
      </Guard>
      {said && <Toast text={said} onDone={() => setSaid(null)} />}
    </div>
  )
}

function Row({ phone, busy, onEnd }: { phone: Phone; busy: boolean; onEnd: () => void }) {
  return (
    <li>
      <Icon name="phone" />
      <div className="who">
        <div className="n">{phone.name}</div>
        <div className="muted">Signed in <Time ts={stamp(phone.signed_in_at)} />. Last used <Time ts={stamp(phone.last_used_at)} />. Ends by itself on <Time ts={stamp(phone.ends_at)} />.</div>
      </div>
      <button className="btn btn-line btn-sm" disabled={busy} onClick={onEnd} aria-label={`End ${phone.name}`}>End</button>
    </li>
  )
}
