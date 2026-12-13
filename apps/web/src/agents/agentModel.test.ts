import { describe, expect, it } from 'vitest'
import { ApiError } from '../api'
import type { AgentTurn } from './agentApi'
import {
  addOlderTurns, describeError, isTurnOpen, mergeTurns, positionStatus,
} from './agentModel'

const turn = (turnNo: number, status: AgentTurn['status'] = 'succeeded', reply: string | null = 'ok'): AgentTurn => ({
  id: `turn-${turnNo}`, runId: `run-${turnNo}`, turnNo, status, prompt: `p${turnNo}`, reply, error: null,
  inputRefs: [], createdAt: '2026-11-30T10:00:00Z', finishedAt: null,
})

describe('turn log', () => {
  it('merges pages by turn ID in turn order and replaces refreshed turns', () => {
    const first = mergeTurns({ turns: [], olderCursor: null }, [turn(4), turn(3, 'running', null)], 'older')
    expect(first.turns.map(item => item.turnNo)).toEqual([3, 4])
    expect(first.olderCursor).toBe('older')

    const refreshed = mergeTurns(first, [turn(3, 'succeeded', 'done'), turn(5)])
    expect(refreshed.turns.map(item => [item.turnNo, item.status])).toEqual([[3, 'succeeded'], [4, 'succeeded'], [5, 'succeeded']])
    expect(refreshed.turns[0].reply).toBe('done')
    expect(refreshed.olderCursor).toBe('older')

    const withOlder = mergeTurns(refreshed, [turn(1), turn(2)], null)
    expect(withOlder.turns.map(item => item.turnNo)).toEqual([1, 2, 3, 4, 5])
    expect(withOlder.olderCursor).toBeNull()
  })

  it('adds an older page without reverting turns that were refreshed meanwhile', () => {
    const log = { turns: [turn(11), turn(12, 'succeeded', 'done')], olderCursor: '11' }
    const added = addOlderTurns(log, [turn(10), turn(12, 'running', null)], null)
    expect(added.turns.map(item => [item.turnNo, item.status])).toEqual([[10, 'succeeded'], [11, 'succeeded'], [12, 'succeeded']])
    expect(added.olderCursor).toBeNull()
  })

  it('treats queued, running and reconciling turns as unfinished', () => {
    expect(['queued', 'running', 'reconciling', 'succeeded', 'failed', 'expired']
      .filter(status => isTurnOpen({ status: status as AgentTurn['status'] }))).toEqual(['queued', 'running', 'reconciling'])
  })
})

describe('fixed positions', () => {
  it('distinguishes an unfinished role from its available internal review duties', () => {
    const partial = { status: 'stopped', implemented: false } as const
    expect(positionStatus({ ...partial, role: 'sound_director' }).label).toBe('尚未开放')
    expect(positionStatus({ ...partial, role: 'quality_reviewer' }).label).toBe('图片审核已停止')
    expect(positionStatus({ ...partial, role: 'quality_reviewer', status: 'started' }).label).toBe('图片审核已启动')
    expect(positionStatus({ ...partial, role: 'screenwriter', implemented: true }).label).toBe('已停止')
  })
})

describe('errors', () => {
  it('describes unavailable, missing, invalid and conflicting requests', () => {
    expect(describeError(new ApiError(503, 'Agent service unavailable.'))).toBe('Agent 服务暂不可用，请稍后重试。')
    expect(describeError(new ApiError(404, 'Not found.'))).toBe('未找到请求的内容。')
    expect(describeError(new ApiError(400, 'x', { modelId: ['未知模型'] }))).toBe('模型：未知模型')
    expect(describeError(new ApiError(409, 'Agent is still started.'))).toBe('Agent is still started.')
  })
})
