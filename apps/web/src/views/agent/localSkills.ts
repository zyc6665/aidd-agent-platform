/**
 * 本地技能库：技能仅保存在浏览器 localStorage，随消息以 `inline_skills` 透传后端
 * 本轮注入（后端不落库）。与后端 `plan.sanitize_inline_skills` 保持相同的数量与
 * 长度上限，避免前端显示与后端截断不一致。
 */

export interface LocalSkill {
  id: string
  name: string
  title: string
  content: string
  enabled: boolean
  updatedAt: number
}

export interface InlineSkillPayload {
  name: string
  content: string
}

export const LOCAL_SKILLS_STORAGE_KEY = 'aidd.agent.local_skills.v1'
export const MAX_INLINE_SKILLS = 3
export const MAX_SKILL_CHARS = 6000
export const MAX_INLINE_SKILLS_TOTAL_CHARS = 8000
export const SKILL_NAME_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/

function storageOrNull(): Storage | null {
  try {
    if (typeof window === 'undefined' || !window.localStorage) {
      return null
    }
    return window.localStorage
  } catch {
    return null
  }
}

export function normalizeSkillName(raw: unknown): string {
  const text = String(raw ?? '').trim().toLowerCase()
  const slug = text
    .replace(/[\s]+/g, '-')
    .replace(/[^a-z0-9_-]/g, '')
    .replace(/-+/g, '-')
    .replace(/^[-_]+|[-_]+$/g, '')
  return slug.slice(0, 64)
}

export function createSkillId(): string {
  return `skill-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
}

function normalizeStoredSkill(raw: unknown): LocalSkill | null {
  if (!raw || typeof raw !== 'object') {
    return null
  }
  const item = raw as Partial<LocalSkill>
  const name = normalizeSkillName(item.name)
  const content = String(item.content ?? '').trim()
  if (!name || !content) {
    return null
  }
  return {
    id: String(item.id || createSkillId()),
    name,
    title: String(item.title ?? '').trim(),
    content,
    enabled: item.enabled === true,
    updatedAt: typeof item.updatedAt === 'number' ? item.updatedAt : Date.now()
  }
}

export function loadLocalSkills(storage: Storage | null = storageOrNull()): LocalSkill[] {
  if (!storage) {
    return []
  }
  try {
    const raw = storage.getItem(LOCAL_SKILLS_STORAGE_KEY)
    if (!raw) {
      return []
    }
    const parsed = JSON.parse(raw)
    if (!Array.isArray(parsed)) {
      return []
    }
    const result: LocalSkill[] = []
    const seen = new Set<string>()
    for (const item of parsed) {
      const skill = normalizeStoredSkill(item)
      if (!skill || seen.has(skill.name)) {
        continue
      }
      seen.add(skill.name)
      result.push(skill)
    }
    return result
  } catch {
    return []
  }
}

export function saveLocalSkills(
  skills: LocalSkill[],
  storage: Storage | null = storageOrNull()
): boolean {
  if (!storage) {
    return false
  }
  try {
    storage.setItem(LOCAL_SKILLS_STORAGE_KEY, JSON.stringify(skills))
    return true
  } catch {
    return false
  }
}

/** 已启用的技能 → 请求体 `inline_skills`（按上限裁剪，空值不返回）。 */
export function enabledInlineSkills(skills: LocalSkill[]): InlineSkillPayload[] {
  const result: InlineSkillPayload[] = []
  const seen = new Set<string>()
  let total = 0
  for (const skill of skills) {
    if (!skill.enabled) {
      continue
    }
    if (result.length >= MAX_INLINE_SKILLS) {
      break
    }
    const name = normalizeSkillName(skill.name)
    const content = String(skill.content ?? '').trim()
    if (!name || !content || seen.has(name)) {
      continue
    }
    const remaining = MAX_INLINE_SKILLS_TOTAL_CHARS - total
    if (remaining <= 0) {
      break
    }
    const clipped = content.slice(0, Math.min(MAX_SKILL_CHARS, remaining))
    seen.add(name)
    total += clipped.length
    result.push({ name, content: clipped })
  }
  return result
}

/** 解析导入的 SKILL.md：frontmatter 取 name/title，正文作为 content。 */
export function parseSkillMarkdown(
  text: string,
  fallbackName = ''
): { name: string; title: string; content: string } {
  const raw = String(text ?? '')
  let body = raw.trim()
  let metaName = ''
  let metaTitle = ''
  const match = raw.match(/^---\s*\r?\n([\s\S]*?)\r?\n---\s*\r?\n?/)
  if (match) {
    const header = match[1] ?? ''
    for (const line of header.split(/\r?\n/)) {
      const kv = line.match(/^\s*([A-Za-z_][\w-]*)\s*:\s*(.*)\s*$/)
      if (!kv) {
        continue
      }
      const key = (kv[1] ?? '').toLowerCase()
      const value = (kv[2] ?? '').trim().replace(/^['"]|['"]$/g, '')
      if (key === 'name') {
        metaName = value
      } else if (key === 'title') {
        metaTitle = value
      }
    }
    body = raw.slice(match[0].length).trim()
  }
  const name = normalizeSkillName(metaName || fallbackName || metaTitle || 'skill')
  const title = metaTitle || name
  return { name, title, content: body || raw.trim() }
}

export function serializeSkillMarkdown(skill: Pick<LocalSkill, 'name' | 'title' | 'content'>): string {
  const lines = ['---', `name: ${skill.name}`]
  if (skill.title) {
    lines.push(`title: ${skill.title}`)
  }
  lines.push('---', '', skill.content.trim(), '')
  return lines.join('\n')
}
