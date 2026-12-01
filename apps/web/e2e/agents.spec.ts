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
const skillList = (page: Page) => page.getByRole('complementary', { name: '技能列表' })
const skillDetail = (page: Page) => page.getByRole('region', { name: '技能详情' })

async function openAgents(page: Page, fake: AgentFake) {
  await fake.install(page)
  await page.goto('/')
  await page.getByRole('navigation', { name: '工作区' }).getByRole('button', { name: 'Agent 管理' }).click()
  await expect(page.getByRole('heading', { name: 'Agent 管理' })).toBeVisible()
}

async function editAgent(page: Page, name: string, change: (dialog: ReturnType<Page['getByRole']>) => Promise<void>) {
  await agentList(page).getByRole('button', { name: new RegExp(name) }).click()
  await header(page).getByRole('button', { name: '编辑' }).click()
  const dialog = page.getByRole('dialog', { name: '编辑 Agent' })
  await change(dialog)
  await dialog.getByRole('button', { name: '保存' }).click()
  await expect(dialog).toBeHidden()
}

test('create, edit while a request runs, start and stop an agent', async ({ page }) => {
  const fake = new AgentFake()
  fake.addSkill('分场结构', '用场号标记场景。', '统一剧本场次格式')
  fake.addSkill('角色一致性')
  await openAgents(page, fake)
  await expect(agentList(page)).toContainText('还没有 Agent')

  await agentList(page).getByRole('button', { name: '＋ 新建' }).click()
  const create = page.getByRole('dialog', { name: '新建专业 Agent' })
  await create.getByLabel('名称').fill('短剧编剧')
  await create.getByLabel('模型').selectOption({ label: '测试模型 B' })
  await create.getByLabel('提示词').fill('为竖屏短剧写节奏明确的剧本。')
  await create.getByLabel('分场结构').check()
  await create.getByLabel('角色一致性').check()
  await create.getByRole('button', { name: '保存' }).click()
  await expect(create).toBeHidden()

  // The new agent is selected and stopped; reopening the form shows what was saved.
  const row = agentList(page).getByRole('button', { name: /短剧编剧/ })
  await expect(row).toHaveAttribute('aria-pressed', 'true')
  await expect(row).toContainText('已停止')
  await expect(header(page)).toContainText('测试模型 B')
  await header(page).getByRole('button', { name: '编辑' }).click()
  const edit = page.getByRole('dialog', { name: '编辑 Agent' })
  await expect(edit.getByLabel('名称')).toHaveValue('短剧编剧')
  await expect(edit.getByLabel('模型')).toHaveValue('fixture-text-b')
  await expect(edit.getByLabel('提示词')).toHaveValue('为竖屏短剧写节奏明确的剧本。')
  await expect(edit.getByLabel('分场结构')).toBeChecked()
  await expect(edit.getByLabel('角色一致性')).toBeChecked()
  await edit.getByRole('button', { name: '取消' }).click()
  const agent = fake.agentNamed('短剧编剧')
  expect(agent.skillIds).toEqual(fake.skills.map(skill => skill.id))

  // Started agents take requests.
  await header(page).getByRole('button', { name: '启动' }).click()
  await expect(header(page).getByRole('status')).toHaveText('已启动')
  const first = fake.request(agent.id, '续写第 2 集开场。', '第 2 集')
  await expect(sessionList(page).getByRole('button', { name: /第 2 集/ })).toContainText('处理中')
  await expect(turn(page, 1)).toContainText('处理中')

  // Editing while the request runs keeps the accepted turn going and saves a new version.
  await editAgent(page, '短剧编剧', async dialog => {
    await dialog.getByLabel('提示词').fill('改为悬疑基调。')
    await dialog.getByLabel('角色一致性').uncheck()
  })
  expect(agent).toMatchObject({ configVersion: 2, prompt: '改为悬疑基调。', skillIds: [fake.skills[0].id] })
  await expect(turn(page, 1)).toContainText('处理中')
  fake.finish(first.id, { reply: '内景 · 林夏家 · 清晨' })
  await expect(turn(page, 1)).toContainText('内景 · 林夏家 · 清晨')

  // Stopping keeps history readable; the service rejects new requests until restarted.
  const second = fake.request(agent.id, '把揭晓往后移一拍。', '第 2 集')
  await header(page).getByRole('button', { name: '停止' }).click()
  await expect(header(page).getByRole('status')).toHaveText('已停止')
  expect(() => fake.request(agent.id, '停止后的请求')).toThrow()
  fake.finish(second.id, { reply: '她先按住外放键。' })
  await expect(turn(page, 2)).toContainText('她先按住外放键。')
  await expect(turn(page, 1)).toContainText('内景 · 林夏家 · 清晨')
  await header(page).getByRole('button', { name: '启动' }).click()
  await expect(header(page).getByRole('status')).toHaveText('已启动')
  fake.request(agent.id, '再次启动后的请求', '第 2 集')
  await expect(turn(page, 3)).toContainText('再次启动后的请求')
})

