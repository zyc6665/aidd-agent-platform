import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { test } from 'vitest'
import assert from 'node:assert/strict'

test('vite config keeps Molstar in a single async chunk', () => {
  const source = readFileSync(resolve('vite.config.ts'), 'utf8')

  // molstar 内部子包互相 import，拆成多个 chunk 会在生产构建下产生循环依赖，
  // 启动即抛 `Cannot read properties of undefined (reading 'Select')`，必须整包。
  assert.equal(source.includes("return 'molstar'"), true, 'missing molstar chunk')

  for (const chunkName of [
    'molstar-viewer',
    'molstar-rendering',
    'molstar-model',
    'molstar-core'
  ]) {
    assert.equal(
      source.includes(`return '${chunkName}'`),
      false,
      `molstar must not split into ${chunkName}`
    )
  }
})
