<template>
  <section class="welcome-hero" data-testid="agent-welcome">
    <div class="welcome-hero__halo" aria-hidden="true"></div>

    <div class="welcome-hero__brand">
      <span class="welcome-hero__logo">
        <span class="welcome-hero__logo-core"></span>
      </span>
      <span class="welcome-hero__eyebrow">AIPhaMedX · AIDD INTELLIGENCE</span>
    </div>

    <h1 class="welcome-hero__title">
      AIPhaMedX <span class="welcome-hero__title-accent">AIDD 科研智能体</span>
    </h1>
    <p class="welcome-hero__desc">
      从靶点与蛋白结构出发，规划并执行分子生成、虚拟筛选与性质预测。
      我会先给出可审阅的方案，经你确认后才动算力。
    </p>

    <div class="welcome-hero__stats" data-testid="agent-context-stats">
      <span class="stat-pill">
        <span class="stat-pill__icon"><AimOutlined /></span>
        <span class="stat-pill__num">{{ stats.targets }}</span>
        <span class="stat-pill__label">靶点</span>
      </span>
      <span class="stat-pill">
        <span class="stat-pill__icon"><ExperimentOutlined /></span>
        <span class="stat-pill__num">{{ stats.proteins }}</span>
        <span class="stat-pill__label">蛋白结构</span>
      </span>
      <span class="stat-pill">
        <span class="stat-pill__icon"><AppstoreOutlined /></span>
        <span class="stat-pill__num">{{ stats.artifacts }}</span>
        <span class="stat-pill__label">结构 / 分子产物</span>
      </span>
      <span v-if="projectLabel" class="stat-pill stat-pill--project">
        <FolderOpenOutlined class="stat-pill__icon" />
        <span class="stat-pill__label">{{ projectLabel }}</span>
      </span>
    </div>

    <div class="welcome-hero__cards">
      <button
        v-for="card in cards"
        :key="card.key"
        type="button"
        class="quick-card"
        :class="`quick-card--${card.tone}`"
        :data-testid="`agent-quick-${card.key}`"
        @click="emit('quick', card.prompt)"
      >
        <span class="quick-card__top">
          <span class="quick-card__icon">
            <component :is="card.icon" />
          </span>
          <span class="quick-card__tag">{{ card.category }}</span>
        </span>
        <span class="quick-card__title">{{ card.title }}</span>
        <span class="quick-card__desc">{{ card.description }}</span>
        <span class="quick-card__arrow"><ArrowRightOutlined /></span>
      </button>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import {
  AimOutlined,
  AppstoreOutlined,
  ArrowRightOutlined,
  ExperimentOutlined,
  FolderOpenOutlined,
  NodeIndexOutlined,
  RadarChartOutlined,
  ThunderboltOutlined
} from '@ant-design/icons-vue'
import type { AgentContext } from '@/api/agent'

const props = withDefaults(
  defineProps<{
    context?: AgentContext | null
  }>(),
  { context: null }
)

const emit = defineEmits<{
  quick: [prompt: string]
}>()

const stats = computed(() => {
  const context = props.context
  let artifacts = context?.recent_artifacts?.length ?? 0
  const summary = context?.artifact_summary
  if (summary && typeof summary === 'object') {
    const numericValues = Object.values(summary).filter((value): value is number => typeof value === 'number')
    if (numericValues.length) {
      artifacts = Math.max(artifacts, numericValues.reduce((sum, value) => sum + value, 0))
    }
  }
  return {
    targets: context?.targets?.length ?? 0,
    proteins: context?.proteins?.length ?? 0,
    artifacts
  }
})

const projectLabel = computed(() => {
  const project = props.context?.project
  if (!project) {
    return ''
  }
  return String(project.name ?? project.label ?? project.title ?? '')
})

const cards = [
  {
    key: 'molecule',
    title: '分子生成与设计',
    description: '基于靶点结构生成候选分子，评估类药性与合成可行性',
    category: '分子设计',
    tone: 'indigo',
    icon: NodeIndexOutlined,
    prompt: '基于当前项目的靶点与蛋白结构，设计一批候选分子并评估其类药性。'
  },
  {
    key: 'screening',
    title: '虚拟筛选',
    description: '从化合物库中筛选高亲和力分子，输出排序与依据',
    category: '虚拟筛选',
    tone: 'teal',
    icon: RadarChartOutlined,
    prompt: '对当前项目的靶点进行虚拟筛选，从化合物库中挑选高亲和力候选并排序。'
  },
  {
    key: 'admet',
    title: '亲和力与 ADMET',
    description: '预测结合亲和力、ADMET 性质并标记风险项',
    category: '性质预测',
    tone: 'amber',
    icon: ThunderboltOutlined,
    prompt: '预测当前候选分子的结合亲和力与 ADMET 性质，重点标出高风险指标。'
  },
  {
    key: 'structure',
    title: '结构与口袋分析',
    description: '解析蛋白结构，识别潜在结合口袋并说明可用性',
    category: '结构解析',
    tone: 'violet',
    icon: ExperimentOutlined,
    prompt: '分析当前项目的蛋白结构，识别潜在结合口袋并说明后续可执行的建模步骤。'
  }
] as const
</script>

<style scoped lang="less">
.welcome-hero {
  position: relative;
  max-width: 720px;
  margin: 0 auto;
  padding: 52px 8px 24px;
  text-align: center;
}

