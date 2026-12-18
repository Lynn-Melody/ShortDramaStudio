import type { ReviewDecision, ReviewItem, ReviewKind, ReviewSummary } from '../api'

export const KIND_LABELS: Record<ReviewKind, string> = {
  series_story: '全剧故事定稿',
  character_front: '人物正面基准',
  image_review_override: '成图审核裁决',
}

export const DECISION_LABELS: Record<ReviewDecision, string> = {
  approve: '通过',
  revise: '定向退回',
  force_adopt: '强制采用',
  redo: '退回重做',
  keep_blocked: '保持阻塞',
}

export const COMMENT_MAX = 2000
export const COST_NOTE = '将产生新的生成费用'
export const PAUSED_NOTE = '项目已暂停，结论将在继续后生效'

const COMMENT_REQUIRED: readonly ReviewDecision[] = ['revise', 'redo']

export function needsComment(decision: ReviewDecision) {
  return COMMENT_REQUIRED.includes(decision)
}

/** Mirror the server rules so an obviously invalid decision is caught before the request. */
export function validateDecision(decision: ReviewDecision, comment: string): string | null {
  const text = comment.trim()
  if (needsComment(decision) && !text) return `「${DECISION_LABELS[decision]}」必须填写意见`
  if (text.length > COMMENT_MAX) return `意见不能超过 ${COMMENT_MAX} 字`
  return null
}

const CONFLICTS: Record<string, string> = {
  review_decided: '这项审核已有其他结论，页面已刷新为最新状态。',
  review_stale: '审核对象已更新或不再等待审核，页面已刷新为最新状态。',
  review_decision_invalid: '当前审核不允许这个结论，请重新选择。',
  review_comment_required: '这个结论必须填写意见。',
  review_comment_too_long: `意见不能超过 ${COMMENT_MAX} 字。`,
}

export function conflictMessage(code: string | undefined) {
  return code ? CONFLICTS[code] : undefined
}

export type BadgeTone = 'none' | 'pending' | 'overdue'

export function badgeTone(summary: Pick<ReviewSummary, 'pendingCount' | 'overdueCount'> | undefined): BadgeTone {
  if (!summary || summary.pendingCount <= 0) return 'none'
  return summary.overdueCount > 0 ? 'overdue' : 'pending'
}

export function badgeText(count: number) {
  return count > 99 ? '99+' : String(count)
}

/** Waiting time in whole minutes, hours or days. */
export function formatWait(createdAt: string, now: number) {
  const minutes = Math.max(0, Math.floor((now - Date.parse(createdAt)) / 60000))
  if (minutes < 1) return '刚刚'
  if (minutes < 60) return `${minutes} 分钟`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return minutes % 60 ? `${hours} 小时 ${minutes % 60} 分` : `${hours} 小时`
  const days = Math.floor(hours / 24)
  return hours % 24 ? `${days} 天 ${hours % 24} 小时` : `${days} 天`
}

export function itemLocation(item: Pick<ReviewItem, 'episodeNumber' | 'shotNumber'>) {
  const parts: string[] = []
  if (item.episodeNumber !== null) parts.push(`第 ${item.episodeNumber} 集`)
  if (item.shotNumber !== null) parts.push(`第 ${item.shotNumber} 镜`)
  return parts.join(' ')
}

/** The item to show after the current one is decided: the next in line, else the one before it. */
export function nextReviewId(list: readonly { id: string }[], currentId: string): string | null {
  const index = list.findIndex(item => item.id === currentId)
  if (index < 0) return list[0]?.id ?? null
  return (list[index + 1] ?? list[index - 1])?.id ?? null
}

const KEY_LABELS: Record<string, string> = {
  title: '标题', name: '名称', logline: '一句话梗概', synopsis: '梗概', summary: '概述', genre: '类型',
  tone: '基调', theme: '主题', world: '世界观', setting: '设定', characters: '角色', character: '角色',
  episodes: '分集大纲', episode: '分集', outline: '大纲', outlines: '大纲', number: '集号', description: '描述',
  role: '定位', arc: '人物弧光', goal: '目标', conflict: '冲突', hook: '钩子', beats: '情节节点',
  verdict: '结论', issues: '问题', issue: '问题', reason: '原因', reasons: '原因', comment: '意见',
  severity: '严重程度', passed: '是否通过', approved: '是否通过', round: '轮次', decision: '结论',
  profile: '人物设定', view: '视图', criterion: '验收项', acceptance: '验收要求', attempt: '次序', source: '来源',
  kind: '类型', uploadId: '图片编号', quote: '引用', voiceDescription: '声线',
}

/** Known enum values the reviewers and the platform write, shown in Chinese. */
const VALUE_LABELS: Record<string, string> = {
  pass: '通过', revise: '返工', reject: '否决', approve: '通过', redo: '退回重做', force_adopt: '强制采用',
  keep_blocked: '保持阻塞', upstream_conflict: '上游冲突', image_review: 'AI 成图审核', human: '人工审核',
  human_review: '人工审核', all: '全部视图', front: '正面', side: '侧面', back: '背面', overview: '全貌',
  reverse: '反向', frame: '首帧', minor: '轻微', major: '严重', critical: '致命',
  series_story: '全剧故事定稿', character_front: '人物正面基准', image_review_override: '成图审核裁决',
}
const ENUM_KEYS = new Set(['decision', 'verdict', 'source', 'view', 'severity', 'kind'])

/** A readable label for a JSON key: known keys get a Chinese name, others are spaced out from camelCase or snake_case. */
export function humanizeKey(key: string) {
  const known = KEY_LABELS[key] ?? KEY_LABELS[key.toLowerCase()]
  if (known) return known
  return key.replace(/[_-]+/g, ' ').replace(/([a-z0-9])([A-Z])/g, '$1 $2').trim() || key
}

export type JsonNode =
  | { kind: 'text'; text: string }
  | { kind: 'list'; items: JsonNode[] }
  | { kind: 'fields'; fields: { key: string; label: string; value: JsonNode }[] }

const MAX_DEPTH = 8

/** Turn free-form JSON into a small render tree; anything unexpected becomes text rather than failing. */
export function jsonTree(value: unknown, depth = 0): JsonNode {
  if (value === null || value === undefined) return { kind: 'text', text: '—' }
  if (typeof value === 'boolean') return { kind: 'text', text: value ? '是' : '否' }
  if (typeof value !== 'object') return { kind: 'text', text: String(value) }
  if (depth >= MAX_DEPTH) return { kind: 'text', text: JSON.stringify(value) }
  if (Array.isArray(value)) {
    if (!value.length) return { kind: 'text', text: '无' }
    return { kind: 'list', items: value.map(item => jsonTree(item, depth + 1)) }
  }
  return {
    kind: 'fields',
    fields: Object.entries(value as Record<string, unknown>).map(([key, item]) => ({
      key, label: humanizeKey(key),
      value: typeof item === 'string' && ENUM_KEYS.has(key) && VALUE_LABELS[item]
        ? { kind: 'text', text: VALUE_LABELS[item] } : jsonTree(item, depth + 1),
    })),
  }
}

/** Put the title and world before long lists in a story; other keys keep their order. */
const STORY_ORDER = ['title', 'logline', 'synopsis', 'genre', 'tone', 'theme', 'world', 'setting', 'characters', 'episodes']

export function orderStoryFields<T extends { key: string }>(fields: readonly T[]): T[] {
  const rank = (key: string) => {
    const index = STORY_ORDER.indexOf(key)
    return index < 0 ? STORY_ORDER.length : index
  }
  return [...fields].sort((a, b) => rank(a.key) - rank(b.key))
}
