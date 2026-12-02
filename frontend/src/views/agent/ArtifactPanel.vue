<template>
  <!--
    兼容层：旧页面按 `ArtifactPanel :session :loading` 挂载右栏。
    新工作区能力全部收敛在 WorkspacePanel，这里只做属性转发，避免复制样式与逻辑。
  -->
  <WorkspacePanel
    :session="session"
    :open="open"
    :loading="loading"
    :active-step-key="activeStepKey"
    @close="emit('close')"
    @retry-step="(payload) => emit('retryStep', payload)"
    @ask-ai="(prompt) => emit('askAi', prompt)"
  />
</template>

<script setup lang="ts">
import type { AgentSession } from '@/api/agent'
import WorkspacePanel from './WorkspacePanel.vue'

withDefaults(
  defineProps<{
    session: AgentSession | null
    loading?: boolean
    open?: boolean
    activeStepKey?: string | null
  }>(),
  { loading: false, open: true, activeStepKey: null }
)

const emit = defineEmits<{
  close: []
  retryStep: [payload: { planId: string; stepKey: string }]
  askAi: [prompt: string]
}>()
</script>