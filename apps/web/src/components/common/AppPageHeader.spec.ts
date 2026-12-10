import { describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import AppPageHeader from './AppPageHeader.vue'

const push = vi.fn()
const back = vi.fn()

vi.mock('vue-router', () => ({
  useRouter: () => ({ push, back })
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({ t: (key: string) => (key === 'common.back' ? '返回' : key) })
}))

describe('AppPageHeader back navigation', () => {
  it('hides the back button by default', () => {
    const wrapper = mount(AppPageHeader, { props: { title: '标题' } })
    expect(wrapper.find('[data-testid="app-page-header-back"]').exists()).toBe(false)
  })

  it('pushes backTo when provided', async () => {
    const wrapper = mount(AppPageHeader, {
      props: { title: '标题', showBack: true, backTo: '/design/molecules' }
    })
    await wrapper.get('[data-testid="app-page-header-back"]').trigger('click')
    expect(push).toHaveBeenCalledWith('/design/molecules')
  })

  it('uses browser history when available, otherwise falls back', async () => {
    window.history.replaceState({ back: '/tools' }, '')
    const withHistory = mount(AppPageHeader, { props: { title: '标题', showBack: true } })
    await withHistory.get('[data-testid="app-page-header-back"]').trigger('click')
    expect(back).toHaveBeenCalled()

    window.history.replaceState({}, '')
    push.mockClear()
    const withoutHistory = mount(AppPageHeader, {
      props: { title: '标题', showBack: true, backFallback: '/workspace' }
    })
    await withoutHistory.get('[data-testid="app-page-header-back"]').trigger('click')
    expect(push).toHaveBeenCalledWith('/workspace')
  })

  it('falls back instead of back() when the previous entry is the same path', async () => {
    back.mockClear()
    push.mockClear()
    window.history.replaceState({ back: `${window.location.pathname}?tool=lddm` }, '')
    const wrapper = mount(AppPageHeader, { props: { title: '标题', showBack: true } })
    await wrapper.get('[data-testid="app-page-header-back"]').trigger('click')
    expect(back).not.toHaveBeenCalled()
    expect(push).toHaveBeenCalledWith('/workspace')
  })
})
