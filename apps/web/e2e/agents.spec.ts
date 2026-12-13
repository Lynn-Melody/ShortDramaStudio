import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { expect, type Page, test } from '@playwright/test'
import { AgentFake } from './agentFake'

// These paths drive the page against an in-memory fake of the public Agent API (see agentFake.ts).
// They need only the running web dev server; the full-stack path lives in workbench.spec.ts.

const agentList = (page: Page) => page.getByRole('complementary', { name: 'Agent 列表' })
const sessionList = (page: Page) => page.getByRole('complementary', { name: '会话列表' })
const header = (page: Page) => page.locator('.agent-context')
const log = (page: Page) => page.getByRole('log', { name: '会话消息' })
const turn = (page: Page, number: number) => log(page).getByRole('article', { name: `第 ${number} 轮` })

async function openAgents(page: Page, fake: AgentFake) {
  await fake.install(page)
  await page.goto('/')
  await page.getByRole('navigation', { name: '工作区' }).getByRole('button', { name: 'Agent 管理' }).click()
  await expect(page.getByRole('heading', { name: 'Agent 管理' })).toBeVisible()
}

async function chooseModel(page: Page, model: string) {
  await header(page).getByRole('button', { name: '配置模型' }).click()
  const dialog = page.getByRole('dialog', { name: /配置模型/ })
  await expect(dialog.getByRole('textbox')).toHaveCount(0)
  await dialog.getByLabel('模型').selectOption(model)
  await dialog.getByRole('button', { name: '保存' }).click()
  await expect(dialog).toBeHidden()
}

test('nine permanent positions expose only model configuration and available duties', async ({ page }) => {
  const fake = new AgentFake()
  const names = fake.agents.map(item => item.name)
  fake.agents.reverse()
  await openAgents(page, fake)
  await expect(agentList(page).locator('strong')).toHaveText(names)
  await expect(page.getByRole('button', { name: /新建|删除|技能|导入|导出/ })).toHaveCount(0)
  await expect(header(page)).toContainText('撰写全剧故事')
  await expect(header(page)).toContainText('未配置模型')
  await expect(header(page).getByRole('button', { name: '启动' })).toBeDisabled()

  await agentList(page).getByRole('button', { name: /配音音效/ }).click()
  await expect(header(page).getByRole('status')).toHaveText('尚未开放')
  await chooseModel(page, 'fixture-text-b')
  await expect(header(page).getByRole('button', { name: '启动' })).toBeDisabled()

  await agentList(page).getByRole('button', { name: /质量审核/ }).click()
  await expect(header(page)).toContainText('成片质量审核尚未开放')
  await chooseModel(page, 'fixture-text-a')
  await header(page).getByRole('button', { name: '启动图片审核' }).click()
  await expect(header(page).getByRole('status')).toHaveText('图片审核已启动')
  expect(fake.position('sound_director').status).toEqual('stopped')
})

test('project creation shows missing positions and retains the submitted idea', async ({ page }) => {
  const fake = new AgentFake()
  await fake.install(page)
  const detail = '请在 Agent 管理中配置模型并启动以下岗位：编剧、质量审核'
  await page.route('**/api/v1/projects', route => route.request().method() === 'POST'
    ? route.fulfill({ status: 503, json: { detail } }) : route.fallback())
  await page.goto('/')
  await page.getByRole('button', { name: '＋ 新建' }).click()
  await page.getByLabel('短剧 Idea').fill('深夜来电')
  await page.getByRole('button', { name: '创建项目' }).click()
  await expect(page.getByRole('alert')).toContainText(detail)
  await expect(page.getByLabel('短剧 Idea')).toHaveValue('深夜来电')
})

test('configure a model, edit while a request runs, stop and resume the same session', async ({ page }) => {
  const fake = new AgentFake()
  const agent = fake.position('screenwriter')
  await openAgents(page, fake)
  await chooseModel(page, 'fixture-text-b')
  await expect(header(page)).toContainText('测试模型 B')
  expect(agent.configVersion).toBe(2)

  // Started agents take requests.
  await header(page).getByRole('button', { name: '启动' }).click()
  await expect(header(page).getByRole('status')).toHaveText('已启动')
  const first = fake.request(agent.id, '续写第 2 集开场。', '第 2 集')
  await expect(sessionList(page).getByRole('button', { name: /第 2 集/ })).toContainText('处理中')
  await expect(turn(page, 1)).toContainText('处理中')

  // Editing while the request runs keeps the accepted turn going and saves a new version.
  await chooseModel(page, 'fixture-text-a')
  expect(agent).toMatchObject({ configVersion: 3, modelId: 'fixture-text-a' })
  await expect(turn(page, 1)).toContainText('处理中')
  fake.finish(first.id, { reply: '内景 · 林夏家 · 清晨' })
  await expect(turn(page, 1)).toContainText('内景 · 林夏家 · 清晨')

  // Stopping keeps history readable; the service rejects new requests until restarted.
  const second = fake.request(agent.id, '把揭晓往后移一拍。', '第 2 集')
  await header(page).getByRole('button', { name: '停止' }).click()
  await expect(header(page).getByRole('status')).toHaveText('已停止')
  expect(() => fake.request(agent.id, '停止后的请求', '第 2 集')).toThrow()
  fake.finish(second.id, { reply: '她先按住外放键。' })
  await expect(turn(page, 2)).toContainText('她先按住外放键。')
  await expect(turn(page, 1)).toContainText('内景 · 林夏家 · 清晨')
  await header(page).getByRole('button', { name: '启动' }).click()
  await expect(header(page).getByRole('status')).toHaveText('已启动')
  fake.request(agent.id, '再次启动后的请求', '第 2 集')
  await expect(turn(page, 3)).toContainText('再次启动后的请求')
})

