import { useLayoutEffect, useRef, type RefObject } from 'react'

const NEAR = 48 // px from the bottom that still counts as "at the bottom"
const FIELD = 'input, textarea, select, [contenteditable=""], [contenteditable="true"]'

/** Keep a scrolling log at its bottom when `deps` change, but only if the reader was near the bottom
 *  and no text field on the screen has focus. The position is measured while rendering, so it is the
 *  one the reader saw, before the new content is in the page.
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
  useLayoutEffect(() => {
    const el = log.current
    if (!el) return
    if (armedAt.current !== null && own > armedAt.current) {
      armedAt.current = null
      el.scrollTop = el.scrollHeight
      return
    }
    if (!wasNear.current) return
    const active = document.activeElement
    const screen = el.closest('main') ?? document.body
    if (active && active !== document.body && screen.contains(active) && active.matches(FIELD)) return
    el.scrollTop = el.scrollHeight
  }, deps)
  return { armJump: (count: number) => { armedAt.current = count }, cancelJump: () => { armedAt.current = null } }
}
