<template>
  <div class="home-page">
    <!-- 报头：品牌与最小导航，不再是居中的 badge + 大标题 -->
    <header class="masthead">
      <router-link to="/" class="masthead-brand">{{ PLATFORM_SHORT_NAME }}</router-link>
      <nav class="masthead-nav">
        <router-link to="/tools">{{ t('nav.tools') }}</router-link>
        <router-link to="/login">{{ t('nav.login') }}</router-link>
      </nav>
    </header>

    <!-- 首屏：左对齐标题 + 右侧事实栏 -->
    <section class="lede">
      <div class="lede-main">
        <p class="eyebrow">{{ t('home.eyebrow') }}</p>
        <h1 class="headline">{{ t('home.headline') }}</h1>
        <p class="lede-text">{{ t('home.lead') }}</p>
        <div class="lede-actions">
          <a-button type="primary" size="large" @click="$router.push('/login')">
            {{ t('home.actions.primary') }}
          </a-button>
          <router-link to="/tools" class="action-link">
            {{ t('home.actions.secondary') }}
          </router-link>
        </div>
      </div>

      <dl class="facts">
        <div v-for="key in factKeys" :key="key" class="fact">
          <dt>{{ t(`home.facts.${key}.label`) }}</dt>
          <dd>{{ t(`home.facts.${key}.value`) }}</dd>
        </div>
      </dl>

      <!-- 图 1：候选库收敛到少数先导的示意线稿 -->
      <figure class="lede-figure">
        <svg class="figure-art" viewBox="0 0 740 200" preserveAspectRatio="xMinYMid meet" aria-hidden="true" focusable="false">
          <ellipse class="art-dash" cx="168" cy="100" rx="132" ry="78" />
          <path class="art-line" d="M120 70 L146 85 L146 115 L120 130 L94 115 L94 85 Z" />
          <path class="art-line" d="M172 70 L198 85 L198 115 L172 130 L146 115 L146 85 Z" />
          <path class="art-line" d="M198 100 L236 100 L262 78" />
          <path class="art-line" d="M94 100 L62 100" />
          <circle class="art-atom" cx="262" cy="78" r="5" />
          <circle class="art-atom-muted" cx="62" cy="100" r="4" />
          <path class="art-arrow" d="M318 100 L392 100 M384 92 L392 100 L384 108" />
          <circle
            v-for="dot in libraryDots"
            :key="dot.id"
            :cx="dot.x"
            :cy="dot.y"
            :r="dot.picked ? 5 : 3"
            :class="dot.picked ? 'art-dot-picked' : 'art-dot'"
          />
        </svg>
        <figcaption class="figure-caption">{{ t('home.figure.caption') }}</figcaption>
      </figure>
    </section>

    <!-- 01 流程：纵向编号清单 -->
    <section class="chapter">
      <div class="chapter-head">
        <span class="chapter-index">01</span>
        <h2>{{ t('home.pipeline.title') }}</h2>
        <p>{{ t('home.pipeline.desc') }}</p>
      </div>
      <ol class="steps">
        <li v-for="step in pipelineSteps" :key="step.key" class="step">
          <span class="step-index">{{ step.no }}</span>
          <div class="step-body">
            <h3 class="step-title">
              <StepGlyph :name="step.key" class="step-glyph" />
              <span>{{ t(`home.pipeline.items.${step.key}.title`) }}</span>
            </h3>
            <p>{{ t(`home.pipeline.items.${step.key}.desc`) }}</p>
          </div>
        </li>
      </ol>
    </section>

    <!-- 02 底座：标题与说明左右分栏 -->
    <section class="chapter">
      <div class="chapter-head">
        <span class="chapter-index">02</span>
        <h2>{{ t('home.foundation.title') }}</h2>
        <p>{{ t('home.foundation.desc') }}</p>
      </div>
      <div class="pillars">
        <article v-for="key in pillarKeys" :key="key" class="pillar">
          <h3 class="pillar-title">
            <StepGlyph :name="key" class="pillar-glyph" />
            <span>{{ t(`home.foundation.items.${key}.title`) }}</span>
          </h3>
          <p>{{ t(`home.foundation.items.${key}.desc`) }}</p>
        </article>
      </div>
    </section>

    <!-- 03 规格：定义列表 -->
    <section class="chapter">
      <div class="chapter-head">
        <span class="chapter-index">03</span>
        <h2>{{ t('home.specs.title') }}</h2>
        <p>{{ t('home.specs.desc') }}</p>
      </div>
      <dl class="spec-list">
        <div v-for="key in specKeys" :key="key" class="spec-row">
          <dt>{{ t(`home.specs.items.${key}.label`) }}</dt>
          <dd>{{ t(`home.specs.items.${key}.value`) }}</dd>
        </div>
      </dl>
    </section>

    <!-- 收尾：左文右操作 -->
    <section class="closing">
      <div class="closing-text">
        <h2>{{ t('home.closing.title') }}</h2>
        <p>{{ t('home.closing.desc') }}</p>
      </div>
      <div class="closing-actions">
        <a-button type="primary" size="large" @click="$router.push('/login')">
          {{ t('home.closing.primary') }}
        </a-button>
        <router-link to="/tools" class="action-link">
          {{ t('home.closing.secondary') }}
        </router-link>
      </div>
    </section>

    <footer class="footer">
      <div class="footer-inner">
        <span class="footer-brand">{{ PLATFORM_NAME }}</span>
        <nav class="footer-nav">
          <router-link to="/tools">{{ t('nav.tools') }}</router-link>
          <router-link to="/design">{{ t('nav.designFlow') }}</router-link>
          <router-link to="/login">{{ t('nav.login') }}</router-link>
        </nav>
        <span class="footer-copy">{{ buildCopyright(year) }}</span>
      </div>
    </footer>
  </div>
