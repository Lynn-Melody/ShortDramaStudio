import { ApiError } from '../api'
import type { AgentSession, AgentSummary, AgentTurn, TurnQuery } from './agentApi'

export type Tone = 'processing' | 'error' | 'started' | ''
type Label = { label: string; tone: Tone }

export const AGENT_STATUS: Record<AgentSummary['status'], Label> = {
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

/** Why the agent cannot be deleted yet, judged from what the page knows; the server re-checks. */
export function deletionBlock(agent: Pick<AgentSummary, 'status'>, sessions: Pick<AgentSession, 'status'>[]) {
  if (sessions.some(session => session.status === 'processing')) return '当前有请求正在处理，请等它结束后再删除。'
  if (agent.status === 'started') return '请先停止这个 Agent，再删除。'
  return ''
}

/**
 * The turns of one session read so far, in turn order, and the cursor for the page before them.
 * refreshAfter is where the last poll stopped refreshing open turns, so the next one continues there.
 */
export type TurnLog = { turns: AgentTurn[]; olderCursor: string | null; refreshAfter?: number }

/** Merge a page into the log by stable turn ID: refreshed turns replace the old copy, new ones are added. */
export function mergeTurns(log: TurnLog, items: AgentTurn[], olderCursor = log.olderCursor): TurnLog {
  const byId = new Map(log.turns.map(turn => [turn.id, turn]))
  for (const item of items) byId.set(item.id, item)
  return { ...log, turns: [...byId.values()].sort((left, right) => left.turnNo - right.turnNo), olderCursor }
}

/**
 * Where a poll starts refreshing unfinished turns, so replies land even when a turn's ID is unchanged.
 * Always the earliest: it is the one a session is running, so it is refreshed on every poll.
 */
export function openTurnQuery(turns: AgentTurn[]): TurnQuery | null {
  const open = turns.filter(isTurnOpen).map(turn => turn.turnNo)
  return open.length ? { fromTurn: Math.min(...open) } : null
}

/**
 * After one refresh page, jump to the next turn still shown as unfinished beyond it, skipping finished
 * turns, so a later open turn that finishes first is updated however far apart the two are. After the
 * first page, resumeAfter continues past where the previous poll stopped, wrapping round if nothing
 * is open beyond it; later turns are reached on following polls.
 */
export function remainingOpenQuery(turns: AgentTurn[], page: { items: AgentTurn[]; hasMoreAfter: boolean }, resumeAfter = 0): TurnQuery | null {
  if (!page.hasMoreAfter || !page.items.length) return null
  const last = Math.max(...page.items.map(turn => turn.turnNo))
  const later = turns.filter(turn => isTurnOpen(turn) && turn.turnNo > last).map(turn => turn.turnNo)
  const resumed = later.filter(turnNo => turnNo > resumeAfter)
  const next = resumed.length ? resumed : later
  return next.length ? { fromTurn: Math.min(...next) } : null
}

/** Turns newer than every turn read so far; each poll continues from the latest known turn. */
export const newerTurnQuery = (turns: AgentTurn[]): TurnQuery =>
  ({ afterTurn: turns.length ? Math.max(...turns.map(turn => turn.turnNo)) : 0 })

/** Add an older page without overwriting turns already read, which may be fresher than the page. */
export function addOlderTurns(log: TurnLog, items: AgentTurn[], olderCursor: string | null): TurnLog {
  const known = new Set(log.turns.map(turn => turn.id))
  return mergeTurns(log, items.filter(item => !known.has(item.id)), olderCursor)
}

type Fields = Record<string, unknown>
const same = (left: unknown, right: unknown) => JSON.stringify(left) === JSON.stringify(right)

/** The fields the user changed from the version the form was opened at; only these are sent. */
export function changedFields<T extends Fields>(draft: T, base: T): Partial<T> {
  return Object.fromEntries(Object.entries(draft).filter(([key, value]) => !same(value, base[key]))) as Partial<T>
}

/**
 * Move a draft onto a newer saved version after a version conflict: untouched fields take the
 * new values, the user's changes stay, and fields someone else also changed are reported.
 */
export function rebaseDraft<T extends Fields>(draft: T, base: T, latest: T) {
  const changed = changedFields(draft, base)
  const next = { ...latest, ...changed }
  const overlapping = Object.keys(changed).filter(key => !same(base[key], latest[key]) && !same(changed[key], latest[key]))
  return { draft: next, overlapping }
}

/** Keep the order of skills already mounted and append newly chosen ones. */
export function toggleSkill(ids: string[], id: string, mounted: boolean) {
  if (!mounted) return ids.filter(item => item !== id)
  return ids.includes(id) ? ids : [...ids, id]
}

/** A readable message for a failed Agent management call. */
export function describeError(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 503) return 'Agent 服务暂不可用，请稍后重试。'
    if (error.status === 404) return '对象不存在或已被删除。'
    if (error.status === 400) {
      const messages = Object.entries(error.fields).map(([field, list]) => `${FIELD_LABELS[field] ?? field}：${list.join('；')}`)
      return messages.length ? messages.join('\n') : error.message
    }
  }
  return (error as Error | undefined)?.message || '请求失败'
}

export const FIELD_LABELS: Record<string, string> = {
  name: '名称', modelId: '模型', prompt: '提示词', skillIds: '技能', description: '用途', content: '技能内容',
}

/** The service's code for saving against a configuration or skill version that is no longer current. */
export const isStaleVersion = (error: unknown) => error instanceof ApiError && error.status === 409 && error.code === 'stale_version'
export const isMissing = (error: unknown) => error instanceof ApiError && error.status === 404

const clock = new Intl.DateTimeFormat('zh-CN', {
  month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
})
export const formatTime = (iso: string) => clock.format(new Date(iso))
