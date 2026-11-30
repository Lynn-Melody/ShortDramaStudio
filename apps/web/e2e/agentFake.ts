import type { Page, Route } from '@playwright/test'
import type { components } from '../src/api.d'

type Schemas = components['schemas']
type Agent = Omit<Schemas['AgentDetail'], 'skills'> & { skillIds: string[] }
type Skill = Omit<Schemas['SkillDetail'], 'agents'>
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
  agents: Agent[] = []
  skills: Skill[] = []
  sessions: Session[] = []
  /** Status to answer every Agent call with, e.g. 503 while the service is down. */
  outage: number | null = null
  pageSize = 50
  private ids = 0

  private id() {
    return `00000000-0000-4000-8000-${(++this.ids).toString().padStart(12, '0')}`
  }

  addSkill(name: string, content = `${name}的技能正文`, description = '') {
    const skill: Skill = { id: this.id(), name, description, content, version: 1 }
    this.skills.push(skill)
    return skill
  }

  addAgent(name: string, options: { status?: Agent['status']; skillIds?: string[] } = {}) {
    const agent: Agent = {
      id: this.id(), name, modelId: this.models[0].id, modelName: this.models[0].name, prompt: `${name}的提示词`,
      status: options.status ?? 'stopped', configVersion: 1, skillIds: options.skillIds ?? [],
    }
    this.agents.push(agent)
    return agent
  }

  agentNamed(name: string) {
    const agent = this.agents.find(item => item.name === name)
    if (!agent) throw new Error(`No agent ${name}`)
    return agent
  }

  /** An upstream request. Returns the new turn; rejects like the service when the agent is stopped. */
  request(agentId: string, prompt: string, sessionName = '') {
    const agent = this.agents.find(item => item.id === agentId)!
    if (agent.status !== 'started') throw new Error('Agent is stopped')
    const own = this.sessions.filter(item => item.agentId === agentId)
    const requested = sessionName.trim()
    let session = requested ? own.find(item => item.name === requested) : undefined
    if (!session) {
      const base = requested || Array.from(prompt.trim().replace(/\s+/gu, ' ')).slice(0, 18).join('')
      let name = base
      for (let index = 2; own.some(item => item.name === name); index++) name = `${base} (${index})`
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

  private summary = (agent: Agent): Schemas['AgentSummary'] => ({
    id: agent.id, name: agent.name, modelId: agent.modelId, modelName: agent.modelName,
    status: agent.status, configVersion: agent.configVersion,
  })

  private skillSummary = (skill: Skill): Schemas['SkillSummary'] => ({
    id: skill.id, name: skill.name, description: skill.description, version: skill.version,
  })

  private agentDetail = (agent: Agent): Schemas['AgentDetail'] => ({
    ...this.summary(agent), prompt: agent.prompt,
    skills: agent.skillIds.map(id => this.skillSummary(this.skills.find(skill => skill.id === id)!)),
  })

  private skillDetail = (skill: Skill): Schemas['SkillDetail'] => ({
    ...skill, agents: this.agents.filter(agent => agent.skillIds.includes(skill.id)).map(this.summary),
  })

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

  /** Conflicts carry the service's stable codes (stale_version, agent_started, agent_busy, skill_mounted). */
  private conflict(route: Route, code: string, detail: string) {
    return route.fulfill({ status: 409, json: { code, detail } })
  }

  async install(page: Page, username = 'fixture-director') {
    await page.route('**/api/v1/session', route => route.fulfill({ json: { authenticated: true, username, csrfToken: 'fixture' } }))
    await page.route('**/api/v1/projects?*', route => route.fulfill({ json: { results: [], nextCursor: null } }))
    await page.route('**/api/v1/projects', route => route.fulfill({ json: { results: [], nextCursor: null } }))
    await page.route(/\/api\/v1\/(agents|skills|agent-models)(\/|\?|$)/, route => this.handle(route))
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
    if (parts[0] === 'skills') {
      if (parts.length === 1) {
        if (method === 'POST') {
          const skill = this.addSkill(body.name, body.content, body.description ?? '')
          return route.fulfill({ status: 201, json: this.skillDetail(skill) })
        }
        return route.fulfill({ json: this.page(this.skills.map(this.skillSummary), url) })
      }
      const skill = this.skills.find(item => item.id === parts[1])
      if (!skill) return missing()
      if (method === 'PATCH') {
        if (body.version !== skill.version) return this.conflict(route, 'stale_version', 'Skill has changed. Reload it before saving.')
        Object.assign(skill, pick(body, ['name', 'description', 'content']), { version: skill.version + 1 })
      }
      if (method === 'DELETE') {
        if (this.agents.some(agent => agent.skillIds.includes(skill.id))) return this.conflict(route, 'skill_mounted', 'Detach the skill from all Agents before deleting it.')
        this.skills = this.skills.filter(item => item !== skill)
        return route.fulfill({ status: 204 })
      }
      return route.fulfill({ json: this.skillDetail(skill) })
    }

    if (parts.length === 1) {
      if (method === 'POST') {
        const model = this.models.find(item => item.id === body.modelId)!
        const agent = this.addAgent(body.name, { skillIds: body.skillIds ?? [] })
        Object.assign(agent, { prompt: body.prompt, modelId: model.id, modelName: model.name })
        return route.fulfill({ status: 201, json: this.agentDetail(agent) })
      }
      return route.fulfill({ json: this.page(this.agents.map(this.summary), url) })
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
      agent.status = parts[2] === 'start' ? 'started' : 'stopped'
      return route.fulfill({ json: this.agentDetail(agent) })
    }
    if (method === 'PATCH') {
      if (body.configVersion !== agent.configVersion) return this.conflict(route, 'stale_version', 'Agent configuration has changed. Reload it before saving.')
      const model = body.modelId ? this.models.find(item => item.id === body.modelId)! : undefined
      Object.assign(agent, pick(body, ['name', 'prompt', 'skillIds']), model ? { modelId: model.id, modelName: model.name } : {},
        { configVersion: agent.configVersion + 1 })
    }
    if (method === 'DELETE') {
      if (agent.status === 'started') return this.conflict(route, 'agent_started', 'Stop the Agent before deleting it.')
      if (this.sessionsOf(agent.id).some(session => session.status === 'processing')) {
        return this.conflict(route, 'agent_busy', 'The Agent still has unfinished or unverified runs.')
      }
      this.agents = this.agents.filter(item => item !== agent)
      this.sessions = this.sessions.filter(item => item.agentId !== agent.id)
      return route.fulfill({ status: 204 })
    }
    return route.fulfill({ json: this.agentDetail(agent) })
  }
}

function pick(body: Record<string, unknown>, keys: string[]) {
  return Object.fromEntries(keys.filter(key => key in body).map(key => [key, body[key]]))
}