test('sessions belong to one agent: each task reuses its named session', async ({ page }) => {
  const fake = new AgentFake()
  const writer = fake.position('screenwriter', true)
  const board = fake.position('storyboard_director', true)
  for (const task of ['第 1 集', '第 2 集']) fake.finish(fake.request(writer.id, '设计开场钩子', task).id, { reply: '钩子' })
  fake.finish(fake.request(writer.id, '第一轮请求', '共用会话').id, { reply: '第一轮回复' })
  fake.finish(fake.request(writer.id, '第二轮请求', '共用会话').id, { reply: '第二轮回复' })
  fake.finish(fake.request(board.id, '分镜的请求', '共用会话').id, { reply: '分镜的回复' })
  await openAgents(page, fake)

  const rows = sessionList(page).getByRole('button')
  await expect(rows).toHaveCount(3)
  await expect(rows.nth(0)).toContainText('共用会话')
  await expect(sessionList(page).getByRole('button', { name: /^第 1 集 已完成/ })).toHaveCount(1)
  await expect(sessionList(page).getByRole('button', { name: /^第 2 集 已完成/ })).toHaveCount(1)
  await expect(log(page).getByRole('article')).toHaveCount(2)
  await expect(turn(page, 1)).toContainText('第一轮回复')
  await expect(turn(page, 2)).toContainText('第二轮回复')

  await agentList(page).getByRole('button', { name: /分镜导演/ }).click()
  await expect(rows).toHaveCount(1)
  await expect(log(page).getByRole('article')).toHaveCount(1)
  await expect(turn(page, 1)).toContainText('分镜的回复')
})

test('processing status keeps its text when motion is reduced and shows the failure reason', async ({ page }) => {
  const fake = new AgentFake()
  const writer = fake.position('screenwriter', true)
  const pending = fake.request(writer.id, '改写初遇对白', '对白润色')
  await page.emulateMedia({ reducedMotion: 'no-preference' })
  await openAgents(page, fake)
  const marker = sessionList(page).locator('.row-status.processing')
  const animation = () => marker.evaluate(element => getComputedStyle(element, '::before').animationName)
  await expect(marker).toHaveText('处理中')
  expect(await animation()).toBe('orbit')

  await page.emulateMedia({ reducedMotion: 'reduce' })
  await expect(marker).toHaveText('处理中')
  expect(await animation()).toBe('none')

  fake.finish(pending.id, { error: '已达到本次请求的处理时限。' })
  await expect(sessionList(page).getByRole('button', { name: /对白润色/ })).toContainText('失败')
  await expect(turn(page, 1)).toContainText('失败')
  await expect(turn(page, 1)).toContainText('已达到本次请求的处理时限。')
})