</template>

<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { buildCopyright, PLATFORM_NAME, PLATFORM_SHORT_NAME } from '@/config/brand'
import StepGlyph from './StepGlyph.vue'

const { t } = useI18n()
const year = new Date().getFullYear()

// 图 1 右侧的候选库点阵：12 列 × 4 行，其中 3 个被标成入选
const PICKED_DOT_INDEXES = [5, 19, 41]
const libraryDots = Array.from({ length: 48 }, (_, index) => ({
  id: index,
  x: 420 + (index % 12) * 26,
  y: 52 + Math.floor(index / 12) * 30,
  picked: PICKED_DOT_INDEXES.includes(index)
}))

const factKeys = ['deployment', 'trace', 'scheduling']

const pipelineSteps = [
  { key: 'pocket', no: '01' },
  { key: 'candidates', no: '02' },
  { key: 'binding', no: '03' },
  { key: 'properties', no: '04' },
  { key: 'optimization', no: '05' },
]

const pillarKeys = ['traceable', 'orchestrated', 'governed']

const specKeys = ['deployment', 'tooling', 'results', 'access']
</script>

<style scoped lang="less">
@import '@/assets/styles/variables.less';

// ── 版心与通用原子 ──
.wrap() {
  max-width: @container-xxl;
  margin: 0 auto;
  padding-left: @spacing-xl;
  padding-right: @spacing-xl;

  @media (max-width: @screen-sm) {
    padding-left: @spacing-lg;
    padding-right: @spacing-lg;
  }
}

.mono-label() {
  font-family: @font-family-mono;
  font-size: @font-size-xs;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: @text-tertiary;
}

.home-page {
  background: @bg-body;
  color: @text-primary;
}

// ── 报头 ──
.masthead {
  .wrap();
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: @spacing-lg;
  padding-top: @spacing-lg;
  padding-bottom: @spacing-md;
  border-bottom: 1px solid @border-color;
}

.masthead-brand {
  font-family: @font-family-mono;
  font-size: @font-size-sm;
  letter-spacing: 0.08em;
  color: @text-primary;
  text-decoration: none;
}

.masthead-nav {
  display: flex;
  gap: @spacing-lg;

  a {
    font-size: @font-size-sm;
    color: @text-secondary;
    text-decoration: none;
    transition: color @transition-fast;

    &:hover {
      color: @text-primary;
    }
  }
}

