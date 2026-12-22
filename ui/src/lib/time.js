const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
const two = (n) => String(n).padStart(2, '0')

/** "19 Dec 22:41" in the browser's local time. A year other than the current one follows the month:
 *  "19 Dec 2025 22:41". Fixed English month names and 24-hour time, so the text does not depend on the
 *  browser's locale. Empty input gives ''; text that is not a date is returned as it is. */
export function formatStamp(ts, now = Date.now()) {
  if (!ts) return ''
  const d = new Date(ts)
  if (Number.isNaN(d.getTime())) return String(ts)
  const year = d.getFullYear() === new Date(now).getFullYear() ? '' : `${d.getFullYear()} `
  return `${d.getDate()} ${MONTHS[d.getMonth()]} ${year}${two(d.getHours())}:${two(d.getMinutes())}`
}
