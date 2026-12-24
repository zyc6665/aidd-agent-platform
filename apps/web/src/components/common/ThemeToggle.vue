<template>
  <button
    type="button"
    class="theme-toggle"
    :aria-label="t('common.theme')"
    :title="t('common.theme')"
    @click="appStore.toggleTheme()"
  >
    <BulbOutlined />
  </button>
</template>

<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { BulbOutlined } from '@ant-design/icons-vue'
import { useAppStore } from '@/stores'

const { t } = useI18n()
const appStore = useAppStore()
</script>

<style scoped lang="less">
@import '@/assets/styles/variables.less';

.theme-toggle {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 42px;
  height: 42px;
  border: 1px solid @border-color;
  border-radius: 999px;
  background: color-mix(in srgb, @bg-surface 92%, transparent);
  backdrop-filter: blur(12px);
  color: @text-secondary;
  font-size: 16px;
  box-shadow: @shadow-md;
  cursor: pointer;
  transition: all @transition-fast;

  &:hover,
  &:focus-visible {
    border-color: @accent-color;
    color: @accent-color;
    box-shadow: @shadow-lg;
  }
}
</style>
