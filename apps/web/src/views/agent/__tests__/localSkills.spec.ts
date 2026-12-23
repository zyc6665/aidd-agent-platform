import { beforeEach, describe, expect, it } from 'vitest'
import {
  LOCAL_SKILLS_STORAGE_KEY,
  MAX_INLINE_SKILLS,
  MAX_INLINE_SKILLS_TOTAL_CHARS,
  MAX_SKILL_CHARS,
  enabledInlineSkills,
  loadLocalSkills,
  normalizeSkillName,
  parseSkillMarkdown,
  saveLocalSkills,
  serializeSkillMarkdown,
  type LocalSkill
} from '../localSkills'

function makeSkill(overrides: Partial<LocalSkill> = {}): LocalSkill {
  return {
    id: 'skill-1',
    name: 'lead-opt',
    title: '先导优化',
    content: '先清点证据，再优化。',
    enabled: true,
    updatedAt: 1,
    ...overrides
  }
}

describe('agent 本地技能库 localSkills', () => {
  beforeEach(() => {
    window.localStorage.clear()
  })

  it('规范化技能标识并解析 / 序列化 SKILL.md frontmatter', () => {
    expect(normalizeSkillName('  Lead Optimization! ')).toBe('lead-optimization')
    expect(normalizeSkillName('###')).toBe('')

    const parsed = parseSkillMarkdown(
      '---\nname: lead-opt\ntitle: 先导化合物优化\n---\n\n## 步骤\n先做证据清点。',
      'fallback'
    )
    expect(parsed.name).toBe('lead-opt')
    expect(parsed.title).toBe('先导化合物优化')
    expect(parsed.content).toContain('先做证据清点')
    expect(parsed.content.startsWith('---')).toBe(false)

    const noFrontmatter = parseSkillMarkdown('纯正文方法论', 'File Name.md')
    expect(noFrontmatter.name).toBe('file-namemd')
    expect(noFrontmatter.content).toBe('纯正文方法论')

    const md = serializeSkillMarkdown({ name: 'admet-review', title: 'ADMET 复核', content: '正文' })
    expect(md).toContain('name: admet-review')
    expect(md).toContain('title: ADMET 复核')
    expect(md).toContain('正文')
  })

  it('存取 localStorage 并忽略损坏数据与重复名称', () => {
    expect(loadLocalSkills()).toEqual([])

    window.localStorage.setItem(LOCAL_SKILLS_STORAGE_KEY, '{not-json')
    expect(loadLocalSkills()).toEqual([])

    expect(saveLocalSkills([makeSkill(), makeSkill({ id: 'skill-2', title: '重复' })])).toBe(true)
    const loaded = loadLocalSkills()
    expect(loaded).toHaveLength(1)
    expect(loaded[0]?.name).toBe('lead-opt')
  })

  it('enabledInlineSkills 只取启用项，并按数量 / 单条 / 总计上限裁剪', () => {
    expect(enabledInlineSkills([makeSkill({ enabled: false })])).toEqual([])

    const many = Array.from({ length: 6 }, (_, index) =>
      makeSkill({ id: `s-${index}`, name: `skill-${index}`, content: `body-${index}` })
    )
    expect(enabledInlineSkills(many)).toHaveLength(MAX_INLINE_SKILLS)

    const long = enabledInlineSkills([makeSkill({ content: 'x'.repeat(MAX_SKILL_CHARS + 100) })])
    expect(long).toHaveLength(1)
    expect(long[0]?.content).toHaveLength(MAX_SKILL_CHARS)

    const capped = enabledInlineSkills([
      makeSkill({ id: 'a', name: 'a ', content: 'x'.repeat(5000) }),
      makeSkill({ id: 'b', name: 'b', content: 'y'.repeat(5000) }),
      makeSkill({ id: 'c', name: 'c', content: 'z'.repeat(100) })
    ])
    expect(capped.map((item) => item.name)).toEqual(['a', 'b'])
    expect(capped[1]?.content).toHaveLength(MAX_INLINE_SKILLS_TOTAL_CHARS - 5000)
  })
})
