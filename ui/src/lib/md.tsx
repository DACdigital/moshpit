import type { ReactNode } from 'react'

// A small markdown renderer for agent text: headings, lists, paragraphs, **bold**, *italic* and `code`.
// It builds React elements and never inserts HTML, so agent text cannot inject markup.

function inline(text: string, key: string): ReactNode[] {
  const out: ReactNode[] = []
  const re = /(\*\*[^*]+\*\*|`[^`]+`|\*[^*\s][^*]*\*)/g
  let last = 0, m: RegExpExecArray | null, i = 0
  while ((m = re.exec(text))) {
    if (m.index > last) out.push(text.slice(last, m.index))
    const t = m[0]
    if (t.startsWith('**')) out.push(<b key={`${key}-${i++}`}>{t.slice(2, -2)}</b>)
    else if (t.startsWith('`')) out.push(<code key={`${key}-${i++}`}>{t.slice(1, -1)}</code>)
    else out.push(<i key={`${key}-${i++}`}>{t.slice(1, -1)}</i>)
    last = m.index + t.length
  }
  if (last < text.length) out.push(text.slice(last))
  return out
}

type Block = { kind: 'p' | 'h' | 'ul' | 'ol' | 'code'; lines: string[]; depth?: number[]; start?: number }

// A code block opens at a line that starts with ``` (also after a list marker) and has no further backtick; it
// closes at a line of backticks alone, at least as many. One word after the opening fence is a language name and
// is not shown; more text is kept as the first line of the block, so nothing an agent wrote gets lost.
const OPEN = /^\s*(?:([-*•]|\d+[.)]) +)?(`{3,})([^`]*)$/
const CLOSE = /^\s*(`{3,})$/

function blocks(src: string): Block[] {
  const out: Block[] = []
  let cur: Block | null = null
  const lines = src.replace(/\r/g, '').split('\n')
  for (let i = 0; i < lines.length; i++) {
    const raw = lines[i]
    const line = raw.trimEnd()
    const open = OPEN.exec(line)
    if (open) {
      // every line until the closing fence, kept as written; an unclosed block runs to the end of the text
      const [, marker, ticks, info] = open
      if (marker) out.push(/\d/.test(marker) ? { kind: 'ol', lines: [''], depth: [0], start: parseInt(marker, 10) } : { kind: 'ul', lines: [''], depth: [0] })
      const code: string[] = /\s/.test(info.trim()) ? [info.trim()] : []
      for (i += 1; i < lines.length && !((CLOSE.exec(lines[i].trimEnd())?.[1].length ?? 0) >= ticks.length); i++) code.push(lines[i])
      out.push({ kind: 'code', lines: code })
      cur = null
      continue
    }
    const ul = /^(\s*)[-*•] +(.*)$/.exec(line), ol = /^(\s*)(\d+)[.)] +(.*)$/.exec(line), h = /^#{1,6} +(.*)$/.exec(line)
    if (!line.trim()) { cur = null; continue }
    if (h) { out.push({ kind: 'h', lines: [h[1]] }); cur = null; continue }
    if (ul || ol) {
      const kind = ul ? 'ul' : 'ol', indent = (ul ?? ol)![1], body = ul ? ul[2] : ol![3]
      // a numbered list goes on after nested bullets: keep its own numbers (start)
      if (!cur || cur.kind !== kind) { cur = { kind, lines: [], depth: [], start: ol ? Number(ol[2]) : undefined }; out.push(cur) }
      cur.lines.push(body); cur.depth!.push(Math.min(2, Math.floor(indent.length / 2)))
      continue
    }
    if (cur && (cur.kind === 'ul' || cur.kind === 'ol') && /^\s+/.test(raw)) { cur.lines[cur.lines.length - 1] += ' ' + line.trim(); continue }
    if (!cur || cur.kind !== 'p') { cur = { kind: 'p', lines: [] }; out.push(cur) }
    cur.lines.push(line)
  }
  return out
}

export function Md({ text, className }: { text?: string | null; className?: string }) {
  if (!text) return null
  return (
    <div className={`md ${className ?? ''}`}>
      {blocks(text).map((b, n) => {
        const k = `b${n}`
        if (b.kind === 'h') return <p key={k}><b>{inline(b.lines[0], k)}</b></p>
        if (b.kind === 'p') return <p key={k}>{b.lines.flatMap((l, j) => [...(j ? [<br key={`${k}-br${j}`} />] : []), ...inline(l, `${k}-${j}`)])}</p>
        if (b.kind === 'code') return <pre key={k} style={{ overflowX: 'auto', margin: '0 0 .5em', padding: '8px 10px', background: 'rgba(255,255,255,.07)', borderRadius: 6 }}>{b.lines.join('\n')}</pre>
        const items = b.lines.map((l, j) => <li key={`${k}-${j}`} style={b.depth![j] ? { marginLeft: b.depth![j] * 16 } : undefined}>{inline(l, `${k}-${j}`)}</li>)
        return b.kind === 'ul' ? <ul key={k}>{items}</ul> : <ol key={k} start={b.start}>{items}</ol>
      })}
    </div>
  )
}
