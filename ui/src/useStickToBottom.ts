import { useLayoutEffect, useRef, type RefObject } from 'react'

const NEAR = 48 // px from the bottom that still counts as "at the bottom"
const FIELD = 'input, textarea, select, [contenteditable=""], [contenteditable="true"]'

/** Keep a scrolling log at its bottom when `deps` change, but only if the reader was near the bottom
 *  and no text field on the screen has focus. The position is measured while rendering, so it is the
 *  one the reader saw, before the new content is in the page. A log that appears without a `deps`
 *  change also scrolls: the screen can gate it until a second request resolves, and appearing is
 *  something `deps` cannot see.
 *  `own` is the number of the reader's own messages in the log (put it in `deps` too).
 *  `armJump(own)` is called before a message is sent, with the current count: when `own` then grows past it,
 *  whichever render shows the message, the log scrolls to the bottom once, whatever the position and the focus,
 *  so the reader sees what they sent. No other change uses the jump. `cancelJump()` disarms it (the send failed). */
export function useStickToBottom(log: RefObject<HTMLElement | null>, deps: unknown[], own: number) {
  // Read the position here, while rendering: the DOM still shows the old content, so the gap is what the
  // reader saw. In the effect it is too late (the new content is in), and a stored scroll flag can be stale
  // when the reader scrolls in the same frame as a follow (no scroll event fires then).
  const el = log.current
  const wasNear = useRef(true)
  wasNear.current = !el || el.scrollHeight - el.clientHeight - el.scrollTop <= NEAR
  const armedAt = useRef<number | null>(null)
  // Scroll unless the reader scrolled away or a text field on the screen has focus.
  const follow = (el: HTMLElement) => {
    if (!wasNear.current) return
    const active = document.activeElement
    const screen = el.closest('main') ?? document.body
    if (active && active !== document.body && screen.contains(active) && active.matches(FIELD)) return
    el.scrollTop = el.scrollHeight
  }
  useLayoutEffect(() => {
    const el = log.current
    if (!el) return
    if (armedAt.current !== null && own > armedAt.current) {
      armedAt.current = null
      el.scrollTop = el.scrollHeight
      return
    }
    follow(el)
  }, deps)
  // The log can appear in a commit whose `deps` did not change: Discovery gates the chat until its document
  // resolves, and the messages can be stored before that — the effect above ran with no element and returned.
  // When the gate opens, the watched values are the same as before, so nothing runs it again and the chat stays
  // at the top (the first position change, the role tags arriving, then measures the reader at the top and keeps
  // it there). Appearing is invisible to `deps`, so this runs after every commit and acts only when the element
  // itself is new. Same guards as above: a reader who scrolled away or is typing is not moved.
  const seen = useRef<HTMLElement | null>(null)
  const sized = useRef<ResizeObserver | null>(null)
  useLayoutEffect(() => {
    const el = log.current
    if (!el || el === seen.current) return
    seen.current = el
    follow(el)
    // The log's own height follows the top bar's. A reader who was at the bottom before it shrank stays there, also
    // while writing: the box does not move, and without this the newest lines slide out of sight above it.
    let height = el.clientHeight
    sized.current?.disconnect()
    sized.current = new ResizeObserver(() => {
      const before = height
      height = el.clientHeight
      if (height === before) return
      if (el.scrollHeight - before - el.scrollTop <= NEAR) el.scrollTop = el.scrollHeight
    })
    sized.current.observe(el)
  })
  useLayoutEffect(() => () => { sized.current?.disconnect(); seen.current = null }, [])
  return { armJump: (count: number) => { armedAt.current = count }, cancelJump: () => { armedAt.current = null } }
}
