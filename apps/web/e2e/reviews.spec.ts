import { expect, type Page, type Route, test } from '@playwright/test'

// The review workspace against an in-memory fake of the public review API. Only the web dev server is needed.

type Decision = { decision: string; comment?: string }

function review(id: string, title: string, minutes: number, kind = 'series_story') {
  return {
    id, projectId: 'p1', projectName: '雨夜便利店', taskId: `task-${id}`, kind, title,
    episodeNumber: null, shotNumber: null, round: 1, createdAt: new Date(Date.now() - minutes * 60_000).toISOString(),
    overdue: false,
  }
}

class ReviewFake {
  pending = [review('r1', '全剧故事定稿', 9), review('r2', '另一部剧的故事定稿', 3),
    review('r3', '人物正面基准 · 林夏', 1, 'character_front')]
  decided = new Map<string, Decision>()
  posts: string[] = []
  /** When set, decision responses wait for this promise, so other requests can complete first. */
  holdDecisions: Promise<void> | null = null

  detail(id: string) {
    const item = [...this.pending, review('r1', '全剧故事定稿', 9), review('r2', '另一部剧的故事定稿', 3),
      review('r3', '人物正面基准 · 林夏', 1, 'character_front')]
      .find(entry => entry.id === id)!
    const saved = this.decided.get(id)
    return {
      ...item, state: saved ? 'decided' : 'pending', decision: saved?.decision ?? null, comment: saved?.comment ?? null,
      projectPaused: false, allowedDecisions: ['approve', 'revise'], costlyDecisions: ['revise'], image: null,
      story: { title: `稿件 ${id}`, world: '临海小城' }, prompt: null, checks: [], aiReview: { decision: 'pass', issues: [] },
      history: [], previousComment: null,
    }
  }

  async install(page: Page) {
    await page.route('**/api/v1/session', route => route.fulfill({ json: { authenticated: true, username: 'producer', csrfToken: 'fixture' } }))
    await page.route(/\/api\/v1\/projects(\?|$)/, route => route.fulfill({ json: { results: [], nextCursor: null } }))
    await page.route(/\/api\/v1\/reviews(\/|\?|$)/, route => this.handle(route))
  }

  async handle(route: Route) {
    const url = new URL(route.request().url())
    const path = url.pathname.replace('/api/v1/reviews', '')
    if (path === '/summary') {
      return route.fulfill({ json: { pendingCount: this.pending.length, overdueCount: 0, remindAfterSeconds: 7200 } })
    }
    if (path === '' || path === '/') {
      const kind = url.searchParams.get('kind')
      return route.fulfill({ json: { results: this.pending.filter(item => !kind || item.kind === kind), nextCursor: null } })
    }
    const decision = path.match(/^\/([^/]+)\/decision$/)
    if (decision) {
      const id = decision[1]
      this.posts.push(id)
      if (this.holdDecisions) await this.holdDecisions
      const body = route.request().postDataJSON() as Decision
      const saved = this.decided.get(id)
      if (saved && saved.decision !== body.decision) {
        return route.fulfill({ status: 409, json: { detail: '该审核已有其他结论。', code: 'review_decided' } })
      }
      this.decide(id, body)
      return route.fulfill({ status: 204, body: '' })
    }
    return route.fulfill({ json: this.detail(path.slice(1)) })
  }

  /** A decision saved elsewhere, e.g. from another browser tab. */
  decide(id: string, body: Decision) {
    this.decided.set(id, body)
    this.pending = this.pending.filter(item => item.id !== id)
  }
}

async function openReviews(page: Page, fake: ReviewFake) {
  await fake.install(page)
  await page.goto('/')
  await page.getByRole('navigation', { name: '工作区' }).getByRole('button', { name: /^审核/ }).click()
  await expect(page.getByRole('complementary', { name: '待审列表' })).toBeVisible()
}

const decisionPanel = (page: Page) => page.getByRole('region', { name: '审核结论' })

