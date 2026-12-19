import { useLayoutEffect, useRef, type RefObject } from 'react'

const NEAR = 48 // px from the bottom that still counts as "at the bottom"
const FIELD = 'input, textarea, select, [contenteditable=""], [contenteditable="true"]'

/** Keep a scrolling log at its bottom when `deps` change, but only if the reader was near the bottom
 *  and no text field on the screen has focus. The position is measured while rendering, so it is the
 *  one the reader saw, before the new content is in the page. */
export function useStickToBottom(log: RefObject<HTMLElement | null>, deps: unknown[]) {
  const el = log.current
  const wasNear = useRef(true)
  wasNear.current = !el || el.scrollHeight - el.clientHeight - el.scrollTop <= NEAR
  useLayoutEffect(() => {
    const el = log.current
    if (!el || !wasNear.current) return
    const active = document.activeElement
    const screen = el.closest('main') ?? document.body
    if (active && active !== document.body && screen.contains(active) && active.matches(FIELD)) return
    el.scrollTop = el.scrollHeight
  }, deps)
}