test('deleting explains started or busy agents and removes stopped ones with their history', async ({ page }) => {
  const fake = new AgentFake()
  const writer = fake.addAgent('短剧编剧', { status: 'started' })
  fake.addAgent('分镜设计')
  const pending = fake.request(writer.id, '处理中的请求', '会话一')
  await openAgents(page, fake)

  const attempt = async (title: string) => {
    await header(page).getByRole('button', { name: '删除' }).click()
    const dialog = page.getByRole('dialog', { name: title })
    await expect(dialog).toBeVisible()
    return dialog
  }
  let dialog = await attempt('暂时无法删除')
  await expect(dialog).toContainText('当前有请求正在处理')
  // The request ends while the refusal is open: it stays a refusal rather than becoming a deletion.
  fake.finish(pending.id, { reply: '完成' })
  await expect(sessionList(page)).toContainText('已完成')
  await expect(dialog).toContainText('当前有请求正在处理')
  await expect(dialog.getByRole('button', { name: '确认删除' })).toHaveCount(0)
  await dialog.getByRole('button', { name: '知道了' }).click()
  dialog = await attempt('暂时无法删除')
  await expect(dialog).toContainText('请先停止这个 Agent')
  await dialog.getByRole('button', { name: '知道了' }).click()

  await header(page).getByRole('button', { name: '停止' }).click()
  await expect(header(page).getByRole('status')).toHaveText('已停止')
  dialog = await attempt('删除 Agent')
  await expect(dialog).toContainText('删除「短剧编剧」及其全部会话记录')
  await dialog.getByRole('button', { name: '确认删除' }).click()
  await expect(dialog).toBeHidden()
  await expect(agentList(page).getByRole('button', { name: /短剧编剧/ })).toHaveCount(0)
  await expect(agentList(page).getByRole('button', { name: /分镜设计/ })).toHaveAttribute('aria-pressed', 'true')
  await expect(sessionList(page)).toContainText('还没有会话')
  expect(fake.sessions).toHaveLength(0)

  // When the agent a confirmation was opened for is deleted elsewhere, the confirmation closes
  // instead of applying to whichever agent is selected next.
  fake.addAgent('对白校对')
  await expect(agentList(page).getByRole('button', { name: /对白校对/ })).toBeVisible()
  dialog = await attempt('删除 Agent')
  await expect(dialog).toContainText('删除「分镜设计」')
  fake.agents = fake.agents.filter(item => item.name !== '分镜设计')
  await expect(agentList(page).getByRole('button', { name: /对白校对/ })).toHaveAttribute('aria-pressed', 'true')
  await expect(dialog).toBeHidden()
  expect(fake.agents.map(item => item.name)).toEqual(['对白校对'])
})

test('a shared skill lists its agents, updates once and is deletable after the last unmount', async ({ page }) => {
  const fake = new AgentFake()
  fake.addSkill('镜头语言', '根据情绪选择景别。')
  fake.addAgent('分镜设计')
  fake.addAgent('分镜复核')
  await openAgents(page, fake)
  for (const name of ['分镜设计', '分镜复核']) {
    await editAgent(page, name, dialog => dialog.getByLabel('镜头语言').check())
  }

  await page.getByRole('button', { name: '技能库' }).click()
  await expect(skillDetail(page).getByLabel('已挂载的 Agent')).toHaveText(/分镜设计.*分镜复核/)
  await expect(skillDetail(page).getByRole('button', { name: '删除' })).toBeDisabled()

  await skillDetail(page).getByRole('button', { name: '编辑' }).click()
  const edit = page.getByRole('dialog', { name: '编辑技能' })
  await edit.getByLabel('技能内容').fill('以观众需要看到的内容检验每次切换。')
  await edit.getByRole('button', { name: '保存' }).click()
  await expect(skillDetail(page)).toContainText('以观众需要看到的内容检验每次切换。')
  expect(fake.skills[0].version).toBe(2)

  await page.getByRole('button', { name: '专业 Agent' }).click()
  for (const name of ['分镜设计', '分镜复核']) {
    await editAgent(page, name, dialog => dialog.getByLabel('镜头语言').uncheck())
  }
  await page.getByRole('button', { name: '技能库' }).click()
  await expect(skillDetail(page)).toContainText('未挂载')
  await skillDetail(page).getByRole('button', { name: '删除' }).click()
  const confirm = page.getByRole('dialog', { name: '删除技能' })
  await confirm.getByRole('button', { name: '确认删除' }).click()
  await expect(skillList(page)).toContainText('还没有技能')
})

