import { useLayoutEffect, useRef, type RefObject } from 'react'

const NEAR = 48 // px from the bottom that still counts as "at the bottom"
const FIELD = 'input, textarea, select, [contenteditable=""], [contenteditable="true"]'

/** Keep a scrolling log at its bottom when `deps` change, but only if the reader was near the bottom
 *  and no text field on the screen has focus. The position is measured while rendering, so it is the
 *  one the reader saw, before the new content is in the page.
 *  `jumpNext()` makes the next change scroll to the bottom whatever the position and the focus: call it
 *  when the reader's own message was sent, so they see it. It works once. */
export function useStickToBottom(log: RefObject<HTMLElement | null>, deps: unknown[]) {
  // Read the position here, while rendering: the DOM still shows the old content, so the gap is what the
  // reader saw. In the effect it is too late (the new content is in), and a stored scroll flag can be stale
  // when the reader scrolls in the same frame as a follow (no scroll event fires then).
  const el = log.current
  const wasNear = useRef(true)
  wasNear.current = !el || el.scrollHeight - el.clientHeight - el.scrollTop <= NEAR
  const jump = useRef(false)
  useLayoutEffect(() => {
    const el = log.current
    if (!el) return
    if (jump.current) {
      jump.current = false
      el.scrollTop = el.scrollHeight
      return
    }
    if (!wasNear.current) return
    const active = document.activeElement
    const screen = el.closest('main') ?? document.body
    if (active && active !== document.body && screen.contains(active) && active.matches(FIELD)) return
    el.scrollTop = el.scrollHeight
  }, deps)
  return { jumpNext: () => { jump.current = true } }
}
