import { QueryClient } from '@tanstack/react-query'
import { afterEach, expect, test, vi } from 'vitest'
import { afterDecision, keys } from '../actions'
import { api, ApiError, rememberCsrf } from '../api'
import { locateParent, taskStateClass, taskStateLabel } from '../model'
import {
  badgeText, badgeTone, conflictMessage, DECISION_LABELS, formatWait, humanizeKey, itemLocation, jsonTree, nextReviewId,
  orderStoryFields, validateDecision,
} from './reviewModel'

afterEach(() => vi.unstubAllGlobals())

test('revise and redo need a comment, others do not', () => {
  expect(validateDecision('revise', '   ')).toMatch(/必须填写意见/)
  expect(validateDecision('redo', '')).toMatch(/定向退回|退回重做/)
  expect(validateDecision('approve', '')).toBeNull()
  expect(validateDecision('keep_blocked', '')).toBeNull()
  expect(validateDecision('revise', '改一下第二场')).toBeNull()
})

test('comments are limited to 2000 characters after trimming', () => {
  expect(validateDecision('approve', ` ${'字'.repeat(2000)} `)).toBeNull()
  expect(validateDecision('approve', '字'.repeat(2001))).toMatch(/2000/)
})

test('decision labels follow the review design', () => {
  expect(DECISION_LABELS).toEqual({
    approve: '通过', revise: '定向退回', force_adopt: '强制采用', redo: '退回重做', keep_blocked: '保持阻塞',
  })
})

test('conflict codes map to messages and unknown codes do not', () => {
  for (const code of ['review_decided', 'review_stale', 'review_decision_invalid', 'review_comment_required', 'review_comment_too_long']) {
    expect(conflictMessage(code)).toBeTruthy()
  }
  expect(conflictMessage('project_conflict')).toBeUndefined()
  expect(conflictMessage(undefined)).toBeUndefined()
})

test('the badge is hidden when nothing waits and highlighted when something is overdue', () => {
  expect(badgeTone(undefined)).toBe('none')
  expect(badgeTone({ pendingCount: 0, overdueCount: 0 })).toBe('none')
  expect(badgeTone({ pendingCount: 3, overdueCount: 0 })).toBe('pending')
  expect(badgeTone({ pendingCount: 3, overdueCount: 1 })).toBe('overdue')
  expect(badgeText(7)).toBe('7')
  expect(badgeText(100)).toBe('99+')
})

test('waiting time is shown in minutes, hours and days', () => {
  const now = Date.parse('2026-01-02T12:00:00Z')
  expect(formatWait('2026-01-02T11:59:40Z', now)).toBe('刚刚')
  expect(formatWait('2026-01-02T11:15:00Z', now)).toBe('45 分钟')
  expect(formatWait('2026-01-02T09:55:00Z', now)).toBe('2 小时 5 分')
  expect(formatWait('2026-01-02T10:00:00Z', now)).toBe('2 小时')
  expect(formatWait('2025-12-31T09:00:00Z', now)).toBe('2 天 3 小时')
  expect(formatWait('2026-01-03T00:00:00Z', now)).toBe('刚刚')
})

test('episode and shot numbers form the location', () => {
  expect(itemLocation({ episodeNumber: null, shotNumber: null })).toBe('')
  expect(itemLocation({ episodeNumber: 2, shotNumber: null })).toBe('第 2 集')
  expect(itemLocation({ episodeNumber: 2, shotNumber: 5 })).toBe('第 2 集 第 5 镜')
})

test('after a decision the next item is shown, or the previous one at the end', () => {
  const list = [{ id: 'a' }, { id: 'b' }, { id: 'c' }]
  expect(nextReviewId(list, 'a')).toBe('b')
  expect(nextReviewId(list, 'c')).toBe('b')
  expect(nextReviewId([{ id: 'a' }], 'a')).toBeNull()
  expect(nextReviewId(list, 'gone')).toBe('a')
  expect(nextReviewId([], 'a')).toBeNull()
})

