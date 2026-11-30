import { describe, expect, it } from 'vitest'
import { ApiError } from '../api'
import type { AgentTurn } from './agentApi'
import {
  addOlderTurns, changedFields, remainingOpenQuery, deletionBlock, describeError, isTurnOpen, mergeTurns, newerTurnQuery, openTurnQuery, rebaseDraft,
  toggleSkill,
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

  it('refreshes the earliest unfinished turn and separately continues after the latest known turn', () => {
    expect(openTurnQuery([turn(1), turn(2)])).toBeNull()
    expect(openTurnQuery([turn(1), turn(2, 'queued'), turn(3, 'reconciling')])).toEqual({ fromTurn: 2 })
    // The earliest open turn is refreshed first whatever the previous poll reached.
    const open = [turn(1, 'running', null), turn(2), turn(3, 'running', null), turn(5, 'queued', null), turn(7, 'queued', null)]
    expect(openTurnQuery(open)).toEqual({ fromTurn: 1 })
    // After its page, the round continues past where the previous poll stopped, wrapping if needed.
    const firstPage = { items: open.slice(0, 2), hasMoreAfter: true }
    expect(remainingOpenQuery(open, firstPage, 3)).toEqual({ fromTurn: 5 })
    expect(remainingOpenQuery(open, firstPage, 7)).toEqual({ fromTurn: 3 })
    expect(remainingOpenQuery(open, firstPage)).toEqual({ fromTurn: 3 })
    expect(newerTurnQuery([])).toEqual({ afterTurn: 0 })
    // An old open turn does not hold back newer pages: they continue from the latest turn read.
    expect(newerTurnQuery([turn(1, 'running', null), turn(300)])).toEqual({ afterTurn: 300 })
  })

  it('pages on through a refresh only while later turns are still shown as unfinished', () => {
    const page = { items: [turn(1, 'running', null), turn(2)], hasMoreAfter: true }
    expect(remainingOpenQuery([...page.items, turn(3), turn(9, 'running', null)], page)).toEqual({ fromTurn: 9 })
    expect(remainingOpenQuery([...page.items, turn(3)], page)).toBeNull()
    expect(remainingOpenQuery([...page.items, turn(3, 'running', null)], { ...page, hasMoreAfter: false })).toBeNull()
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

describe('agent deletion', () => {
  it('explains why a started or busy agent cannot be deleted', () => {
    expect(deletionBlock({ status: 'started' }, [])).toBe('请先停止这个 Agent，再删除。')
    expect(deletionBlock({ status: 'stopped' }, [{ status: 'processing' }])).toBe('当前有请求正在处理，请等它结束后再删除。')
    expect(deletionBlock({ status: 'stopped' }, [{ status: 'failed' }, { status: 'succeeded' }])).toBe('')
  })
})

describe('skill mounting', () => {
  it('keeps the existing order and appends newly mounted skills', () => {
    expect(toggleSkill(['a', 'b'], 'c', true)).toEqual(['a', 'b', 'c'])
    expect(toggleSkill(['a', 'b', 'c'], 'b', false)).toEqual(['a', 'c'])
    expect(toggleSkill(['a', 'b'], 'a', true)).toEqual(['a', 'b'])
  })
})

describe('errors', () => {
  it('describes unavailable, missing, invalid and conflicting requests', () => {
    expect(describeError(new ApiError(503, 'Agent service unavailable.'))).toBe('Agent 服务暂不可用，请稍后重试。')
    expect(describeError(new ApiError(404, 'Not found.'))).toBe('对象不存在或已被删除。')
    expect(describeError(new ApiError(400, 'x', { name: ['不能为空'], modelId: ['未知模型'] }))).toBe('名称：不能为空\n模型：未知模型')
    expect(describeError(new ApiError(409, 'Agent is still started.'))).toBe('Agent is still started.')
  })
})

describe('versioned drafts', () => {
  const base = { name: '编剧', modelId: 'a', prompt: 'p', skillIds: ['s1'] }

  it('sends only the fields changed from the version the form opened at', () => {
    expect(changedFields({ ...base, name: '主笔' }, base)).toEqual({ name: '主笔' })
    expect(changedFields({ ...base, skillIds: ['s1', 's2'] }, base)).toEqual({ skillIds: ['s1', 's2'] })
    expect(changedFields(base, base)).toEqual({})
  })

  it('moves a draft onto a newer version without losing either side and reports overlapping changes', () => {
    const latest = { ...base, modelId: 'b', prompt: 'their prompt' }
    const rebased = rebaseDraft({ ...base, name: '主笔', prompt: 'my prompt' }, base, latest)
    expect(rebased.draft).toEqual({ name: '主笔', modelId: 'b', prompt: 'my prompt', skillIds: ['s1'] })
    expect(rebased.overlapping).toEqual(['prompt'])
    expect(changedFields(rebased.draft, latest)).toEqual({ name: '主笔', prompt: 'my prompt' })
  })
})
