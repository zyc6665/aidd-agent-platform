import { beforeEach, describe, expect, it, vi } from 'vitest'

const userStoreState = {
  authReady: true,
  isLoggedIn: true,
  userInfo: null as unknown,
  isAdmin: false,
  bootstrapAuthState: vi.fn(),
  fetchUserInfo: vi.fn()
}

vi.mock('@/stores', () => ({
  useUserStore: () => userStoreState
}))

import router from '@/router'

// /workspace 的真实页面在测试环境里加载超过 5s，用同名桩路由替身，
// 这里只验证守卫的跳转目标
router.removeRoute('Workspace')
router.addRoute({ path: '/workspace', name: 'Workspace', component: { template: '<div />' } })

describe('登录页 stay=1', () => {
  beforeEach(async () => {
    userStoreState.isLoggedIn = true
    await router.replace('/403')
  })

  it('已登录访问 /login 仍被弹回工作台', async () => {
    await router.push('/login')
    expect(router.currentRoute.value.path).toBe('/workspace')
  })

  it('带 stay=1 时停在登录页且不退出登录', async () => {
    await router.push({ path: '/login', query: { stay: '1' } })
    expect(router.currentRoute.value.path).toBe('/login')
    expect(userStoreState.isLoggedIn).toBe(true)
  })
})
