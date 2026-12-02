/**
 * 零依赖安全 Markdown 渲染器。
 *
 * 设计目标：
 * 1. 先做完整 HTML 转义，再拼装标签 —— 任何原文里的 `<script>` / `onerror=`
 *    都只会作为文本显示，不可能进入 DOM 属性或标签位置。
 * 2. 链接只允许 http(s) 与站内相对路径；`javascript:` / `data:` / 协议相对
 *    `//host` 一律降级为不可点击文本。
 * 3. 容忍流式输出的半截语法：未闭合代码围栏按代码块渲染，半截表格退化为
 *    普通段落，不抛异常、不闪烁。
 */

const HTML_ESCAPES: Record<string, string> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;'
}

export function escapeHtml(input: string): string {
  return input.replace(/[&<>"']/g, (char) => HTML_ESCAPES[char] ?? char)
}

/** 只放行 http(s) 与站内相对路径（单斜杠开头）。 */
export function sanitizeUrl(raw: string): string | null {
  // 必须在 trim 之前检查：trim 会吞掉首尾的 \n / \t，让控制字符绕过协议校验。
  // 反斜杠、换行与一切控制字符都可能被浏览器/下游解码成绕过协议检查的形式。
  if (/[\\\u0000-\u001F\u007F]/.test(raw)) {
    return null
  }
  const url = raw.trim()
  if (!url) {
    return null
  }
  // `//evil.example` 是协议相对外链，必须拒绝。
  if (url.startsWith('//')) {
    return null
  }
  // 只允许真正的站内路径：单 `/` 开头，第二位不能是 `/` 或 `\`。
  if (url.startsWith('/')) {
    const second = url.charAt(1)
    if (second === '/' || second === '\\') {
      return null
    }
    return url
  }
  try {
    const parsed = new URL(url)
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return url
    }
  } catch {
    return null
  }
  return null
}

const CODE_TOKEN_PREFIX = '\u0000md-code-'
const CODE_TOKEN_SUFFIX = '\u0000'
const CODE_TOKEN_RE = /\u0000md-code-(\d+)\u0000/g
const LINK_TOKEN_PREFIX = '\u0000md-link-'
const LINK_TOKEN_SUFFIX = '\u0000'
const LINK_TOKEN_RE = /\u0000md-link-(\d+)\u0000/g

/**
 * 行内语法：代码、链接、加粗、斜体、删除线。
 * 行内代码和链接先替换成不可逆占位 token，再做转义与强调格式化，
 * 确保 URL 中的 `_` `*` 与引号不会被改写，也不可能注入属性。
 */
function renderInline(raw: string): string {
  const codeTokens: string[] = []
  // 先抽出行内代码，避免其中的 `*` `_` `[` 被当作强调/链接语法。
  let working = raw.replace(/`([^`\n]+)`/g, (_match, code: string) => {
    const token = `${CODE_TOKEN_PREFIX}${codeTokens.length}${CODE_TOKEN_SUFFIX}`
    codeTokens.push(`<code class="md-inline-code">${escapeHtml(code)}</code>`)
    return token
  })

  const linkTokens: string[] = []
  // 链接也先 token 化：后续加粗/斜体只看到占位符，不可能触碰 <a href> 属性。
  // 先把括号内的原始内容整体捕获（允许一层嵌套括号），再单独剥离可选的 "title"；
  // URL 本身不做任何 trim 就交给 sanitizeUrl —— 控制字符必须在 trim 前被拒绝。
  working = working.replace(
    /\[([^\]\n]+)\]\(([^()\n]*(?:\([^()]*\)[^()\n]*)*)\)/g,
    (_match, label: string, rawInner: string) => {
      const token = `${LINK_TOKEN_PREFIX}${linkTokens.length}${LINK_TOKEN_SUFFIX}`
      const titleMatch = rawInner.match(/^(.*?)[ ]+"[^"]*"[ ]*$/)
      const rawUrl = titleMatch ? (titleMatch[1] ?? '') : rawInner
      const safeUrl = sanitizeUrl(rawUrl)
      if (!safeUrl) {
        linkTokens.push(
          `<span class="md-link-blocked" title="已拦截不安全链接">${escapeHtml(label)}</span>`
        )
      } else {
        linkTokens.push(
          `<a class="md-link" href="${escapeHtml(safeUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(label)}</a>`
        )
      }
      return token
    }
  )

  working = escapeHtml(working)

  working = working.replace(/(\*\*|__)(?=\S)([\s\S]*?\S)\1/g, '<strong>$2</strong>')
  working = working.replace(/~~(?=\S)([\s\S]*?\S)~~/g, '<del>$1</del>')
  working = working.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>')
  working = working.replace(/(^|[^_])_([^_\n]+)_(?!_)/g, '$1<em>$2</em>')

  working = working.replace(CODE_TOKEN_RE, (_match, index: string) => codeTokens[Number(index)] ?? '')
  return working.replace(LINK_TOKEN_RE, (_match, index: string) => linkTokens[Number(index)] ?? '')
}

function splitTableRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, '').replace(/\|$/, '')
  return trimmed.split('|').map((cell) => cell.trim())
}

function isTableSeparator(line: string): boolean {
  if (!line.includes('|') && !/^\s*:?-{3,}:?\s*$/.test(line)) {
    return false
  }
  const cells = splitTableRow(line)
  return cells.length > 0 && cells.every((cell) => /^:?-{3,}:?$/.test(cell))
}

function isTableStart(lines: string[], index: number): boolean {
  const current = lines[index]
  const next = lines[index + 1]
  return Boolean(current && next && current.includes('|') && isTableSeparator(next))
}

const FENCE_RE = /^\s*(`{3,}|~{3,})\s*([\w#+.-]*)\s*$/
const HEADING_RE = /^(#{1,6})\s+(.*)$/
const BLOCKQUOTE_RE = /^\s*>\s?(.*)$/
const UL_RE = /^\s*[-*+]\s+(.*)$/
const OL_RE = /^\s*\d+[.)]\s+(.*)$/
const HR_RE = /^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/

function renderCodeBlock(code: string, language: string): string {
  const lang = language.trim() || 'text'
  return (
    `<div class="md-code">` +
    `<div class="md-code__bar">` +
    `<span class="md-code__lang">${escapeHtml(lang)}</span>` +
    `<button type="button" class="md-code__copy" data-md-copy="true">复制</button>` +
    `</div>` +
    `<pre class="md-code__pre"><code>${escapeHtml(code)}</code></pre>` +
    `</div>`
  )
}

function renderTable(headerLine: string, separatorLine: string, rowLines: string[]): string {
  const headers = splitTableRow(headerLine)
  const separators = splitTableRow(separatorLine)
  const aligns = headers.map((_header, index) => {
    const marker = separators[index] ?? ''
    if (marker.startsWith(':') && marker.endsWith(':')) return 'center'
    if (marker.endsWith(':')) return 'right'
    return 'left'
  })
  const head = headers
    .map((header, index) => `<th style="text-align:${aligns[index]}">${renderInline(header)}</th>`)
    .join('')
  const body = rowLines
    .map((line) => {
      const cells = splitTableRow(line)
      const tds = headers
        .map((_header, index) => {
          const cell = cells[index] ?? ''
          return `<td style="text-align:${aligns[index]}">${renderInline(cell)}</td>`
        })
        .join('')
      return `<tr>${tds}</tr>`
    })
    .join('')
  return (
    `<div class="md-table-wrap"><table class="md-table">` +
    `<thead><tr>${head}</tr></thead>` +
    `<tbody>${body}</tbody>` +
    `</table></div>`
  )
}

/** 块级解析：围栏代码、标题、引用、列表、表格、分隔线、段落。 */
export function renderMarkdown(source: string): string {
  if (!source) {
    return ''
  }
  const lines = source.replace(/\r\n?/g, '\n').split('\n')
  const output: string[] = []
  let index = 0

  while (index < lines.length) {
    const line = lines[index] ?? ''

    // 围栏代码块：没等到闭合（流式半截）也按代码块降级渲染。
    const fence = line.match(FENCE_RE)
    if (fence) {
      const marker = fence[1] ?? '```'
      const language = fence[2] ?? ''
      const codeLines: string[] = []
      index += 1
      while (index < lines.length && !new RegExp(`^\\s*${marker[0]}{${marker.length},}\\s*$`).test(lines[index] ?? '')) {
        codeLines.push(lines[index] ?? '')
        index += 1
      }
      if (index < lines.length) {
        index += 1
      }
      output.push(renderCodeBlock(codeLines.join('\n'), language))
      continue
    }

    if (!line.trim()) {
      index += 1
      continue
    }

    if (HR_RE.test(line)) {
      output.push('<hr class="md-hr" />')
      index += 1
      continue
    }

    const heading = line.match(HEADING_RE)
    if (heading) {
      const level = Math.min((heading[1] ?? '#').length, 6)
      output.push(`<h${level} class="md-heading md-heading--${level}">${renderInline(heading[2] ?? '')}</h${level}>`)
      index += 1
      continue
    }

    if (isTableStart(lines, index)) {
      const headerLine = line
      const separatorLine = lines[index + 1] ?? ''
      const rows: string[] = []
      index += 2
      while (index < lines.length && (lines[index] ?? '').includes('|') && (lines[index] ?? '').trim()) {
        rows.push(lines[index] ?? '')
        index += 1
      }
      output.push(renderTable(headerLine, separatorLine, rows))
      continue
    }

    if (BLOCKQUOTE_RE.test(line)) {
      const quoteLines: string[] = []
      while (index < lines.length && BLOCKQUOTE_RE.test(lines[index] ?? '')) {
        quoteLines.push((lines[index] ?? '').match(BLOCKQUOTE_RE)?.[1] ?? '')
        index += 1
      }
      output.push(`<blockquote class="md-quote">${quoteLines.map((item) => renderInline(item)).join('<br />')}</blockquote>`)
      continue
    }

    const unordered = line.match(UL_RE)
    const ordered = line.match(OL_RE)
    if (unordered || ordered) {
      const tag = unordered ? 'ul' : 'ol'
      const itemRe = unordered ? UL_RE : OL_RE
      const items: string[] = []
      while (index < lines.length) {
        const current = lines[index] ?? ''
        const match = current.match(itemRe)
        if (!match) {
          // 列表项的续行（缩进非空行）并入上一项。
          if (items.length && current.trim() && !startsNewBlock(lines, index)) {
            items[items.length - 1] = `${items[items.length - 1]}<br />${renderInline(current.trim())}`
            index += 1
            continue
          }
          break
        }
        items.push(renderInline(match[1] ?? ''))
        index += 1
      }
      output.push(`<${tag} class="md-list">${items.map((item) => `<li>${item}</li>`).join('')}</${tag}>`)
      continue
    }

    // 段落：收集到空行或下一个块级语法开始。
    const paragraph: string[] = [line]
    index += 1
    while (index < lines.length) {
      const current = lines[index] ?? ''
      if (!current.trim() || startsNewBlock(lines, index)) {
        break
      }
      paragraph.push(current)
      index += 1
    }
    output.push(`<p class="md-paragraph">${paragraph.map((item) => renderInline(item)).join('<br />')}</p>`)
  }

  return output.join('')
}

function startsNewBlock(lines: string[], index: number): boolean {
  const line = lines[index] ?? ''
  if (!line.trim()) {
    return true
  }
  return (
    FENCE_RE.test(line) ||
    HEADING_RE.test(line) ||
    HR_RE.test(line) ||
    BLOCKQUOTE_RE.test(line) ||
    UL_RE.test(line) ||
    OL_RE.test(line) ||
    isTableStart(lines, index)
  )
}