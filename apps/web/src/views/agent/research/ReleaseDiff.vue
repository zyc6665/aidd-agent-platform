<template>
  <section class="release-diff" data-testid="release-diff">
    <header class="release-diff__head">
      <h2 class="release-diff__title">发布预览差异</h2>
      <span v-if="digest" class="release-diff__digest" data-testid="release-diff-digest">{{ digest }}</span>
    </header>

    <div class="release-diff__block">
      <span class="release-diff__label">依赖不兼容项</span>
      <ul v-if="allIncompatible.length" class="release-diff__incompatible" data-testid="release-diff-incompatible">
        <li v-for="item in allIncompatible" :key="item">{{ item }}</li>
      </ul>
      <p v-else class="release-diff__empty" data-testid="release-diff-incompatible-empty">无不兼容项</p>
    </div>

    <div class="release-diff__block">
      <span class="release-diff__label">模型 / 角色 / 技能 / 工具 / 策略版本</span>
      <table v-if="components.length" class="release-diff__table" data-testid="release-diff-components">
        <thead>
          <tr>
            <th>类别</th>
            <th>名称</th>
            <th>原版本</th>
            <th>目标版本</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="component in components" :key="`${component.category}:${component.name}`">
            <td>{{ categoryLabel(component.category) }}</td>
            <td>{{ component.name }}</td>
            <td>{{ component.from_version || EMPTY_DISPLAY }}</td>
            <td>{{ component.to_version || EMPTY_DISPLAY }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else class="release-diff__empty" data-testid="release-diff-empty">暂无发布差异</p>
    </div>

    <p v-if="!preview" class="release-diff__empty">尚未进行发布预览，请先解析发布依赖。</p>

    <!--
      职责（设计第三阶段 §2 / §5.1）：
      - 展示发布预览差异、依赖不兼容项、模型/角色/技能/工具/策略版本。
      - 不展示凭据：仅渲染版本与名称元数据，凭据引用及密钥不在页面返回或渲染范围内。
    -->
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { ReleasePreviewResult } from '@/api/platform'
import { EMPTY_DISPLAY } from '@/domain/common/format'

type ReleaseComponentCategory = 'model' | 'role' | 'skill' | 'tool' | 'policy'

interface ReleaseComponentVersion {
  category: ReleaseComponentCategory
  name: string
  from_version?: string
  to_version?: string
}

const props = withDefaults(
  defineProps<{
    /** 发布预览结果（POST /projects/{p}/releases/preview）。 */
    preview?: ReleasePreviewResult | null
    /** 发布清单中各依赖项版本差异（视图侧聚合）。 */
    components?: ReleaseComponentVersion[]
    /** 依赖不兼容项（视图侧补充；与 preview.blockers 合并展示）。 */
    incompatible?: string[]
  }>(),
  {
    preview: null,
    components: () => [],
    incompatible: () => []
  }
)

const CATEGORY_LABELS: Record<ReleaseComponentCategory, string> = {
  model: '模型',
  role: '角色',
  skill: '技能',
  tool: '工具',
  policy: '策略'
}

const digest = computed(() => props.preview?.digest ?? '')

const allIncompatible = computed(() => {
  const merged = [...(props.preview?.blockers ?? []), ...props.incompatible]
  return Array.from(new Set(merged))
})

function categoryLabel(category: ReleaseComponentCategory): string {
  return CATEGORY_LABELS[category] ?? category
}
</script>

<style scoped>
.release-diff {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px;
  background: var(--color-bg-container, #fff);
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 12px;
}

.release-diff__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.release-diff__title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--color-text-primary, #1f2329);
}

.release-diff__digest {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
  word-break: break-all;
}

.release-diff__block {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 13px;
  color: var(--color-text-primary, #1f2329);
}

.release-diff__label {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.release-diff__incompatible {
  margin: 0;
  padding-left: 18px;
}

.release-diff__table {
  width: 100%;
  font-size: 12px;
  border-collapse: collapse;
}

.release-diff__table th,
.release-diff__table td {
  padding: 6px 8px;
  text-align: left;
  border-bottom: 1px solid var(--color-border, #dcdfe6);
}

.release-diff__table th {
  font-weight: 500;
  color: var(--color-text-secondary, #646a73);
}

.release-diff__empty {
  margin: 0;
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}
</style>
