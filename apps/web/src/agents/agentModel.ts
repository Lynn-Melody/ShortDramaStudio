import { ApiError } from '../api'
import type { AgentSession, AgentSummary, AgentTurn } from './agentApi'

export type Tone = 'processing' | 'error' | 'started' | ''
type Label = { label: string; tone: Tone }

const AGENT_STATUS: Record<AgentSummary['status'], Label> = {
  started: { label: '已启动', tone: 'started' },
  stopped: { label: '已停止', tone: '' },
}

export const SESSION_STATUS: Record<AgentSession['status'], Label> = {
  processing: { label: '处理中', tone: 'processing' },
  succeeded: { label: '已完成', tone: '' },
  failed: { label: '失败', tone: 'error' },
  expired: { label: '已超时', tone: 'error' },
}

export const TURN_STATUS: Record<AgentTurn['status'], Label> = {
  queued: { label: '排队中', tone: 'processing' },
  running: { label: '处理中', tone: 'processing' },
  reconciling: { label: '核查中', tone: 'processing' },
  succeeded: { label: '已完成', tone: '' },
  failed: { label: '失败', tone: 'error' },
  expired: { label: '已超时', tone: 'error' },
}

export const isTurnOpen = (turn: Pick<AgentTurn, 'status'>) => TURN_STATUS[turn.status].tone === 'processing'

const ROLE_ORDER: AgentSummary['role'][] = [
  'screenwriter', 'script_reviewer', 'art_director', 'director', 'storyboard_director',
  'image_producer', 'video_producer', 'sound_director', 'quality_reviewer',
]

export function compareRoles(left: AgentSummary, right: AgentSummary) {
  return ROLE_ORDER.indexOf(left.role) - ROLE_ORDER.indexOf(right.role)
}

export function positionStatus(agent: Pick<AgentSummary, 'role' | 'implemented' | 'status'>): Label {
  const status = AGENT_STATUS[agent.status]
  if (agent.implemented) return status
  if (agent.role === 'quality_reviewer') return { ...status, label: `图片审核${status.label}` }
  return { label: '尚未开放', tone: '' }
}

/**
 * The turns of one session read so far, in turn order, and the cursor for the page before them.
 * cycle is the refresh of open turns still in progress across polls (see pollTurns).
 */
export type TurnLog = { turns: AgentTurn[]; olderCursor: string | null; cycle?: { after: number; until: number } }

/** Merge a page into the log by stable turn ID: refreshed turns replace the old copy, new ones are added. */
export function mergeTurns(log: TurnLog, items: AgentTurn[], olderCursor = log.olderCursor): TurnLog {
  const byId = new Map(log.turns.map(turn => [turn.id, turn]))
  for (const item of items) byId.set(item.id, item)
  return { ...log, turns: [...byId.values()].sort((left, right) => left.turnNo - right.turnNo), olderCursor }
}

/** Add an older page without overwriting turns already read, which may be fresher than the page. */
export function addOlderTurns(log: TurnLog, items: AgentTurn[], olderCursor: string | null): TurnLog {
  const known = new Set(log.turns.map(turn => turn.id))
  return mergeTurns(log, items.filter(item => !known.has(item.id)), olderCursor)
}

/** A readable message for a failed Agent management call. */
export function describeError(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 503) return 'Agent 服务暂不可用，请稍后重试。'
    if (error.status === 404) return '未找到请求的内容。'
    if (error.status === 400) {
      const messages = Object.entries(error.fields).map(([field, list]) => `${FIELD_LABELS[field] ?? field}：${list.join('；')}`)
      return messages.length ? messages.join('\n') : error.message
    }
  }
  return (error as Error | undefined)?.message || '请求失败'
}

const FIELD_LABELS: Record<string, string> = {
  modelId: '模型', configVersion: '配置版本',
}

/** The service's code for saving against a configuration version that is no longer current. */
export const isStaleVersion = (error: unknown) => error instanceof ApiError && error.status === 409 && error.code === 'stale_version'

const clock = new Intl.DateTimeFormat('zh-CN', {
  month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
})
export const formatTime = (iso: string) => clock.format(new Date(iso))
