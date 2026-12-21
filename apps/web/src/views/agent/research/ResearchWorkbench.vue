<template>
  <section class="research-workbench" data-testid="research-workbench">
    <header class="research-workbench__head">
      <div class="research-workbench__heading">
        <h1 class="research-workbench__title">研究任务工作台</h1>
        <p class="research-workbench__subtitle">Campaign 工作台骨架（AIDD v2.0 · Wave 1 占位）</p>
      </div>
    </header>

    <div class="research-workbench__empty" data-testid="research-workbench-empty">
      <p class="research-workbench__empty-title">尚无进行中的研究任务</p>
      <p class="research-workbench__empty-desc">
        选择一个项目后，可在此查看目标、计划预演、授权范围、分支进度与候选证据。
      </p>
    </div>
  </section>
</template>

<script setup lang="ts">
// 最小骨架：暂不接入 store / 路由 / 事件流，后续 Wave 按设计文档 §9.1 拆分
// ResearchHome、CampaignList、BranchTree、GoalCard 等子组件。
</script>

<style scoped>
.research-workbench {
  display: flex;
  flex-direction: column;
  gap: 16px;
  height: 100%;
  padding: 20px 24px;
  overflow: auto;
  background: var(--color-bg-base, #f7f8fa);
}

.research-workbench__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.research-workbench__title {
  margin: 0;
  font-size: 20px;
  font-weight: 600;
  color: var(--color-text-primary, #1f2329);
}

.research-workbench__subtitle {
  margin: 4px 0 0;
  font-size: 13px;
  color: var(--color-text-secondary, #646a73);
}

.research-workbench__empty {
  display: flex;
  flex: 1;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 240px;
  padding: 32px;
  text-align: center;
  background: var(--color-bg-container, #fff);
  border: 1px dashed var(--color-border, #dcdfe6);
  border-radius: 12px;
}

.research-workbench__empty-title {
  margin: 0 0 8px;
  font-size: 15px;
  font-weight: 500;
  color: var(--color-text-primary, #1f2329);
}

.research-workbench__empty-desc {
  max-width: 460px;
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--color-text-secondary, #646a73);
}
</style>
