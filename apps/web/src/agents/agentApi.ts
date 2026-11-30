import type { components, operations } from '../api.d'
import { request, withQuery } from '../api'

type Schemas = components['schemas']
export type AgentModel = Schemas['AgentModel']
export type AgentSummary = Schemas['AgentSummary']
export type AgentDetail = Schemas['AgentDetail']
export type AgentList = Schemas['AgentList']
export type AgentCreate = Schemas['AgentCreate']
export type AgentUpdate = Schemas['PatchedAgentUpdate']
export type SkillSummary = Schemas['SkillSummary']
export type SkillDetail = Schemas['SkillDetail']
export type SkillList = Schemas['SkillList']
export type SkillCreate = Schemas['SkillCreate']
export type SkillUpdate = Schemas['PatchedSkillUpdate']
export type AgentSession = Schemas['AgentSession']
export type AgentSessionList = Schemas['AgentSessionList']
export type AgentTurn = Schemas['AgentTurn']
export type AgentTurnList = Schemas['AgentTurnList']
export type TurnQuery = NonNullable<operations['agent_turns_list']['parameters']['query']>

const agent = (id: string) => `/api/v1/agents/${encodeURIComponent(id)}`
const skill = (id: string) => `/api/v1/skills/${encodeURIComponent(id)}`

export const agentApi = {
  models: () => request<Schemas['AgentModelList']>('GET', '/api/v1/agent-models'),
  agents: (cursor?: string) => request<AgentList>('GET', withQuery('/api/v1/agents', { cursor })),
  agent: (id: string) => request<AgentDetail>('GET', agent(id)),
  createAgent: (body: AgentCreate) => request<AgentDetail>('POST', '/api/v1/agents', body),
  updateAgent: (id: string, body: AgentUpdate) => request<AgentDetail>('PATCH', agent(id), body),
  deleteAgent: (id: string) => request<void>('DELETE', agent(id)),
  start: (id: string) => request<AgentDetail>('POST', `${agent(id)}/start`),
  stop: (id: string) => request<AgentDetail>('POST', `${agent(id)}/stop`),
  sessions: (agentId: string, cursor?: string) =>
    request<AgentSessionList>('GET', withQuery(`${agent(agentId)}/sessions`, { cursor })),
  turns: (agentId: string, sessionId: string, query: TurnQuery = {}) =>
    request<AgentTurnList>('GET', withQuery(
      `${agent(agentId)}/sessions/${encodeURIComponent(sessionId)}/turns`, query)),
  skills: (cursor?: string) => request<SkillList>('GET', withQuery('/api/v1/skills', { cursor, limit: 200 })),
  skill: (id: string) => request<SkillDetail>('GET', skill(id)),
  createSkill: (body: SkillCreate) => request<SkillDetail>('POST', '/api/v1/skills', body),
  updateSkill: (id: string, body: SkillUpdate) => request<SkillDetail>('PATCH', skill(id), body),
  deleteSkill: (id: string) => request<void>('DELETE', skill(id)),
}

export const agentKeys = {
  models: ['agent-models'] as const,
  agents: ['agents'] as const,
  agent: (id: string) => ['agent', id] as const,
  allAgents: ['agent'] as const,
  sessions: (agentId: string) => ['agent-sessions', agentId] as const,
  turns: (agentId: string, sessionId: string) => ['agent-turns', agentId, sessionId] as const,
  skills: ['skills'] as const,
  skill: (id: string) => ['skill', id] as const,
  allSkills: ['skill'] as const,
}