test('a decision moves on to the next review', async ({ page }) => {
  const fake = new ReviewFake()
  await openReviews(page, fake)
  await expect(page.getByRole('heading', { level: 1, name: '全剧故事定稿' })).toBeVisible()
  await decisionPanel(page).getByRole('button', { name: '通过' }).click()
  await expect(page.getByRole('heading', { level: 1, name: '另一部剧的故事定稿' })).toBeVisible()
  expect(fake.posts).toEqual(['r1'])
})

test('a review decided elsewhere stays on screen with the conflict and the saved decision', async ({ page }) => {
  const fake = new ReviewFake()
  await openReviews(page, fake)
  await expect(page.getByRole('heading', { level: 1, name: '全剧故事定稿' })).toBeVisible()

  // Another tab approves the review that is selected by default; this tab then sends it back.
  fake.decide('r1', { decision: 'approve' })
  await decisionPanel(page).getByRole('textbox').fill('第二集节奏太慢。')
  await decisionPanel(page).getByRole('button', { name: '定向退回' }).click()

  await expect(decisionPanel(page).getByText('这项审核已有其他结论')).toBeVisible()
  await expect(decisionPanel(page).getByText('结论：通过')).toBeVisible()
  await expect(page.getByRole('heading', { level: 1, name: '全剧故事定稿' })).toBeVisible()
  // The refreshed queue no longer lists it, yet the view stays until the user picks another review.
  await expect(page.getByRole('complementary', { name: '待审列表' }).getByRole('button')).toHaveCount(2)
  await expect(page.getByRole('heading', { level: 1, name: '全剧故事定稿' })).toBeVisible()
})

test('a conflict that returns after the queue refreshed still shows its message and the saved decision', async ({ page }) => {
  await page.clock.install()
  const fake = new ReviewFake()
  await openReviews(page, fake)
  await expect(page.getByRole('heading', { level: 1, name: '全剧故事定稿' })).toBeVisible()

  let release = () => {}
  fake.holdDecisions = new Promise(resolve => { release = resolve })
  fake.decide('r1', { decision: 'approve' })
  await decisionPanel(page).getByRole('textbox').fill('第二集节奏太慢。')
  await decisionPanel(page).getByRole('button', { name: '定向退回' }).click()
  // While the submission is in flight, the 30 s poll refreshes the queue without the review decided elsewhere.
  await page.clock.runFor(31_000)
  await expect(page.getByRole('complementary', { name: '待审列表' }).getByRole('button')).toHaveCount(2)
  await expect(page.getByRole('heading', { level: 1, name: '全剧故事定稿' })).toBeVisible()

  release()
  await expect(decisionPanel(page).getByText('这项审核已有其他结论')).toBeVisible()
  await expect(decisionPanel(page).getByText('结论：通过')).toBeVisible()
  await expect(page.getByRole('heading', { level: 1, name: '全剧故事定稿' })).toBeVisible()
})

test('changing the filter while a decision is in flight keeps the new selection', async ({ page }) => {
  const fake = new ReviewFake()
  await openReviews(page, fake)
  await expect(page.getByRole('heading', { level: 1, name: '全剧故事定稿' })).toBeVisible()

  let release = () => {}
  fake.holdDecisions = new Promise(resolve => { release = resolve })
  await decisionPanel(page).getByRole('button', { name: '通过' }).click()
  await page.getByRole('complementary', { name: '待审列表' }).getByLabel('类型').selectOption('character_front')
  await expect(page.getByRole('heading', { level: 1, name: '人物正面基准 · 林夏' })).toBeVisible()

  // Wait for the decision response itself and the queue refresh it triggers, not just the request.
  const answered = page.waitForResponse(response => response.url().endsWith('/reviews/r1/decision'))
  const refreshed = answered.then(() => page.waitForResponse(response => /\/api\/v1\/reviews\?/.test(response.url())))
  release()
  expect((await answered).status()).toBe(204)
  await refreshed
  // The decision for r1 succeeded, but the view stays on the filtered queue instead of jumping to r2.
  await expect(page.getByRole('heading', { level: 1, name: '人物正面基准 · 林夏' })).toBeVisible()
})