// ── 首屏 ──
.lede {
  .wrap();
  display: grid;
  grid-template-columns: minmax(0, 7fr) minmax(0, 4fr);
  gap: @spacing-xxl;
  align-items: end;
  padding-top: 96px;
  padding-bottom: @spacing-xxl;
  border-bottom: 1px solid @border-color;

  @media (max-width: @screen-lg) {
    grid-template-columns: minmax(0, 1fr);
    gap: @spacing-xl;
    align-items: start;
    padding-top: @spacing-xxl;
  }
}

.eyebrow {
  .mono-label();
  margin: 0 0 @spacing-lg;
}

.headline {
  font-size: clamp(2.25rem, 5vw, 3.75rem);
  font-weight: @font-weight-bold;
  line-height: 1.12;
  letter-spacing: -0.02em;
  margin: 0 0 @spacing-lg;
  // 词条里用换行做了语义断行，避免窄屏把关键词拆开
  white-space: pre-line;
  text-wrap: balance;

  @media (max-width: @screen-sm) {
    font-size: clamp(1.75rem, 8vw, 2.25rem);
    line-height: 1.2;
  }
}

.lede-text {
  font-size: @font-size-lg;
  line-height: @line-height-loose;
  color: @text-secondary;
  max-width: 520px;
  margin: 0 0 @spacing-xl;
  text-wrap: pretty;
}

.lede-actions {
  display: flex;
  align-items: center;
  gap: @spacing-lg;
  flex-wrap: wrap;
}

.action-link {
  font-size: @font-size-sm;
  color: @text-secondary;
  text-decoration: none;
  border-bottom: 1px solid @border-color-hover;
  padding-bottom: 2px;
  transition: color @transition-fast, border-color @transition-fast;

  &:hover {
    color: @text-primary;
    border-color: @accent-color-border;
  }
}

.facts {
  margin: 0;
  border-top: 1px solid @border-strong;
}

.fact {
  display: grid;
  grid-template-columns: 72px minmax(0, 1fr);
  gap: @spacing-md;
  padding: @spacing-md 0;
  border-bottom: 1px solid @border-color;

  dt {
    .mono-label();
    padding-top: 2px;
  }

  dd {
    margin: 0;
    font-size: @font-size-sm;
    line-height: @line-height-base;
    color: @text-secondary;
  }
}

// ── 首屏示意图 ──
.lede-figure {
  grid-column: 1 / -1;
  margin: 0;
  padding-top: @spacing-xl;
  border-top: 1px solid @border-color;
}

.figure-art {
  display: block;
  width: 100%;
  height: auto;
  max-height: 220px;
}