test('free-form story JSON becomes labelled nodes without failing on odd shapes', () => {
  const tree = jsonTree({ title: '雨夜', world: '近未来', characters: [{ name: '林' }], extraKey_name: 3, flag: true, empty: null })
  expect(tree.kind).toBe('fields')
  if (tree.kind !== 'fields') return
  expect(tree.fields.map(field => field.label)).toEqual(['标题', '世界观', '角色', 'extra Key name', 'flag', 'empty'])
  expect(tree.fields[2].value).toEqual({ kind: 'list', items: [{ kind: 'fields', fields: [{ key: 'name', label: '名称', value: { kind: 'text', text: '林' } }] }] })
  expect(tree.fields[4].value).toEqual({ kind: 'text', text: '是' })
  expect(jsonTree('plain')).toEqual({ kind: 'text', text: 'plain' })
  expect(jsonTree([])).toEqual({ kind: 'text', text: '无' })
  expect(jsonTree({ decision: 'pass', view: 'front', comment: 'pass' })).toEqual({ kind: 'fields', fields: [
    { key: 'decision', label: '结论', value: { kind: 'text', text: '通过' } },
    { key: 'view', label: '视图', value: { kind: 'text', text: '正面' } },
    { key: 'comment', label: '意见', value: { kind: 'text', text: 'pass' } },
  ] })
  expect(humanizeKey('profile')).toBe('人物设定')
  expect(humanizeKey('episodes')).toBe('分集大纲')
})

test('deeply nested JSON stops at a depth limit', () => {
  let value: unknown = 'leaf'
  for (let i = 0; i < 20; i++) value = { next: value }
  expect(JSON.stringify(jsonTree(value))).toContain('"kind":"text"')
})

test('story fields put the title and world before episode lists', () => {
  const ordered = orderStoryFields([{ key: 'episodes' }, { key: 'zzz' }, { key: 'world' }, { key: 'title' }])
  expect(ordered.map(field => field.key)).toEqual(['title', 'world', 'episodes', 'zzz'])
})

test('a held task shows the purple review state while the scheduler state stays waiting', () => {
  expect(taskStateClass({ state: 'waiting', reviewPending: true })).toBe('review-pending')
  expect(taskStateLabel({ state: 'waiting', reviewPending: true })).toBe('待审核')
  expect(taskStateClass({ state: 'timed_out', reviewPending: false })).toBe('timed-out')
  expect(taskStateLabel({ state: 'completed', reviewPending: false })).toBe('完成')
})

test('locate opens the subtree of the closest ancestor', () => {
  expect(locateParent([])).toBeNull()
  expect(locateParent(['root', 'episode'])).toBe('episode')
  expect(locateParent([{ id: 'root' }, { id: 'shot' }])).toBe('shot')
})

test('a decision refreshes the queue, summary and the held task', async () => {
  const client = new QueryClient()
  const seen: unknown[] = []
  const spy = vi.spyOn(client, 'invalidateQueries').mockImplementation(async filter => { seen.push(filter?.queryKey) })
  await afterDecision(client, 'p')
  expect(seen).toContainEqual(keys.reviews)
  expect(seen).toContainEqual(keys.tree('p'))
  expect(seen).toContainEqual(keys.projects)
  expect(keys.reviewSummary.slice(0, 1)).toEqual(keys.reviews)
  spy.mockRestore()
})

test('deciding posts the decision with the CSRF token and reports the conflict code', async () => {
  rememberCsrf({ authenticated: true, username: 'u', csrfToken: 'tok' })
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'x', code: 'review_decided' }), { status: 409 }))
  vi.stubGlobal('fetch', fetchMock)
  await api.decide('r1', 'revise', '改')
  const [url, init] = fetchMock.mock.calls[0]
  expect(url).toBe('/api/v1/reviews/r1/decision')
  expect(init.method).toBe('POST')
  expect(init.headers['X-CSRFToken']).toBe('tok')
  expect(JSON.parse(init.body)).toEqual({ decision: 'revise', comment: '改' })
  await expect(api.decide('r1', 'approve')).rejects.toMatchObject({ status: 409, code: 'review_decided' } satisfies Partial<ApiError>)
  expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({ decision: 'approve' })
})