test('sessions belong to one agent: unnamed requests split, named requests continue', async ({ page }) => {
  const fake = new AgentFake()
  const writer = fake.addAgent('短剧编剧', { status: 'started' })
  const board = fake.addAgent('分镜设计', { status: 'started' })
  for (const request of [writer, writer]) fake.finish(fake.request(request.id, '设计开场钩子').id, { reply: '钩子' })
  fake.finish(fake.request(writer.id, '第一轮请求', '共用会话').id, { reply: '第一轮回复' })
  fake.finish(fake.request(writer.id, '第二轮请求', '共用会话').id, { reply: '第二轮回复' })
  fake.finish(fake.request(board.id, '分镜的请求', '共用会话').id, { reply: '分镜的回复' })
  await openAgents(page, fake)

  const rows = sessionList(page).getByRole('button')
  await expect(rows).toHaveCount(3)
  await expect(rows.nth(0)).toContainText('共用会话')
  await expect(sessionList(page).getByRole('button', { name: /^设计开场钩子 已完成/ })).toHaveCount(1)
  await expect(sessionList(page).getByRole('button', { name: /^设计开场钩子 \(2\)/ })).toHaveCount(1)
  await expect(log(page).getByRole('article')).toHaveCount(2)
  await expect(turn(page, 1)).toContainText('第一轮回复')
  await expect(turn(page, 2)).toContainText('第二轮回复')

  await agentList(page).getByRole('button', { name: /分镜设计/ }).click()
  await expect(rows).toHaveCount(1)
  await expect(log(page).getByRole('article')).toHaveCount(1)
  await expect(turn(page, 1)).toContainText('分镜的回复')
})

test('processing status keeps its text when motion is reduced and shows the failure reason', async ({ page }) => {
  const fake = new AgentFake()
  const writer = fake.addAgent('短剧编剧', { status: 'started' })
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
  const writer = fake.addAgent('短剧编剧', { status: 'started' })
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
  fake.addAgent('短剧编剧', { status: 'started' })
  const board = fake.addAgent('分镜设计', { status: 'started' })
  for (let index = 1; index <= 12; index++) {
    fake.finish(fake.request(board.id, `镜头 ${index}`, '电话亭').id, { reply: `镜头 ${index} 设计\n${'构图说明。'.repeat(30)}` })
  }
  fake.finish(fake.request(board.id, '另一场', '雨夜街道').id, { reply: '远景' })
  fake.addSkill('分场结构')
  fake.addSkill('镜头语言')
  await openAgents(page, fake)

  await agentList(page).getByRole('button', { name: /分镜设计/ }).click()
  await sessionList(page).getByRole('button', { name: /电话亭/ }).click()
  await expect(turn(page, 12)).toBeInViewport()
  await turn(page, 5).evaluate(element => element.scrollIntoView({ block: 'start' }))
  const place = await log(page).evaluate(element => element.scrollTop)
  const workspaces = page.getByRole('navigation', { name: '工作区' })

  // Leave from the agents tab and come back to the same agent, session and place.
  await workspaces.getByRole('button', { name: '项目' }).click()
  await expect(page.getByRole('complementary', { name: '项目' })).toBeVisible()
  await page.getByRole('button', { name: '切换深色主题' }).click()
  let agentCalls = 0
  page.on('request', request => {
    if (/\/api\/v1\/(agents|skills)/.test(request.url())) agentCalls++
  })
  await page.waitForTimeout(4500)
  expect(agentCalls).toBe(0)
  await workspaces.getByRole('button', { name: 'Agent 管理' }).click()
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
  await expect(agentList(page).getByRole('button', { name: /分镜设计/ })).toHaveAttribute('aria-pressed', 'true')
  await expect(sessionList(page).getByRole('button', { name: /电话亭/ })).toHaveAttribute('aria-pressed', 'true')
  expect(Math.abs(await log(page).evaluate(element => element.scrollTop) - place)).toBeLessThan(2)

  // Switching sessions and back keeps each place too.
  await sessionList(page).getByRole('button', { name: /雨夜街道/ }).click()
  await expect(turn(page, 1)).toContainText('远景')
  await sessionList(page).getByRole('button', { name: /电话亭/ }).click()
  await expect(turn(page, 12)).toBeAttached()
  expect(Math.abs(await log(page).evaluate(element => element.scrollTop) - place)).toBeLessThan(2)

  // The skills tab and its selection are restored as well.
  await page.getByRole('button', { name: '技能库' }).click()
  await skillList(page).getByRole('button', { name: /镜头语言/ }).click()
  await workspaces.getByRole('button', { name: '项目' }).click()
  await workspaces.getByRole('button', { name: 'Agent 管理' }).click()
  await expect(page.getByRole('button', { name: '技能库' })).toHaveAttribute('aria-pressed', 'true')
  await expect(skillList(page).getByRole('button', { name: /镜头语言/ })).toHaveAttribute('aria-pressed', 'true')
  await page.getByRole('button', { name: '专业 Agent' }).click()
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
})

