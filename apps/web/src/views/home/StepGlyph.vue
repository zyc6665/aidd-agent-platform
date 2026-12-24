<template>
  <svg class="step-glyph" viewBox="0 0 28 28" aria-hidden="true" focusable="false">
    <!-- 口袋：虚线轮廓里的配体 -->
    <g v-if="name === 'pocket'">
      <circle class="dash" cx="14" cy="14" r="10" />
      <circle class="accent-fill" cx="14" cy="14" r="3" />
    </g>

    <!-- 候选：一组分子里挑出一个 -->
    <g v-else-if="name === 'candidates'">
      <circle cx="7" cy="9" r="2.5" />
      <circle cx="18" cy="7" r="2.5" />
      <circle cx="12" cy="17" r="2.5" />
      <circle class="accent-fill" cx="21" cy="18" r="3" />
    </g>

    <!-- 结合：配体嵌进开口的口袋 -->
    <g v-else-if="name === 'binding'">
      <path d="M20 6 A10 10 0 1 0 20 22" />
      <circle class="accent-fill" cx="18" cy="14" r="3.5" />
    </g>

    <!-- 性质：多指标柱 -->
    <g v-else-if="name === 'properties'">
      <path d="M6 22 V16 M11 22 V10 M16 22 V13" />
      <path class="accent" d="M21 22 V6" />
    </g>

    <!-- 优化：漏斗收敛到少数 -->
    <g v-else-if="name === 'optimization'">
      <path d="M5 6 H23 L16 14 V20 H12 V14 Z" />
      <circle class="accent-fill" cx="14" cy="24.5" r="2" />
    </g>

    <!-- 可复现：叠放的版本快照 -->
    <g v-else-if="name === 'traceable'">
      <rect x="5" y="9" width="14" height="14" rx="2" />
      <rect class="accent" x="9" y="5" width="14" height="14" rx="2" />
    </g>

    <!-- 可编排：一个节点分出两条边 -->
    <g v-else-if="name === 'orchestrated'">
      <circle cx="7" cy="14" r="2.5" />
      <circle cx="21" cy="8" r="2.5" />
      <circle class="accent-fill" cx="21" cy="20" r="3" />
      <path d="M9.5 13 L18.5 9 M9.5 15 L18.5 19" />
    </g>

    <!-- 可管控：护栏与核对 -->
    <g v-else-if="name === 'governed'">
      <path d="M14 4 L22 7 V14 C22 19 18.5 22.5 14 24 C9.5 22.5 6 19 6 14 V7 Z" />
      <path class="accent" d="M10.5 14 L13 16.5 L17.5 11.5" />
    </g>
  </svg>
</template>

<script setup lang="ts">
defineProps<{ name: string }>()
</script>

<style scoped lang="less">
@import '@/assets/styles/variables.less';

.step-glyph {
  width: 32px;
  height: 32px;
  fill: none;
  stroke: @text-tertiary;
  stroke-width: 1.5;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.dash {
  stroke-dasharray: 3 3;
}

.accent {
  stroke: @accent-color;
}

.accent-fill {
  fill: @accent-color;
  stroke: none;
}
</style>
