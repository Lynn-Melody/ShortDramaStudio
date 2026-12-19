import { expect, test } from '@playwright/test'
import type { HumanReviewSettings, ProjectDetail } from '../src/api'

test('project review settings load, survive creation retries, and are fixed in project details', async ({ page }) => {
  const defaults = { seriesStory: true, characterFront: false, aiReviewOverride: true }
  let defaultReads = 0
  let project: ProjectDetail | undefined
  const submissions: { idea: string; projectId: string; humanReview: HumanReviewSettings }[] = []
  await page.route('**/api/v1/**', route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === '/api/v1/session') {
      return route.fulfill({ json: { authenticated: true, username: 'fixture-director', csrfToken: 'fixture' } })
    }
    if (path === '/api/v1/reviews/summary') {
      return route.fulfill({ json: { pendingCount: 0, overdueCount: 0, remindAfterSeconds: 60 } })
    }
    if (path === '/api/v1/projects/defaults') {
      return ++defaultReads === 1
        ? route.fulfill({ status: 503, json: { detail: '默认设置暂不可用' } })
        : route.fulfill({ json: { humanReview: defaults } })
    }
    if (path === '/api/v1/projects') {
      if (request.method() === 'GET') return route.fulfill({ json: { results: project ? [project] : [], nextCursor: null } })
      const body = request.postDataJSON()
      submissions.push(body)
      if (submissions.length <= 2) return route.fulfill({ status: 503, json: { detail: '请稍后重试' } })
      project = {
        id: body.projectId, name: body.idea, title: '', status: 'paused', idea: body.idea, humanReview: body.humanReview,
        progress: 0, rootTaskId: 'fixture-root', createdAt: '2026-12-19T00:00:00Z', startedAt: null,
        currentEpisode: null, runningCount: 0, timedOutCount: 0, blockedCount: 0, reviewPendingCount: 0,
        plan: null, episodeCount: 0,
      }
      return route.fulfill({ status: 201, json: project })
    }
    if (project && path === `/api/v1/projects/${project.id}`) return route.fulfill({ json: project })
    if (path.endsWith('/task-tree')) {
      return route.fulfill({ json: { view: 'running', rootTaskId: project?.rootTaskId, path: [], nodes: [] } })
    }
    if (path.endsWith('/assets')) {
      return route.fulfill({ json: { scope: 'shared', episode: null, results: [], nextCursor: null } })
    }
    if (path.endsWith('/episodes')) return route.fulfill({ json: { results: [] } })
    return route.fulfill({ status: 404 })
  })

  await page.goto('/')
  const open = page.getByRole('button', { name: '＋ 新建' })
  await open.click()
  const dialog = page.getByRole('dialog', { name: '创建项目' })
  const idea = dialog.getByLabel('短剧 Idea')
  const create = dialog.getByRole('button', { name: '创建项目' })
  const story = dialog.getByRole('checkbox', { name: '全剧故事定稿' })
  const front = dialog.getByRole('checkbox', { name: '人物正面基准' })
  const override = dialog.getByRole('checkbox', { name: 'AI 成图审核阻塞裁决' })
  await idea.fill('深夜的电台')
  await expect(dialog.getByRole('alert')).toContainText('默认设置暂不可用')
  await expect(create).toBeDisabled()
  await dialog.getByRole('button', { name: '重试' }).click()
  await expect(story).toBeChecked()
  await expect(front).not.toBeChecked()
  await expect(override).toBeChecked()
  await expect(dialog).toContainText('项目创建后，审核设置固定')
  await create.click()
  await expect(dialog.getByRole('alert')).toContainText('请稍后重试')
  expect(submissions[0]).toMatchObject({ idea: '深夜的电台', humanReview: defaults })
  await create.click()
  await expect(dialog.getByRole('alert')).toContainText('请稍后重试')
  expect(submissions[1]).toEqual(submissions[0])

  await dialog.getByRole('button', { name: '全选' }).click()
  for (const checkbox of [story, front, override]) await expect(checkbox).toBeChecked()
  await dialog.getByRole('button', { name: '清空' }).click()
  for (const checkbox of [story, front, override]) await expect(checkbox).not.toBeChecked()
  await front.check()
  await dialog.getByRole('button', { name: '关闭' }).click()
  await open.click()
  await expect(front).toBeChecked()
  await expect(idea).toHaveValue('深夜的电台')
  await create.click()
  await expect(dialog).toBeHidden()
  expect(submissions[2]).toMatchObject({
    idea: '深夜的电台', humanReview: { seriesStory: false, characterFront: true, aiReviewOverride: false },
  })
  expect(submissions[2].projectId).not.toBe(submissions[0].projectId)

  const detail = page.locator('.project-review-settings')
  await detail.getByText('人工审核设置').click()
  await expect(detail.locator('dt')).toHaveText(['全剧故事定稿', '人物正面基准', 'AI 成图审核阻塞裁决'])
  await expect(detail.locator('dd')).toHaveText(['关闭', '开启', '关闭'])
  await expect(detail.getByRole('checkbox')).toHaveCount(0)

  await open.click()
  await expect(idea).toHaveValue('')
  await expect(story).toBeChecked()
  await expect(front).not.toBeChecked()
  await expect(override).toBeChecked()
})