test('the log opens at the latest turn and keeps the reader in place while turns arrive or older pages load', async ({ page }) => {
  const fake = new AgentFake()
  fake.pageSize = 10
  const writer = fake.position('screenwriter', true)
  for (let index = 1; index <= 25; index++) {
    fake.finish(fake.request(writer.id, `第 ${index} 个请求`, '长会话').id, { reply: `回复 ${index}\n${'台词。'.repeat(40)}` })
  }
  await openAgents(page, fake)
  const jump = page.getByRole('button', { name: '定位到最近 ↓' })
  const distanceToBottom = () => log(page).evaluate(element => element.scrollHeight - element.scrollTop - element.clientHeight)
  const top = (number: number) => turn(page, number).evaluate(element => element.getBoundingClientRect().top)

  await expect(turn(page, 25)).toBeInViewport()
  expect(await distanceToBottom()).toBeLessThan(2)
  await expect(jump).toBeHidden()
  await expect(log(page).getByRole('article')).toHaveCount(10)

  // Reading the oldest loaded turn: an earlier page loads above it without moving it.
  await turn(page, 16).scrollIntoViewIfNeeded()
  await log(page).evaluate(element => { element.scrollTop = 0 })
  await expect(jump).toBeVisible()
  const before = await top(16)
  await log(page).getByRole('button', { name: '加载更早的轮次' }).click()
  await expect(log(page).getByRole('article')).toHaveCount(20)
  expect(Math.abs(await top(16) - before)).toBeLessThan(2)

  // A new reply does not pull the reader down.
  fake.finish(fake.request(writer.id, '新的请求', '长会话').id, { reply: '新的回复' })
  await expect(turn(page, 26)).toBeAttached()
  expect(Math.abs(await top(16) - before)).toBeLessThan(2)

  // Jumping to the latest pins the log to the bottom for later replies.
  await jump.focus()
  await page.keyboard.press('Enter')
  await expect(jump).toBeHidden()
  await expect(log(page)).toBeFocused()
  fake.finish(fake.request(writer.id, '再一个请求', '长会话').id, { reply: '再一个回复' })
  await expect(turn(page, 27)).toBeInViewport()
  expect(await distanceToBottom()).toBeLessThan(2)
})

test('switching workspaces restores selections and reading place, shares the theme and pauses hidden polling', async ({ page }) => {
  const fake = new AgentFake()
  fake.position('screenwriter', true)
  const board = fake.position('storyboard_director', true)
  for (let index = 1; index <= 12; index++) {
    fake.finish(fake.request(board.id, `镜头 ${index}`, '电话亭').id, { reply: `镜头 ${index} 设计\n${'构图说明。'.repeat(30)}` })
  }
  fake.finish(fake.request(board.id, '另一场', '雨夜街道').id, { reply: '远景' })
  await openAgents(page, fake)

  await agentList(page).getByRole('button', { name: /分镜导演/ }).click()
  await sessionList(page).getByRole('button', { name: /电话亭/ }).click()
  await expect(turn(page, 12)).toBeInViewport()
  await turn(page, 5).evaluate(element => element.scrollIntoView({ block: 'start' }))
  const place = await log(page).evaluate(element => element.scrollTop)
  const workspaces = page.getByRole('navigation', { name: '工作区' })

  // Leave Agent management and come back to the same agent, session and place.
  await workspaces.getByRole('button', { name: '项目' }).click()
  await expect(page.getByRole('complementary', { name: '项目' })).toBeVisible()
  await page.getByRole('button', { name: '切换深色主题' }).click()
  let agentCalls = 0
  page.on('request', request => {
    if (/\/api\/v1\/agents/.test(request.url())) agentCalls++
  })
  await page.waitForTimeout(4500)
  expect(agentCalls).toBe(0)
  await workspaces.getByRole('button', { name: 'Agent 管理' }).click()
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
  await expect(agentList(page).getByRole('button', { name: /分镜导演/ })).toHaveAttribute('aria-pressed', 'true')
  await expect(sessionList(page).getByRole('button', { name: /电话亭/ })).toHaveAttribute('aria-pressed', 'true')
  expect(Math.abs(await log(page).evaluate(element => element.scrollTop) - place)).toBeLessThan(2)

  // Switching sessions and back keeps each place too.
  await sessionList(page).getByRole('button', { name: /雨夜街道/ }).click()
  await expect(turn(page, 1)).toContainText('远景')
  await sessionList(page).getByRole('button', { name: /电话亭/ }).click()
  await expect(turn(page, 12)).toBeAttached()
  expect(Math.abs(await log(page).evaluate(element => element.scrollTop) - place)).toBeLessThan(2)
})

