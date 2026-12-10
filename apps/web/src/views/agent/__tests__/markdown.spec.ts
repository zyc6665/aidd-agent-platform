import { describe, expect, it } from 'vitest'
import { escapeHtml, renderMarkdown, sanitizeUrl } from '../markdown'

describe('agent markdown 渲染器', () => {
  it('转义脚本、事件处理器等原始 HTML，不产生可执行标签', () => {
    const html = renderMarkdown('<script>alert("xss")</script><img src=x onerror="alert(1)">')
    expect(html).toContain('&lt;script&gt;')
    expect(html).toContain('&lt;img')
    expect(html).not.toContain('<script')
    expect(html).not.toContain('<img')
    // onerror 只能以文本形式存在，不能落进真实标签属性。
    expect(html).not.toMatch(/<[^>]*onerror/i)
  })

  it('拦截 javascript: 链接与协议相对外链，只保留站内相对路径', () => {
    const blocked = renderMarkdown('[点我](javascript:alert(1))')
    expect(blocked).toContain('md-link-blocked')
    expect(blocked).not.toContain('href="javascript')
    expect(blocked).not.toContain('<a ')

    const protocolRelative = renderMarkdown('[外链](//evil.example/path)')
    expect(protocolRelative).toContain('md-link-blocked')
    expect(protocolRelative).not.toContain('href=')

    expect(sanitizeUrl('/projects/1/artifacts')).toBe('/projects/1/artifacts')
    expect(sanitizeUrl('//evil.example')).toBeNull()
    expect(sanitizeUrl('data:text/html,evil')).toBeNull()
  })

  it('支持标题、加粗、列表、代码块与 GFM 表格', () => {
    const html = renderMarkdown(
      [
        '# 分析结果',
        '',
        '**重点结论**：候选分子表现良好。',
        '',
        '- 第一项',
        '- 第二项',
        '',
        '```python',
        'print("<ok>")',
        '```',
        '',
        '| 指标 | 数值 |',
        '| --- | ---: |',
        '| LogP | 2.1 |'
      ].join('\n')
    )

    expect(html).toContain('<h1 class="md-heading md-heading--1">分析结果</h1>')
    expect(html).toContain('<strong>重点结论</strong>')
    expect(html).toContain('<ul class="md-list">')
    expect(html).toContain('md-code__lang">python')
    expect(html).toContain('&lt;ok&gt;')
    expect(html).not.toContain('<ok>')
    expect(html).toContain('<table class="md-table">')
    expect(html).toContain('text-align:right')
    expect(html).toContain('<td style="text-align:right">2.1</td>')
  })

  it('容忍流式输出中未闭合的代码围栏', () => {
    const html = renderMarkdown('执行中：\n```python\nfor i in range(3):\n    print(i)')
    expect(html).toContain('md-code')
    expect(html).toContain('print(i)')
    expect(html).not.toContain('```')
  })

  it('escapeHtml 覆盖全部五个敏感字符', () => {
    expect(escapeHtml(`<>&"'`)).toBe('&lt;&gt;&amp;&quot;&#39;')
  })

  it('在 trim 之前拦截控制字符，防止换行 / 制表符绕过协议校验', () => {
    // trim 会吞掉首尾的 \n / \t / \r：若先 trim 再校验，这些 URL 会被当成合法 http(s) 放行。
    expect(sanitizeUrl('\nhttps://example.com')).toBeNull()
    expect(sanitizeUrl('\thttps://example.com')).toBeNull()
    expect(sanitizeUrl('\rhttps://example.com')).toBeNull()
    expect(sanitizeUrl('https://example.com\n')).toBeNull()
    expect(sanitizeUrl('java\tscript:alert(1)')).toBeNull()
    expect(sanitizeUrl('\u0000https://example.com')).toBeNull()
    expect(sanitizeUrl('\u007fhttps://example.com')).toBeNull()
    // 普通首尾空格不是控制字符，仍可安全 trim 后放行站内路径。
    expect(sanitizeUrl('  /projects/1  ')).toBe('/projects/1')
  })

  it('链接括号内的原始 URL 原样交给 sanitizeUrl，正则不得先 trim / 过滤控制字符', () => {
    const embeddedTab = renderMarkdown('[点我](java\tscript:alert(1))')
    expect(embeddedTab).toContain('md-link-blocked')
    expect(embeddedTab).not.toContain('<a ')

    const leadingTab = renderMarkdown('[点我](\thttps://example.com)')
    expect(leadingTab).toContain('md-link-blocked')
    expect(leadingTab).not.toContain('href="https://example.com"')

    // 合法 URL + 可选 title 仍正常解析，title 不能混进 href。
    const titled = renderMarkdown('[官网](https://example.com "官网")')
    expect(titled).toContain('href="https://example.com"')
    expect(titled).toContain('>官网</a>')
  })
})

describe('agent markdown DOM 级 XSS 防线', () => {
  function renderToDom(source: string): HTMLElement {
    const root = document.createElement('div')
    root.innerHTML = renderMarkdown(source)
    return root
  }

  it('原始 script / img onerror 只保留为文本，不产生可执行节点或事件属性', () => {
    const root = renderToDom(
      '<script>alert("xss")</script>\n\n<img src=x onerror="alert(1)">\n\n<svg onload=alert(2)></svg>'
    )

    expect(root.querySelector('script')).toBeNull()
    expect(root.querySelector('img')).toBeNull()
    expect(root.querySelector('svg')).toBeNull()
    for (const element of Array.from(root.querySelectorAll('*'))) {
      expect(element.hasAttribute('onerror')).toBe(false)
      expect(element.hasAttribute('onload')).toBe(false)
    }
    expect(root.textContent).toContain('<script>')
    expect(root.textContent).toContain('onerror="alert(1)"')
  })

  it('javascript: 与反斜杠链接在 DOM 中降级为不可点击文本', () => {
    const javascriptRoot = renderToDom('[点我](javascript:alert(1))')
    expect(javascriptRoot.querySelector('a')).toBeNull()
    expect(javascriptRoot.querySelector('.md-link-blocked')?.textContent).toBe('点我')

    const backslashRoot = renderToDom('[外链](\\evil.com)')
    expect(backslashRoot.querySelector('a')).toBeNull()
    expect(backslashRoot.querySelector('.md-link-blocked')?.textContent).toBe('外链')

    const protocolRelativeRoot = renderToDom('[外链](//evil.com)')
    expect(protocolRelativeRoot.querySelector('a')).toBeNull()
    expect(protocolRelativeRoot.querySelector('.md-link-blocked')?.textContent).toBe('外链')
  })

  it('URL 中的下划线 / 星号不被强调语法破坏，也不注入额外属性', () => {
    const root = renderToDom('**[结果](https://example.com/a_b*c?x=1&y=2)**')
    const link = root.querySelector('a')

    expect(link).not.toBeNull()
    expect(link?.getAttribute('href')).toBe('https://example.com/a_b*c?x=1&y=2')
    expect(link?.textContent).toBe('结果')
    expect(link?.getAttributeNames().sort()).toEqual(['class', 'href', 'rel', 'target'])
    expect(root.querySelector('strong')).not.toBeNull()
    expect(root.innerHTML).not.toContain('&lt;a')
  })
})