.art-line {
  fill: none;
  stroke: @text-tertiary;
  stroke-width: 1.5;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.art-dash {
  fill: none;
  stroke: @border-strong;
  stroke-width: 1.5;
  stroke-dasharray: 5 5;
}

.art-arrow {
  fill: none;
  stroke: @text-tertiary;
  stroke-width: 1.5;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.art-atom {
  fill: @accent-color;
}

.art-atom-muted {
  fill: @text-tertiary;
}

.art-dot {
  fill: @text-tertiary;
}

.art-dot-picked {
  fill: @accent-color;
}

.figure-caption {
  margin-top: @spacing-md;
  font-family: @font-family-mono;
  font-size: @font-size-xs;
  letter-spacing: 0.04em;
  color: @text-tertiary;
}

// ── 章节：左标题右内容 ──
.chapter {
  .wrap();
  display: grid;
  grid-template-columns: minmax(0, 4fr) minmax(0, 8fr);
  gap: @spacing-xxl;
  padding-top: @spacing-xxl;
  padding-bottom: @spacing-xxl;
  border-bottom: 1px solid @border-color;

  @media (max-width: @screen-lg) {
    grid-template-columns: minmax(0, 1fr);
    gap: @spacing-xl;
  }
}

.chapter-head {
  align-self: start;

  @media (min-width: (@screen-lg + 1)) {
    position: sticky;
    top: @spacing-xl;
  }

  h2 {
    font-size: @font-size-xxl;
    font-weight: @font-weight-semibold;
    letter-spacing: -0.01em;
    text-wrap: balance;
    margin: 0 0 @spacing-sm;
  }

  p {
    font-size: @font-size-sm;
    line-height: @line-height-loose;
    color: @text-secondary;
    max-width: 320px;
    margin: 0;
    text-wrap: pretty;
  }
}

.chapter-index {
  display: block;
  .mono-label();
  color: @accent-color;
  margin-bottom: @spacing-md;
}

// ── 01 流程清单 ──
.steps {
  list-style: none;
  margin: 0;
  padding: 0;
}

.step {
  display: grid;
  grid-template-columns: 56px minmax(0, 1fr);
  gap: @spacing-lg;
  padding: @spacing-lg 0;
  border-top: 1px solid @border-color;

  &:last-child {
    border-bottom: 1px solid @border-color;
  }

  @media (max-width: @screen-sm) {
    grid-template-columns: 40px minmax(0, 1fr);
    gap: @spacing-md;
  }
}

.step-title {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
}

.step-glyph {
  flex-shrink: 0;
}

.step-index {
  font-family: @font-family-mono;
  font-size: @font-size-sm;
  color: @text-tertiary;
  padding-top: 3px;
}

.step-body {
  h3 {
    font-size: @font-size-lg;
    font-weight: @font-weight-semibold;
    margin: 0 0 @spacing-xs;
  }

  p {
    font-size: @font-size-sm;
    line-height: @line-height-loose;
    color: @text-secondary;
    max-width: 60ch;
    margin: 0;
  }
}

// ── 02 底座 ──
.pillar {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 2fr);
  gap: @spacing-lg;
  padding: @spacing-lg 0;
  border-top: 1px solid @border-color;

  &:last-child {
    border-bottom: 1px solid @border-color;
  }

  @media (max-width: @screen-sm) {
    grid-template-columns: minmax(0, 1fr);
    gap: @spacing-xs;
  }

  h3 {
    font-size: @font-size-md;
    font-weight: @font-weight-semibold;
    margin: 0;
  }

  p {
    font-size: @font-size-sm;
    line-height: @line-height-loose;
    color: @text-secondary;
    margin: 0;
  }
}

.pillar-title {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
}

.pillar-glyph {
  flex-shrink: 0;
}

// ── 03 规格表 ──
.spec-list {
  margin: 0;
}

.spec-row {
  display: grid;
  grid-template-columns: 160px minmax(0, 1fr);
  gap: @spacing-lg;
  padding: @spacing-md 0;
  border-top: 1px solid @border-color;

  &:last-child {
    border-bottom: 1px solid @border-color;
  }

  @media (max-width: @screen-sm) {
    grid-template-columns: minmax(0, 1fr);
    gap: @spacing-xs;
  }

  dt {
    .mono-label();
    padding-top: 2px;
  }

  dd {
    margin: 0;
    font-size: @font-size-sm;
    line-height: @line-height-loose;
    color: @text-secondary;
  }
}

// ── 收尾 ──
.closing {
  .wrap();
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: @spacing-xl;
  flex-wrap: wrap;
  padding-top: @spacing-xxl;
  padding-bottom: @spacing-xxl;

  h2 {
    font-size: @font-size-xxl;
    font-weight: @font-weight-semibold;
    letter-spacing: -0.01em;
    text-wrap: balance;
    margin: 0 0 @spacing-sm;
  }

  p {
    font-size: @font-size-sm;
    line-height: @line-height-loose;
    color: @text-secondary;
    max-width: 460px;
    margin: 0;
    text-wrap: pretty;
  }
}

.closing-actions {
  display: flex;
  align-items: center;
  gap: @spacing-lg;
  flex-wrap: wrap;
}

// ── 页脚 ──
.footer {
  border-top: 1px solid @border-color;
}

.footer-inner {
  .wrap();
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: @spacing-md;
  flex-wrap: wrap;
  padding-top: @spacing-lg;
  padding-bottom: @spacing-lg;
}

.footer-brand {
  font-size: @font-size-sm;
  font-weight: @font-weight-semibold;
  color: @text-primary;
}

.footer-nav {
  display: flex;
  gap: @spacing-lg;

  a {
    font-size: @font-size-sm;
    color: @text-secondary;
    text-decoration: none;

    &:hover {
      color: @text-primary;
    }
  }
}

.footer-copy {
  font-family: @font-family-mono;
  font-size: @font-size-xs;
  color: @text-tertiary;
}

// ── 减动效 ──
@media (prefers-reduced-motion: reduce) {
  * {
    animation: none !important;
    transition: none !important;
  }
}
</style>