test('the project view keeps its selected project and task tree while Agent management is open', async ({ page }) => {
  const examples = JSON.parse(readFileSync(resolve(import.meta.dirname, '../../../contracts/public-v1.examples.json'), 'utf8'))
  const fake = new AgentFake()
  await fake.install(page)
  // Routes added later win, so these published samples replace the fake's empty project list.
  await page.route(/\/api\/v1\/projects(\?.*)?$/, route => route.fulfill({ json: examples.projectList }))
  await page.route(/\/api\/v1\/projects\/[^/]+(\?.*)?$/, route => route.fulfill({ json: examples.projectDetail }))
  await page.route(/\/task-tree/, route => route.fulfill({ json: examples.taskTree }))
  await page.route(/\/tasks\//, route => route.fulfill({ json: examples.taskDetail }))
  await page.route(/\/episodes(\?.*)?$/, route => route.fulfill({ json: examples.episodeList }))
  await page.route(/\/assets(\?.*)?$/, route => route.fulfill({ json: examples.assetList }))
  await page.route(/\/deliveries/, route => route.fulfill({ json: examples.deliveries }))
  await page.goto('/')
  const root = page.getByLabel('任务画布').getByRole('group', { name: /^短剧制作，/ })
  await expect(root).toBeVisible()
  await expect(page.locator('.project-item[aria-pressed="true"]')).toContainText('Night Service')

  const workspaces = page.getByRole('navigation', { name: '工作区' })
  await workspaces.getByRole('button', { name: 'Agent 管理' }).click()
  await expect(page.getByRole('complementary', { name: '项目' })).toBeHidden()
  await workspaces.getByRole('button', { name: '项目' }).click()
  await expect(page.locator('.project-item[aria-pressed="true"]')).toContainText('Night Service')
  await expect(root).toBeInViewport()
  await page.getByRole('button', { name: '交付', exact: true }).click()
  const delivery = page.getByRole('article', { name: '第 1 集交付' })
  for (const label of ['原声粗剪 MP4', '字幕 WebVTT', '时间轴 JSON']) {
    await expect(delivery.getByRole('button', { name: new RegExp(label) })).toBeVisible()
  }
})

test('service outages are reported and stale model selections require confirmation', async ({ page }) => {
  const fake = new AgentFake()
  const writer = fake.position('screenwriter')
  fake.outage = 503
  await openAgents(page, fake)
  await expect(agentList(page).getByRole('alert')).toContainText('Agent 服务暂不可用')
  fake.outage = null
  await header(page).getByRole('button', { name: '配置模型' }).click()
  const dialog = page.getByRole('dialog', { name: /配置模型/ })
  await dialog.getByLabel('模型').selectOption('fixture-text-a')
  Object.assign(writer, { configVersion: 2, modelId: 'fixture-text-b', modelName: '测试模型 B' })
  await dialog.getByRole('button', { name: '保存' }).click()
  await expect(dialog.getByRole('alert')).toContainText('已在别处保存了第 2 版')
  await expect(dialog.getByRole('alert')).toContainText('测试模型 B')
  await expect(dialog.getByLabel('模型')).toHaveValue('fixture-text-a')
  expect(writer.modelId).toBe('fixture-text-b')
  await dialog.getByRole('button', { name: '保存' }).click()
  await expect(dialog).toBeHidden()
  expect(writer).toMatchObject({ configVersion: 3, modelId: 'fixture-text-a' })

  await header(page).getByRole('button', { name: '配置模型' }).click()
  await dialog.getByLabel('模型').selectOption('fixture-text-b')
  await page.route(`**/api/v1/agents/${writer.id}`, async route => {
    if (route.request().method() !== 'PATCH') return route.fallback()
    await route.fulfill({ status: 409, json: { code: 'agent_model_unavailable', detail: '该模型不支持图片。' } })
  })
  await dialog.getByRole('button', { name: '保存' }).click()
  await expect(dialog.getByRole('alert')).toHaveText('保存失败：该模型不支持图片。')
  await expect(dialog.getByLabel('模型')).toHaveValue('fixture-text-b')
})

test('new turns keep arriving while an old turn stays open across many pages', async ({ page }) => {
  const fake = new AgentFake()
  fake.pageSize = 2
  const writer = fake.position('screenwriter', true)
  fake.request(writer.id, '一直处理中的请求', '长会话')
  await openAgents(page, fake)
  await expect(turn(page, 1)).toContainText('处理中')
  // More newer turns than one poll follows (five pages of two).
  for (let index = 2; index <= 14; index++) {
    fake.finish(fake.request(writer.id, `请求 ${index}`, '长会话').id, { reply: `回复 ${index}` })
  }
  await expect(turn(page, 14)).toContainText('回复 14')
  await expect(turn(page, 1)).toContainText('处理中')

  // A later turn shown as unfinished, beyond the first refresh page, still receives its reply.
  const later = fake.request(writer.id, '较晚的请求', '长会话')
  await expect(turn(page, 15)).toContainText('处理中')
  fake.finish(later.id, { reply: '较晚的回复' })
  await expect(turn(page, 15)).toContainText('较晚的回复')
  await expect(turn(page, 1)).toContainText('处理中')

  // More separate open turns than one poll refreshes: the next poll continues where it stopped.
  const open = []
  for (let index = 16; index <= 29; index++) {
    const item = fake.request(writer.id, `请求 ${index}`, '长会话')
    if (index % 2) open.push(item)
    else fake.finish(item.id, { reply: `回复 ${index}` })
  }
  await expect(turn(page, 29)).toContainText('处理中')
  fake.finish(open.at(-1)!.id, { reply: '最后的回复' })
  await expect(turn(page, 29)).toContainText('最后的回复')
  // The earliest open turn is refreshed on every poll, however many later turns are open.
  const earliest = fake.sessions[0].turns[0]
  fake.finish(earliest.id, { reply: '第一轮终于完成' })
  await expect(turn(page, 1)).toContainText('第一轮终于完成', { timeout: 5_000 })
})