test('service outages are reported and stale edits keep the typed changes', async ({ page }) => {
  const fake = new AgentFake()
  const writer = fake.addAgent('短剧编剧')
  fake.outage = 503
  await openAgents(page, fake)
  await expect(agentList(page).getByRole('alert')).toContainText('Agent 服务暂不可用')
  fake.outage = null
  await expect(agentList(page).getByRole('button', { name: /短剧编剧/ })).toBeVisible()

  await header(page).getByRole('button', { name: '编辑' }).click()
  const dialog = page.getByRole('dialog', { name: '编辑 Agent' })
  await dialog.getByLabel('名称').fill('短剧主笔')
  // Another member saved a different model first.
  Object.assign(writer, { configVersion: 2, modelId: 'fixture-text-b', modelName: '测试模型 B' })
  // Hold the save so the pending state can be checked: fields are read-only, nothing typed is lost.
  let release = () => {}
  const held = new Promise<void>(resolve => { release = resolve })
  await page.route(`**/api/v1/agents/${writer.id}`, async route => {
    if (route.request().method() === 'PATCH') await held
    await route.fallback()
  })
  await dialog.getByRole('button', { name: '保存' }).click()
  await expect(dialog.getByLabel('名称')).toBeDisabled()
  release()
  await expect(dialog.getByRole('alert')).toContainText('已在别处保存了第 2 版')
  await expect(dialog.getByLabel('名称')).toHaveValue('短剧主笔')
  await expect(dialog.getByLabel('模型')).toHaveValue('fixture-text-b')
  await dialog.getByRole('button', { name: '保存' }).click()
  await expect(dialog).toBeHidden()
  await expect(header(page).getByRole('heading')).toHaveText('短剧主笔')
  // The retry sent only the name, so the other member's model change survives.
  expect(writer).toMatchObject({ configVersion: 3, name: '短剧主笔', modelId: 'fixture-text-b' })

  // Any other conflict keeps the draft as typed and shows the service's reason, even if the
  // version moved meanwhile.
  await header(page).getByRole('button', { name: '编辑' }).click()
  await dialog.getByLabel('提示词').fill('新的提示词')
  Object.assign(writer, { configVersion: 4, prompt: '别人的提示词' })
  await page.route(`**/api/v1/agents/${writer.id}`, async route => {
    if (route.request().method() !== 'PATCH') return route.fallback()
    await route.fulfill({ status: 409, json: { code: 'agent_model_unavailable', detail: 'The Agent model is no longer configured.' } })
  })
  await dialog.getByRole('button', { name: '保存' }).click()
  await expect(dialog.getByRole('alert')).toHaveText('保存失败：The Agent model is no longer configured.')
  await expect(dialog.getByLabel('提示词')).toHaveValue('新的提示词')
})

