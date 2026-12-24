import { test } from 'vitest'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), '..')

function readSource(relativePath: string): string {
  return readFileSync(resolve(rootDir, relativePath), 'utf8')
}

test('无壳层页面应挂载主题开关', () => {
  const appSource = readSource('src/App.vue')

  assert.equal(appSource.includes("import ThemeToggle from '@/components/common/ThemeToggle.vue'"), true)
  assert.equal(appSource.includes('<ThemeToggle v-if="isShellLess"'), true)
  assert.equal(appSource.includes('.shell-less-theme-toggle'), true)
})

test('主题开关应调用应用 store 的主题切换', () => {
  const source = readSource('src/components/common/ThemeToggle.vue')

  assert.equal(source.includes('useAppStore'), true)
  assert.equal(source.includes('appStore.toggleTheme()'), true)
  assert.equal(source.includes("t('common.theme')"), true)
  // 视图层与组件层都只引用语义 token
  assert.equal((source.match(/#[0-9a-fA-F]{6}\b/g) || []).length, 0)
})

test('侧栏与移动端 logo 应指向登录页并带 stay=1', () => {
  const source = readSource('src/components/layout/AppShell.vue')

  assert.equal(source.includes("{ path: '/login', query: { stay: '1' } }"), true)
  assert.equal((source.match(/:to="loginRoute"/g) || []).length, 2)
  assert.equal(source.includes('to="/workspace" class="brand-link"'), false)
  assert.equal(source.includes('to="/workspace" class="mobile-brand"'), false)
})

test('路由守卫应放行带 stay=1 的登录页访问', () => {
  const source = readSource('src/router/index.ts')

  assert.equal(source.includes("const stayOnLogin = to.query.stay === '1'"), true)
  assert.equal(source.includes('userStore.isLoggedIn && !stayOnLogin'), true)
})

test('登录页在已登录时提供返回工作台入口', () => {
  const source = readSource('src/views/auth/Login.vue')
  const zhLocaleSource = readSource('src/locales/zh-CN/index.ts')
  const enLocaleSource = readSource('src/locales/en-US/index.ts')

  assert.equal(source.includes('v-if="isLoggedIn"'), true)
  assert.equal(source.includes("t('auth.backToWorkspace')"), true)
  assert.equal(zhLocaleSource.includes("backToWorkspace: '返回工作台'"), true)
  assert.equal(enLocaleSource.includes("backToWorkspace: 'Back to workspace'"), true)
})

test('登录页外壳不应写死深色背景', () => {
  const source = readSource('src/components/auth/AuthShell.vue')

  assert.equal(source.includes('#07080f'), false)
  assert.equal((source.match(/#[0-9a-fA-F]{6}\b/g) || []).length, 0)
  assert.equal((source.match(/rgba?\(/g) || []).length, 0)
})
