import { describe, expect, it } from 'vitest'
import { isSamePath } from './navigation'

describe('isSamePath', () => {
  const origin = 'https://example.test'

  it('ignores query and hash differences', () => {
    expect(isSamePath('/tools?tool=lddm', '/tools', origin)).toBe(true)
    expect(isSamePath('/tools#section', '/tools', origin)).toBe(true)
  })

  it('compares pathname for absolute URLs', () => {
    expect(isSamePath('https://example.test/tasks?page=2', '/tasks', origin)).toBe(true)
  })

  it('ignores trailing slashes on either side', () => {
    expect(isSamePath('/tools/', '/tools', origin)).toBe(true)
    expect(isSamePath('/tools', '/tools/', origin)).toBe(true)
    expect(isSamePath('/tools//', '/tools/', origin)).toBe(true)
    expect(isSamePath('/', '/', origin)).toBe(true)
  })

  it('returns false for different paths', () => {
    expect(isSamePath('/tasks', '/tools', origin)).toBe(false)
    expect(isSamePath('/tools/123', '/tools', origin)).toBe(false)
  })

  it('returns false for an unparsable target', () => {
    expect(isSamePath('http://[::1', '/tools', origin)).toBe(false)
  })
})
