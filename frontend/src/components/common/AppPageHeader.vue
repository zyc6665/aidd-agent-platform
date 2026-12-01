<template>
  <header class="app-page-header" :class="`app-page-header--${align}`">
    <div class="app-page-header__copy">
      <button
        v-if="showBack"
        class="app-page-header__back"
        type="button"
        data-testid="app-page-header-back"
        @click="goBack"
      >
        <ArrowLeftOutlined />
        {{ t('common.back') }}
      </button>
      <p v-if="eyebrow" class="app-page-header__eyebrow">{{ eyebrow }}</p>
      <h1 class="app-page-header__title">{{ title }}</h1>
      <p v-if="subtitle" class="app-page-header__subtitle">{{ subtitle }}</p>
    </div>
    <div v-if="$slots.actions" class="app-page-header__actions">
      <slot name="actions" />
    </div>
  </header>
</template>

<script setup lang="ts">
  import { useRouter } from 'vue-router'
  import { useI18n } from 'vue-i18n'
  import { ArrowLeftOutlined } from '@ant-design/icons-vue'

  const props = withDefaults(defineProps<{
    title: string
    subtitle?: string
    eyebrow?: string
    align?: 'start' | 'center'
    /** 工作台/详情页显示「返回」；列表页保持不显示。 */
    showBack?: boolean
    /** 指定返回目标；不传时优先浏览器历史，没有历史回工作台。 */
    backTo?: string
    backFallback?: string
  }>(), {
    align: 'start',
    showBack: false,
    backTo: undefined,
    backFallback: '/workspace'
  })

  const router = useRouter()
  const { t } = useI18n()

  function goBack(): void {
    if (props.backTo) {
      void router.push(props.backTo)
      return
    }
    const historyState = typeof window !== 'undefined'
      ? window.history.state as { back?: string } | null
      : null
    const backTarget = historyState?.back
    // 同路由仅 query 不同的交接跳转不要走 back()，否则可能被上一页再重定向回来。
    if (backTarget && !isSamePath(backTarget, window.location.pathname)) {
      router.back()
      return
    }
    void router.push(props.backFallback)
  }

  function isSamePath(target: string, currentPath: string): boolean {
    try {
      return new URL(target, window.location.origin).pathname === currentPath
    } catch {
      return false
    }
  }
</script>

<style scoped lang="less">
  @import '@/assets/styles/variables.less';

  .app-page-header {
    display: flex;
    align-items: flex-end;
    justify-content: space-between;
    gap: @spacing-xl;
    margin-bottom: @spacing-xl;
  }

  .app-page-header__copy {
    min-width: 0;
    max-width: 760px;
  }

  .app-page-header--center {
    align-items: center;
    justify-content: center;
    text-align: center;

    .app-page-header__copy {
      max-width: 840px;
      margin: 0 auto;
    }

    .app-page-header__subtitle {
      max-width: 760px;
      margin-right: auto;
      margin-left: auto;
    }
  }

  .app-page-header__back {
    display: inline-flex;
    align-items: center;
    gap: @spacing-xs;
    margin: 0 0 @spacing-sm;
    padding: 0;
    border: none;
    background: transparent;
    color: @text-color-light-secondary;
    font-size: @font-size-sm;
    line-height: 1.4;
    cursor: pointer;
    transition: color @transition-base;

    &:hover {
      color: @accent-color;
    }

    &:focus-visible {
      outline: 2px solid @accent-color;
      outline-offset: 2px;
      border-radius: @border-radius-sm;
    }
  }

  .app-page-header__eyebrow {
    margin: 0 0 @spacing-xs;
    color: @accent-color;
    font-size: @font-size-xs;
    font-weight: @font-weight-bold;
    letter-spacing: 0.08em;
    text-transform: uppercase;
  }

  .app-page-header__title {
    margin: 0;
    color: @text-color-light-primary;
    font-size: @font-size-xxxl;
    font-weight: @font-weight-bold;
    line-height: @line-height-tight;
  }

  .app-page-header__subtitle {
    margin: @spacing-sm 0 0;
    color: @text-color-light-secondary;
    font-size: @font-size-lg;
    line-height: @line-height-base;
  }

  .app-page-header__actions {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: @spacing-sm;
    flex-shrink: 0;
  }

  @media (max-width: @screen-md) {
    .app-page-header {
      align-items: flex-start;
      flex-direction: column;
      gap: @spacing-md;
    }

    .app-page-header__title {
      font-size: @font-size-xxl;
    }

    .app-page-header__subtitle {
      font-size: @font-size-md;
    }

    .app-page-header__actions {
      justify-content: flex-start;
      width: 100%;
    }
  }
</style>
