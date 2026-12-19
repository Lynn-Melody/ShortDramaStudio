import type { Page, Route } from '@playwright/test'
import type { components } from '../src/api.d'

type Schemas = components['schemas']
type Agent = Schemas['AgentDetail']
const positions: [Agent['role'], string, string][] = [
  ['screenwriter', '编剧', '撰写全剧故事和分集剧本，按审核意见定向修改。'],
  ['script_reviewer', '剧本审核', '审核故事和剧本。'],
  ['art_director', '美术总监', '规划视觉风格和关键素材。'],
  ['director', '导演', '按集拆分镜头。'],
  ['storyboard_director', '分镜导演', '负责镜头画面设计。'],
  ['image_producer', '图片制作', '制作关键素材和首帧。'],
  ['video_producer', '视频制作', '制作带声视频。'],
  ['sound_director', '配音音效', '配音音效尚未开放。'],
  ['quality_reviewer', '质量审核', '审核素材提示词与候选图片，成片质量审核尚未开放。'],
]
type Session = Schemas['AgentSession'] & { agentId: string; turns: Schemas['AgentTurn'][] }

const OPEN = new Set(['queued', 'running', 'reconciling'])
let clock = Date.parse('2026-11-30T09:00:00Z')
const now = () => new Date((clock += 60_000)).toISOString()

/**
 * An in-memory stand-in for the public Agent management API, following contracts/public.yaml.
 * It lets browser tests drive upstream requests and conflicts without a model provider.
 * Session naming mirrors the product rule so the page can be checked against it.
 */
export class AgentFake {
  readonly models = [{ id: 'fixture-text-a', name: '测试模型 A' }, { id: 'fixture-text-b', name: '测试模型 B' }]
  sessions: Session[] = []
  /** Status to answer every Agent call with, e.g. 503 while the service is down. */
  outage: number | null = null
  pageSize = 50
  private ids = 0

  private id() {
    return `00000000-0000-4000-8000-${(++this.ids).toString().padStart(12, '0')}`
  }

  readonly agents: Agent[] = positions.map(([role, name, description]) => ({
    id: this.id(), role, name, description, implemented: !['sound_director', 'quality_reviewer'].includes(role),
    modelId: '', modelName: '', status: 'stopped', configVersion: 1,
  }))

  position(role: Agent['role'], started = false) {
    const agent = this.agents.find(item => item.role === role)!
    if (started) Object.assign(agent, { modelId: this.models[0].id, modelName: this.models[0].name, status: 'started' })
    return agent
  }

  /** An upstream request. Returns the new turn; rejects like the service when the agent is stopped. */
  request(agentId: string, prompt: string, sessionName: string) {
    const agent = this.agents.find(item => item.id === agentId)!
    if (agent.status !== 'started') throw new Error('Agent is stopped')
    const own = this.sessions.filter(item => item.agentId === agentId)
    const requested = sessionName.trim()
    if (!requested) throw new Error('Session name is required')
    let session = own.find(item => item.name === requested)
    if (!session) {
      const name = requested
      session = { id: this.id(), agentId, name, lastActivityAt: now(), status: 'processing', turns: [] }
      this.sessions.push(session)
    }
    const turn: Schemas['AgentTurn'] = {
      id: this.id(), runId: this.id(), turnNo: session.turns.length + 1, status: 'running', prompt,
      reply: null, error: null, inputRefs: [], createdAt: now(), finishedAt: null,
    }
    session.turns.push(turn)
    this.touch(session)
    return turn
  }

  finish(turnId: string, outcome: { reply: string } | { error: string }) {
    const session = this.sessions.find(item => item.turns.some(turn => turn.id === turnId))!
    const turn = session.turns.find(item => item.id === turnId)!
    Object.assign(turn, 'reply' in outcome
      ? { status: 'succeeded', reply: outcome.reply, finishedAt: now() }
      : { status: 'failed', error: { code: 'model_error', detail: outcome.error }, finishedAt: now() })
    this.touch(session)
  }

  sessionsOf(agentId: string) {
    return this.sessions.filter(item => item.agentId === agentId)
  }

  private touch(session: Session) {
    session.lastActivityAt = now()
    const last = session.turns.at(-1)
    session.status = session.turns.some(turn => OPEN.has(turn.status)) ? 'processing'
      : last?.status === 'failed' ? 'failed' : last?.status === 'expired' ? 'expired' : 'succeeded'
  }