.welcome-hero__halo {
  position: absolute;
  top: -20px;
  left: 50%;
  width: 420px;
  height: 260px;
  background:
    radial-gradient(circle at 35% 40%, color-mix(in srgb, @accent-color 13%, transparent), transparent 62%),
    radial-gradient(circle at 68% 30%, color-mix(in srgb, @chart-5 10%, transparent), transparent 58%);
  filter: blur(8px);
  transform: translateX(-50%);
  pointer-events: none;
}

.welcome-hero__brand {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}

.welcome-hero__logo {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border: 1px solid @accent-color-border;
  border-radius: 7px;
  background: linear-gradient(145deg, @accent-color-light, color-mix(in srgb, @chart-5 16%, transparent));
}

.welcome-hero__logo-core {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: linear-gradient(135deg, @accent-color, @chart-5);
  box-shadow: 0 0 8px color-mix(in srgb, @accent-color 55%, transparent);
}

.welcome-hero__eyebrow {
  color: @text-tertiary;
  font-family: @font-family-mono;
  font-size: 9px;
  letter-spacing: 0.14em;
}

.welcome-hero__title {
  position: relative;
  margin: 0 0 10px;
  color: @text-primary;
  font-size: 27px;
  font-weight: @font-weight-semibold;
  letter-spacing: -0.02em;
  line-height: @line-height-tight;
}

.welcome-hero__title-accent {
  background: linear-gradient(100deg, @accent-color 0%, @chart-5 72%);
  background-clip: text;
  -webkit-background-clip: text;
  color: transparent;
}

.welcome-hero__desc {
  position: relative;
  max-width: 520px;
  margin: 0 auto;
  color: @text-secondary;
  font-size: @font-size-xs;
  line-height: @line-height-loose;
}

.welcome-hero__stats {
  position: relative;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: center;
  gap: 7px;
  margin-top: 18px;
}

.stat-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 9px 3px 6px;
  border: 1px solid @border-color;
  border-radius: 999px;
  background: @bg-surface;
  color: @text-secondary;
  font-size: 10px;
  line-height: 17px;
  box-shadow: @shadow-sm;

  &--project {
    padding-left: 9px;
    border-style: dashed;
    color: @text-tertiary;
  }
}

.stat-pill__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
  border-radius: 50%;
  background: @accent-color-light;
  color: @accent-color;
  font-size: 9px;
}

.stat-pill__num {
  color: @text-primary;
  font-family: @font-family-mono;
  font-weight: @font-weight-semibold;
}

.stat-pill__label {
  color: @text-tertiary;
}

.welcome-hero__cards {
  position: relative;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  margin-top: 30px;
  text-align: left;
}

.quick-card {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 13px 14px 14px;
  border: 1px solid @border-color;
  border-radius: @border-radius-lg;
  background: @bg-surface;
  color: inherit;
  text-align: left;
  cursor: pointer;
  overflow: hidden;
  transition: transform @transition-base, border-color @transition-base, box-shadow @transition-base;

  &::after {
    position: absolute;
    top: -38px;
    right: -32px;
    width: 96px;
    height: 96px;
    border-radius: 50%;
    content: '';
    opacity: 0.55;
    transition: opacity @transition-base;
  }

  &:hover {
    transform: translateY(-2px);
    border-color: @accent-color-border;
    box-shadow: @shadow-md;

    &::after {
      opacity: 1;
    }

    .quick-card__arrow {
      opacity: 1;
      transform: translateX(0);
    }
  }

  &--indigo::after {
    background: radial-gradient(circle, color-mix(in srgb, @accent-color 14%, transparent), transparent 68%);
  }

  &--teal::after {
    background: radial-gradient(circle, fade(@success-color, 13%), transparent 68%);
  }

  &--amber::after {
    background: radial-gradient(circle, fade(@warning-color, 14%), transparent 68%);
  }

  &--violet::after {
    background: radial-gradient(circle, color-mix(in srgb, @chart-5 13%, transparent), transparent 68%);
  }
}

.quick-card__top {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.quick-card__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: 8px;
  background: @accent-color-light;
  color: @accent-color;
  font-size: 12px;

  .quick-card--teal & {
    background: @success-color-light;
    color: @success-color;
  }

  .quick-card--amber & {
    background: @warning-color-light;
    color: @warning-color;
  }

  .quick-card--violet & {
    background: color-mix(in srgb, @chart-5 12%, transparent);
    color: @chart-5;
  }
}

.quick-card__tag {
  padding: 0 6px;
  border-radius: 999px;
  background: @bg-hover;
  color: @text-tertiary;
  font-size: 9px;
  line-height: 16px;
}

.quick-card__title {
  margin-top: 2px;
  color: @text-primary;
  font-size: @font-size-xs;
  font-weight: @font-weight-semibold;
}

.quick-card__desc {
  color: @text-tertiary;
  font-size: 10px;
  line-height: @line-height-base;
}

.quick-card__arrow {
  position: absolute;
  right: 12px;
  bottom: 12px;
  color: @accent-color;
  font-size: 10px;
  opacity: 0;
  transform: translateX(-4px);
  transition: all @transition-base;
}

@media (max-width: 720px) {
  .welcome-hero {
    padding-top: 34px;
  }

  .welcome-hero__title {
    font-size: 22px;
  }

  .welcome-hero__cards {
    grid-template-columns: 1fr;
  }
}

@media (prefers-reduced-motion: reduce) {
  .quick-card,
  .quick-card__arrow {
    transition: none;
  }
}
</style>