test('new turns keep arriving while an old turn stays open across many pages', async ({ page }) => {
  const fake = new AgentFake()
  fake.pageSize = 2
  const writer = fake.addAgent('短剧编剧', { status: 'started' })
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

async function chooseTemplate(page: Page, dialog: ReturnType<Page['getByRole']>, name: string, text: string | Buffer) {
  const chooser = page.waitForEvent('filechooser')
  await dialog.getByRole('button', { name: '从 .md 导入' }).click()
  await (await chooser).setFiles({ name, mimeType: 'text/markdown', buffer: Buffer.isBuffer(text) ? text : Buffer.from(text) })
}

async function downloaded(page: Page, click: () => Promise<void>) {
  const download = page.waitForEvent('download')
  await click()
  const file = await download
  return { name: file.suggestedFilename(), text: readFileSync(await file.path(), 'utf8') }
}

test('an exported agent template creates the same agent, and unmatched or broken templates are reported', async ({ page }) => {
  const fake = new AgentFake()
  // One skill per page, so matching by name must read the whole library.
  fake.pageSize = 1
  const scenes = fake.addSkill('分场结构')
  const cast = fake.addSkill('角色一致性')
  fake.addSkill('重名')
  fake.addSkill('重名')
  const source = fake.addAgent('悬疑编剧', { skillIds: [cast.id, scenes.id] })
  Object.assign(source, { modelId: 'fixture-text-b', modelName: '测试模型 B', prompt: '第一行\n---\n# 不是标题\n' })
  await openAgents(page, fake)

  await agentList(page).getByRole('button', { name: /悬疑编剧/ }).click()
  const exported = await downloaded(page, () => header(page).getByRole('button', { name: '导出' }).click())
  expect(exported).toEqual({
    name: '悬疑编剧.md',
    text: '---\nname: 悬疑编剧\nmodel: fixture-text-b\nskills:\n  - 角色一致性\n  - 分场结构\n---\n\n第一行\n---\n# 不是标题\n\n',
  })

  await agentList(page).getByRole('button', { name: '＋ 新建' }).click()
  const create = page.getByRole('dialog', { name: '新建专业 Agent' })
  await create.getByLabel('名称').fill('手填的名称')
  await chooseTemplate(page, create, exported.name, exported.text)
  await expect(create.getByRole('status')).toHaveText('已导入「悬疑编剧.md」。')
  await expect(create.getByLabel('名称')).toHaveValue('悬疑编剧')
  await expect(create.getByLabel('模型')).toHaveValue('fixture-text-b')
  await expect(create.getByLabel('提示词')).toHaveValue(source.prompt)
  await expect(create.getByLabel('分场结构')).toBeChecked()
  await expect(create.getByLabel('角色一致性')).toBeChecked()

  // A broken file is refused and leaves the form as it was.
  await chooseTemplate(page, create, 'broken.md', '---\nname: 坏模板\n正文')
  await expect(create.getByRole('alert')).toHaveText('导入失败：frontmatter 缺少结尾的「---」。')
  await chooseTemplate(page, create, 'gbk.md', Buffer.from([0xd6, 0xd0, 0xce, 0xc4]))
  await expect(create.getByRole('alert')).toHaveText('导入失败：模板文件不是 UTF-8 编码。')
  await expect(create.getByLabel('名称')).toHaveValue('悬疑编剧')

  await create.getByLabel('名称').fill('悬疑编剧（副本）')
  await create.getByRole('button', { name: '保存' }).click()
  await expect(create).toBeHidden()
  expect(fake.agentNamed('悬疑编剧（副本）')).toMatchObject({
    modelId: 'fixture-text-b', prompt: source.prompt, skillIds: [cast.id, scenes.id], status: 'stopped',
  })

  // Models and skills that cannot be matched are listed; the rest is filled in.
  await agentList(page).getByRole('button', { name: '＋ 新建' }).click()
  await chooseTemplate(page, create, '分镜.md', '---\nmodel: 不存在的模型\nskills: [分场结构, 镜头语言, 重名]\ntools: Read\n---\n拆分镜头。')
  const status = create.getByRole('status')
  await expect(status).toContainText('已导入「分镜.md」，请检查：')
  await expect(status.getByRole('listitem')).toHaveText([
    '已忽略未识别的字段：tools', '模型「不存在的模型」不可用，请手动选择。', '未找到技能：镜头语言', '有多个同名技能，请手动勾选：重名',
  ])
  await expect(create.getByLabel('名称')).toHaveValue('分镜')
  await expect(create.getByLabel('模型')).toHaveValue('')
  await expect(create.getByLabel('提示词')).toHaveValue('拆分镜头。')
  await expect(create.getByLabel('分场结构')).toBeChecked()
  // Unmounted skills on pages the list has not loaded appear only after loading more.
  await expect(create.getByLabel('角色一致性')).toHaveCount(0)
  await create.getByRole('button', { name: '加载更多技能' }).click()
  await expect(create.getByLabel('角色一致性')).not.toBeChecked()
  await expect(create.getByRole('button', { name: '保存' })).toBeDisabled()
  await create.getByRole('button', { name: '取消' }).click()

  // Editing an agent does not offer import.
  await header(page).getByRole('button', { name: '编辑' }).click()
  await expect(page.getByRole('dialog', { name: '编辑 Agent' }).getByRole('button', { name: '从 .md 导入' })).toHaveCount(0)
})

test('a skill exports to a template that creates the same skill', async ({ page }) => {
  const fake = new AgentFake()
  fake.addSkill('镜头语言', '根据情绪选择景别。\n\n近景用于情绪。', '分镜: 景别规则')
  await openAgents(page, fake)
  await page.getByRole('button', { name: '技能库' }).click()

  const exported = await downloaded(page, () => skillDetail(page).getByRole('button', { name: '导出' }).click())
  expect(exported).toEqual({
    name: '镜头语言.md',
    text: '---\nname: 镜头语言\ndescription: "分镜: 景别规则"\n---\n\n根据情绪选择景别。\n\n近景用于情绪。\n',
  })

  await skillList(page).getByRole('button', { name: '＋ 新建' }).click()
  const create = page.getByRole('dialog', { name: '新建技能' })
  await chooseTemplate(page, create, exported.name, exported.text.replace('name: 镜头语言', 'name: 镜头语言 v2'))
  await expect(create.getByLabel('名称')).toHaveValue('镜头语言 v2')
  await expect(create.getByLabel('用途（可选）')).toHaveValue('分镜: 景别规则')
  await expect(create.getByLabel('技能内容')).toHaveValue('根据情绪选择景别。\n\n近景用于情绪。')
  await create.getByRole('button', { name: '保存' }).click()
  await expect(create).toBeHidden()
  expect(fake.skills.at(-1)).toMatchObject({ name: '镜头语言 v2', description: '分镜: 景别规则', content: '根据情绪选择景别。\n\n近景用于情绪。' })
})

test('importing locks the form until applied, shows skills from later pages and mounts none if the library fails', async ({ page }) => {
  const fake = new AgentFake()
  fake.pageSize = 1
  fake.addSkill('分场结构')
  const cast = fake.addSkill('角色一致性')
  await openAgents(page, fake)
  let release = () => {}
  const held = new Promise<void>(resolve => { release = resolve })
  let failing = false
  // Later skill pages wait, then fail once `failing` is set; the first page is answered as usual.
  await page.route(/\/api\/v1\/skills\?.*cursor=/, async route => {
    await held
    if (failing) return route.fulfill({ status: 503, json: { code: 'agent_service_unavailable', detail: 'down' } })
    return route.fallback()
  })

  await agentList(page).getByRole('button', { name: '＋ 新建' }).click()
  const create = page.getByRole('dialog', { name: '新建专业 Agent' })
  await create.getByLabel('模型').selectOption({ label: '测试模型 A' })
  await create.getByLabel('名称').fill('手填')
  await chooseTemplate(page, create, '编剧.md', '---\nskills: [角色一致性]\n---\n提示')
  await expect(create.getByRole('button', { name: '正在导入' })).toBeDisabled()
  await expect(create.getByLabel('名称')).toBeDisabled()
  await expect(create.getByLabel('模型')).toBeDisabled()
  await expect(create.getByRole('button', { name: '保存' })).toBeDisabled()
  release()

  await expect(create.getByRole('status')).toHaveText('已导入「编剧.md」。')
  await expect(create.getByLabel('名称')).toBeEnabled()
  await expect(create.getByLabel('名称')).toHaveValue('编剧')
  await expect(create.getByLabel('模型')).toHaveValue('fixture-text-a')
  // The skill sits on a page the form's list has not loaded; it stays listed through later polls
  // of that list, and can be unmounted and mounted again.
  await expect(create.getByLabel('角色一致性')).toBeChecked()
  await expect(create.getByLabel('分场结构')).not.toBeChecked()
  await expect(create.getByRole('button', { name: '加载更多技能' })).toBeVisible()
  // Renaming the first-page skill shows when a poll of the list has been applied.
  fake.skills[0].name = '分场结构 v2'
  await expect(create.getByLabel('分场结构 v2')).toBeVisible()
  await create.getByLabel('角色一致性').uncheck()
  fake.skills[0].name = '分场结构 v3'
  await expect(create.getByLabel('分场结构 v3')).toBeVisible()
  await expect(create.getByLabel('角色一致性')).not.toBeChecked()
  await create.getByLabel('角色一致性').check()

  failing = true
  await chooseTemplate(page, create, '分镜.md', '---\nskills: [分场结构]\n---\n拆分镜头。')
  await expect(create.getByRole('status')).toContainText('技能库读取失败，未导入技能：分场结构')
  await expect(create.getByLabel('提示词')).toHaveValue('拆分镜头。')
  await expect(create.getByLabel('角色一致性')).toBeChecked()
  await expect(create.getByLabel('分场结构')).not.toBeChecked()

  failing = false
  await create.getByRole('button', { name: '保存' }).click()
  await expect(create).toBeHidden()
  expect(fake.agentNamed('分镜')).toMatchObject({ modelId: 'fixture-text-a', prompt: '拆分镜头。', skillIds: [cast.id] })
})

test('a mounted skill deleted after import stays listed through another import, so it can be unmounted', async ({ page }) => {
  const fake = new AgentFake()
  fake.pageSize = 1
  fake.addSkill('分场结构')
  const cast = fake.addSkill('角色一致性')
  await openAgents(page, fake)

  await agentList(page).getByRole('button', { name: '＋ 新建' }).click()
  const create = page.getByRole('dialog', { name: '新建专业 Agent' })
  await chooseTemplate(page, create, '编剧.md', '---\nmodel: fixture-text-a\nskills: [角色一致性]\n---\n提示')
  await expect(create.getByLabel('角色一致性')).toBeChecked()

  // The skill is deleted elsewhere; a template that names no skills keeps the mounted one listed.
  fake.skills = fake.skills.filter(skill => skill !== cast)
  await chooseTemplate(page, create, '改写.md', '---\nname: 改写\n---\n新的提示')
  await expect(create.getByRole('status')).toHaveText('已导入「改写.md」。')
  await expect(create.getByLabel('提示词')).toHaveValue('新的提示')
  await expect(create.getByLabel('角色一致性')).toBeChecked()
  await create.getByLabel('角色一致性').uncheck()
  await create.getByRole('button', { name: '保存' }).click()
  await expect(create).toBeHidden()
  expect(fake.agentNamed('改写')).toMatchObject({ prompt: '新的提示', skillIds: [] })
})

test('an unmounted skill deleted after import is no longer offered after another import', async ({ page }) => {
  const fake = new AgentFake()
  fake.pageSize = 1
  fake.addSkill('分场结构')
  const cast = fake.addSkill('角色一致性')
  await openAgents(page, fake)

  await agentList(page).getByRole('button', { name: '＋ 新建' }).click()
  const create = page.getByRole('dialog', { name: '新建专业 Agent' })
  await chooseTemplate(page, create, '编剧.md', '---\nmodel: fixture-text-a\nskills: [角色一致性]\n---\n提示')
  await expect(create.getByLabel('角色一致性')).toBeChecked()
  await create.getByLabel('角色一致性').uncheck()

  fake.skills = fake.skills.filter(skill => skill !== cast)
  await chooseTemplate(page, create, '改写.md', '---\nname: 改写\n---\n新的提示')
  await expect(create.getByRole('status')).toHaveText('已导入「改写.md」。')
  await expect(create.getByLabel('角色一致性')).toHaveCount(0)
  await create.getByRole('button', { name: '保存' }).click()
  await expect(create).toBeHidden()
  expect(fake.agentNamed('改写')).toMatchObject({ prompt: '新的提示', skillIds: [] })
})

test('an unmounted skill deleted after import is not offered by the list loaded before the next import', async ({ page }) => {
  const fake = new AgentFake()
  const scenes = fake.addSkill('分场结构')
  const cast = fake.addSkill('角色一致性')
  await openAgents(page, fake)
  // In `stale` mode list polls answer with the library as it was plus a marker skill, whose
  // appearance shows that poll has reached the page. `import` answers the next read as the library
  // is (the import's own read) and every read after it too.
  const summary = (skill: { id: string; name: string }) => ({ id: skill.id, name: skill.name, description: '', version: 1 })
  let mode: 'fresh' | 'stale' | 'import' = 'fresh'
  await page.route(/\/api\/v1\/skills\?limit=200$/, route => {
    if (mode !== 'stale') {
      mode = 'fresh'
      return route.fallback()
    }
    const marker = { id: '00000000-0000-4000-9000-000000000001', name: '轮询标记' }
    return route.fulfill({ json: { items: [scenes, cast, marker].map(summary), nextCursor: null } })
  })

  await agentList(page).getByRole('button', { name: '＋ 新建' }).click()
  const create = page.getByRole('dialog', { name: '新建专业 Agent' })
  await chooseTemplate(page, create, '编剧.md', '---\nmodel: fixture-text-a\nskills: [角色一致性]\n---\n提示')
  await expect(create.getByLabel('角色一致性')).toBeChecked()
  await create.getByLabel('角色一致性').uncheck()

  // The skill is deleted, but the list the form has loaded still shows it.
  fake.skills = fake.skills.filter(skill => skill !== cast)
  mode = 'stale'
  await expect(create.getByLabel('轮询标记')).toBeVisible()
  await expect(create.getByLabel('角色一致性')).toBeVisible()

  // Once the import is applied the list it found outdated no longer offers the deleted skill, even
  // before the list is read again.
  mode = 'import'
  await chooseTemplate(page, create, '改写.md', '---\nname: 改写\n---\n新的提示')
  await expect(create.getByRole('status')).toHaveText('已导入「改写.md」。')
  expect(await create.getByLabel('角色一致性').count()).toBe(0)
  // The list then catches up with the library.
  await expect(create.getByLabel('轮询标记')).toHaveCount(0)
  await expect(create.getByLabel('角色一致性')).toHaveCount(0)
  await expect(create.getByLabel('分场结构')).toBeVisible()
})

test('a skill created while an import waits for models is listed', async ({ page }) => {
  const fake = new AgentFake()
  fake.addSkill('分场结构')
  await openAgents(page, fake)
  // The model list fails to load, so the import reads it again; that read is then held while a
  // new skill is created and a list poll brings it in.
  let modelsHeld = false
  let releaseModels = () => {}
  const released = new Promise<void>(resolve => { releaseModels = resolve })
  await page.route('**/api/v1/agent-models', async route => {
    if (!modelsHeld) return route.fulfill({ status: 503, json: { code: 'agent_service_unavailable', detail: 'down' } })
    await released
    return route.fallback()
  })
  await agentList(page).getByRole('button', { name: '＋ 新建' }).click()
  const create = page.getByRole('dialog', { name: '新建专业 Agent' })
  await expect(create.getByLabel('分场结构')).toBeVisible()
  await expect(create.getByText('模型列表读取失败')).toBeVisible()

  modelsHeld = true
  await chooseTemplate(page, create, '编剧.md', '---\nmodel: fixture-text-a\n---\n提示')
  await expect(create.getByRole('button', { name: '正在导入' })).toBeVisible()
  fake.addSkill('新建技能')
  await expect(create.getByLabel('新建技能')).toBeVisible()
  releaseModels()
  await expect(create.getByRole('status')).toHaveText('已导入「编剧.md」。')
  await expect(create.getByLabel('模型')).toHaveValue('fixture-text-a')
  expect(await create.getByLabel('新建技能').count()).toBe(1)
  // It stays listed through later reads of the list as well.
  fake.addSkill('再建技能')
  await expect(create.getByLabel('再建技能')).toBeVisible()
  await expect(create.getByLabel('新建技能')).toBeVisible()
})

test('a list response from before the import cannot bring back a skill the import found deleted', async ({ page }) => {
  const fake = new AgentFake()
  const scenes = fake.addSkill('分场结构')
  await openAgents(page, fake)
  await agentList(page).getByRole('button', { name: '＋ 新建' }).click()
  const create = page.getByRole('dialog', { name: '新建专业 Agent' })
  await expect(create.getByLabel('分场结构')).toBeVisible()

  // The next list poll is held and later answered as the library was before 镜头语言 was deleted;
  // the import's own read waits until that old answer has been sent.
  const deleted = { id: '00000000-0000-4000-9000-000000000001', name: '镜头语言', description: '', version: 1 }
  let answerOld = () => {}
  const held = new Promise<void>(resolve => {
    let calls = 0
    let openImportRead = () => {}
    const importRead = new Promise<void>(open => { openImportRead = open })
    void page.route(/\/api\/v1\/skills\?limit=200$/, async route => {
      calls++
      if (calls === 1) {
        answerOld = () => {
          void route.fulfill({ json: { items: [{ ...scenes, description: '' }, deleted].map(({ id, name, description, version }) => ({ id, name, description, version })), nextCursor: null } })
          openImportRead()
        }
        resolve()
        return
      }
      if (calls === 2) await importRead
      return route.fallback()
    })
  })
  await held
  await chooseTemplate(page, create, '编剧.md', '---\nmodel: fixture-text-a\n---\n提示')
  answerOld()
  await expect(create.getByRole('status')).toHaveText('已导入「编剧.md」。')
  // Checked well within the 2 s poll interval, before a fresh poll could drop the skill anyway.
  await expect(create.getByLabel('镜头语言')).toHaveCount(0, { timeout: 500 })
  // A skill created after the import shows once a later poll has been applied, which it still is not.
  fake.addSkill('新建技能')
  await expect(create.getByLabel('新建技能')).toBeVisible()
  await expect(create.getByLabel('镜头语言')).toHaveCount(0)
})

test('a page of skills requested before an import still arrives', async ({ page }) => {
  const fake = new AgentFake()
  fake.pageSize = 1
  fake.addSkill('分场结构')
  fake.addSkill('角色一致性')
  await openAgents(page, fake)
  await agentList(page).getByRole('button', { name: '＋ 新建' }).click()
  const create = page.getByRole('dialog', { name: '新建专业 Agent' })
  await expect(create.getByLabel('分场结构')).toBeVisible()

  // The page the user asks for is held until the import has been applied.
  let releasePage = () => {}
  const pageHeld = new Promise<void>(resolve => { releasePage = resolve })
  let asked = () => {}
  const pageAsked = new Promise<void>(resolve => { asked = resolve })
  let first = true
  await page.route(/\/api\/v1\/skills\?.*cursor=/, async route => {
    if (!first) return route.fallback()
    first = false
    asked()
    await pageHeld
    return route.fallback()
  })
  await create.getByRole('button', { name: '加载更多技能' }).click()
  await pageAsked
  await chooseTemplate(page, create, '编剧.md', '---\nmodel: fixture-text-a\n---\n提示')
  await expect(create.getByRole('status')).toHaveText('已导入「编剧.md」。')
  releasePage()
  await expect(create.getByLabel('角色一致性')).toBeVisible()
  await expect(create.getByLabel('角色一致性')).not.toBeChecked()
})