  private page<T>(items: T[], url: URL) {
    const start = Number(url.searchParams.get('cursor') ?? 0)
    const size = this.pageSize
    const next = start + size < items.length ? String(start + size) : null
    return { items: items.slice(start, start + size), nextCursor: next }
  }

  private turns(session: Session, url: URL): Schemas['AgentTurnList'] {
    const size = this.pageSize
    const all = session.turns
    const cursor = url.searchParams.get('cursor')
    const after = url.searchParams.get('afterTurn')
    const from = url.searchParams.get('fromTurn')
    if (after !== null || from !== null) {
      const items = all.filter(turn => (after !== null ? turn.turnNo > Number(after) : turn.turnNo >= Number(from)))
      return { items: items.slice(0, size), nextCursor: null, hasMoreAfter: items.length > size }
    }
    const end = cursor ? Number(cursor) - 1 : all.length
    const start = Math.max(0, end - size)
    return { items: all.slice(start, end).reverse(), nextCursor: start > 0 ? String(start + 1) : null, hasMoreAfter: false }
  }

  private conflict(route: Route, code: string, detail: string) {
    return route.fulfill({ status: 409, json: { code, detail } })
  }

  async install(page: Page, username = 'fixture-director') {
    await page.route('**/api/v1/session', route => route.fulfill({ json: { authenticated: true, username, csrfToken: 'fixture' } }))
    await page.route('**/api/v1/projects?*', route => route.fulfill({ json: { results: [], nextCursor: null } }))
    await page.route('**/api/v1/projects', route => route.fulfill({ json: { results: [], nextCursor: null } }))
    await page.route('**/api/v1/projects/defaults', route => route.fulfill({
      json: { humanReview: { seriesStory: false, characterFront: false, aiReviewOverride: false } },
    }))
    await page.route(/\/api\/v1\/(agents|agent-models)(\/|\?|$)/, route => this.handle(route))
  }

  private async handle(route: Route) {
    if (this.outage) return route.fulfill({ status: this.outage, json: { code: 'agent_service_unavailable', detail: 'Agent service unavailable.' } })
    const request = route.request()
    const url = new URL(request.url())
    const method = request.method()
    const parts = url.pathname.replace(/^\/api\/v1\//, '').split('/')
    const body = request.postData() ? JSON.parse(request.postData()!) : {}
    const missing = () => route.fulfill({ status: 404, json: { detail: 'Not found.' } })

    if (parts[0] === 'agent-models') return route.fulfill({ json: { items: this.models } })
    if (parts.length === 1) {
      if (method !== 'GET') return route.fulfill({ status: 405 })
      return route.fulfill({ json: this.page(this.agents, url) })
    }
    const agent = this.agents.find(item => item.id === parts[1])
    if (!agent) return missing()
    if (parts[2] === 'sessions') {
      const own = this.sessionsOf(agent.id).sort((left, right) => right.lastActivityAt.localeCompare(left.lastActivityAt))
      if (parts.length === 3) return route.fulfill({ json: this.page(own.map(({ agentId: _, turns: __, ...session }) => session), url) })
      const session = own.find(item => item.id === parts[3])
      return session ? route.fulfill({ json: this.turns(session, url) }) : missing()
    }
    if (parts[2] === 'start' || parts[2] === 'stop') {
      if (method !== 'POST') return route.fulfill({ status: 405 })
      if (parts[2] === 'start' && (!agent.modelId || agent.role === 'sound_director')) {
        return this.conflict(route, 'unavailable', '岗位暂不可启动。')
      }
      agent.status = parts[2] === 'start' ? 'started' : 'stopped'
      return route.fulfill({ json: agent })
    }
    if (method === 'PATCH') {
      if (body.configVersion !== agent.configVersion) return this.conflict(route, 'stale_version', '请重新读取配置。')
      const model = this.models.find(item => item.id === body.modelId)
      if (!model || Object.keys(body).length !== 2) return route.fulfill({ status: 400, json: { modelId: ['配置无效'] } })
      Object.assign(agent, { modelId: model.id, modelName: model.name, configVersion: agent.configVersion + 1 })
    } else if (method !== 'GET') return route.fulfill({ status: 405 })
    return route.fulfill({ json: agent })
  }
}
