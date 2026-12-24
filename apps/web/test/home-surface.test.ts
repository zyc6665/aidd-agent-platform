import { test } from 'vitest'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), '..')

function readSource(relativePath: string): string {
  return readFileSync(resolve(rootDir, relativePath), 'utf8')
}

test('首页不出现任何公网品牌外链', () => {
  const homeSource = readSource('src/views/home/index.vue')
  const zhLocaleSource = readSource('src/locales/zh-CN/index.ts')
  const enLocaleSource = readSource('src/locales/en-US/index.ts')

  // AIPhaMedX 要求私有化离线部署，首页不得出现公网域名跳转
  assert.equal(homeSource.includes('cpupdb.com'), false)
  assert.equal(homeSource.includes('paiwsit.com'), false)
  assert.equal(zhLocaleSource.includes('CPUPDB'), false)
  assert.equal(zhLocaleSource.includes('PAIWSIT'), false)
  assert.equal(enLocaleSource.includes('CPUPDB'), false)
  assert.equal(enLocaleSource.includes('PAIWSIT'), false)

  // 页脚导航仍然存在，只是不再挂外部站点
  assert.equal(homeSource.includes('<nav class="footer-nav">'), true)
})

test('首页流程区应按药物发现顺序呈现五个环节', () => {
  const homeSource = readSource('src/views/home/index.vue')
  const zhLocaleSource = readSource('src/locales/zh-CN/index.ts')
  const enLocaleSource = readSource('src/locales/en-US/index.ts')

  assert.equal(homeSource.includes('pipelineSteps'), true)

  const order = ['pocket', 'candidates', 'binding', 'properties', 'optimization']
  const positions = order.map((key) => homeSource.indexOf(`key: '${key}'`))
  assert.equal(positions.every((position) => position >= 0), true)
  assert.equal(
    positions.every((position, i) => i === 0 || position > positions[i - 1]),
    true
  )

  assert.equal(zhLocaleSource.includes("title: '口袋探索'"), true)
  assert.equal(zhLocaleSource.includes("title: '候选分子产生'"), true)
  assert.equal(zhLocaleSource.includes("title: '结合评估'"), true)
  assert.equal(zhLocaleSource.includes("title: '性质与成药性'"), true)
  assert.equal(zhLocaleSource.includes("title: '先导优化'"), true)

  assert.equal(enLocaleSource.includes("title: 'Pocket exploration'"), true)
  assert.equal(enLocaleSource.includes("title: 'Candidate generation'"), true)
  assert.equal(enLocaleSource.includes("title: 'Binding assessment'"), true)
  assert.equal(enLocaleSource.includes("title: 'Properties and developability'"), true)
  assert.equal(enLocaleSource.includes("title: 'Lead optimization'"), true)
})

test('首页首屏应由左对齐标题区与事实栏组成', () => {
  const homeSource = readSource('src/views/home/index.vue')

  assert.equal(homeSource.includes('<section class="lede">'), true)
  assert.equal(homeSource.includes('class="headline"'), true)
  assert.equal(homeSource.includes('<dl class="facts">'), true)
  assert.equal(homeSource.includes('class="fact"'), true)
})

test('首页应由报头、首屏、三个编号章节、收尾与页脚组成', () => {
  const homeSource = readSource('src/views/home/index.vue')

  assert.equal(homeSource.includes('<header class="masthead">'), true)
  assert.equal(homeSource.includes('<section class="lede">'), true)
  assert.equal((homeSource.match(/<section class="chapter">/g) || []).length, 3)
  assert.equal(homeSource.includes('<section class="closing">'), true)
  assert.equal(homeSource.includes('<footer class="footer">'), true)
})

test('首页流程区应使用带编号的有序清单', () => {
  const homeSource = readSource('src/views/home/index.vue')

  assert.equal(homeSource.includes('<ol class="steps">'), true)
  assert.equal(homeSource.includes('class="step-index"'), true)
  assert.equal(homeSource.includes("no: '01'"), true)
  assert.equal(homeSource.includes("no: '05'"), true)
})

test('首页底座区应逐条列出三个要点', () => {
  const homeSource = readSource('src/views/home/index.vue')

  assert.equal(homeSource.includes('pillarKeys'), true)
  assert.equal(homeSource.includes("'traceable'"), true)
  assert.equal(homeSource.includes("'orchestrated'"), true)
  assert.equal(homeSource.includes("'governed'"), true)
})

test('首页只保留平台内登录入口（自助注册已下线）', () => {
  const homeSource = readSource('src/views/home/index.vue')

  assert.equal(homeSource.includes("t('home.closing.primary')"), true)
  assert.equal(homeSource.includes('to="/register"'), false)
  assert.equal(homeSource.includes('to="/login"'), true)
  assert.equal(homeSource.includes('target="_blank"'), false)
})

test('首页动画应支持减少动态效果偏好', () => {
  const homeSource = readSource('src/views/home/index.vue')

  assert.equal(homeSource.includes('prefers-reduced-motion: reduce'), true)
})

test('首页版心应统一限制内容宽度', () => {
  const homeSource = readSource('src/views/home/index.vue')

  assert.equal(homeSource.includes('.wrap()'), true)
  assert.equal(homeSource.includes('max-width: @container-xxl;'), true)
})

test('首页不出现硬编码色值', () => {
  const homeSource = readSource('src/views/home/index.vue')

  // 视图层只引用 variables.less 的语义 token，色值统一由主题提供
  assert.equal((homeSource.match(/#[0-9a-fA-F]{6}\b/g) || []).length, 0)
})

test('首页应包含示意图案与流程标记', () => {
  const homeSource = readSource('src/views/home/index.vue')
  const glyphSource = readSource('src/views/home/StepGlyph.vue')
  const zhLocaleSource = readSource('src/locales/zh-CN/index.ts')
  const enLocaleSource = readSource('src/locales/en-US/index.ts')

  assert.equal(homeSource.includes('<figure class="lede-figure">'), true)
  assert.equal(homeSource.includes('libraryDots'), true)
  assert.equal(homeSource.includes("t('home.figure.caption')"), true)
  assert.equal(homeSource.includes('<StepGlyph :name="step.key"'), true)
  assert.equal(homeSource.includes('<StepGlyph :name="key"'), true)
  assert.equal(zhLocaleSource.includes('图 1 ·'), true)
  assert.equal(enLocaleSource.includes('Fig. 1 ·'), true)

  // 图案是纯内联 SVG：装饰性、不引入外链资源、不写死色值
  assert.equal(glyphSource.includes('aria-hidden="true"'), true)
  assert.equal(glyphSource.includes('http'), false)
  assert.equal((glyphSource.match(/#[0-9a-fA-F]{6}\b/g) || []).length, 0)
  assert.equal((homeSource.match(/#[0-9a-fA-F]{6}\b/g) || []).length, 0)
})

test('首页页脚应提供产品导航', () => {
  const homeSource = readSource('src/views/home/index.vue')

  assert.equal(homeSource.includes('footer-brand'), true)
  assert.equal(homeSource.includes('footer-nav'), true)
  assert.equal(homeSource.includes('to="/design"'), true)
})
