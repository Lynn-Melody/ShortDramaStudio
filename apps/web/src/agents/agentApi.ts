import type { components, operations } from '../api.d'
import { request, withQuery } from '../api'

type Schemas = components['schemas']
export type AgentSummary = Schemas['AgentSummary']
export type AgentDetail = Schemas['AgentDetail']
export type AgentList = Schemas['AgentList']
export type AgentUpdate = Schemas['PatchedAgentUpdate']
export type AgentSession = Schemas['AgentSession']
export type AgentSessionList = Schemas['AgentSessionList']
export type AgentTurn = Schemas['AgentTurn']
export type AgentTurnList = Schemas['AgentTurnList']
export type TurnQuery = NonNullable<operations['agent_turns_list']['parameters']['query']>

const agent = (id: string) => `/api/v1/agents/${encodeURIComponent(id)}`

export const agentApi = {
  models: () => request<Schemas['AgentModelList']>('GET', '/api/v1/agent-models'),
  agents: (cursor?: string) => request<AgentList>('GET', withQuery('/api/v1/agents', { cursor })),
  agent: (id: string) => request<AgentDetail>('GET', agent(id)),
  updateAgent: (id: string, body: AgentUpdate) => request<AgentDetail>('PATCH', agent(id), body),
  start: (id: string) => request<AgentDetail>('POST', `${agent(id)}/start`),
  stop: (id: string) => request<AgentDetail>('POST', `${agent(id)}/stop`),
  sessions: (agentId: string, cursor?: string) =>
    request<AgentSessionList>('GET', withQuery(`${agent(agentId)}/sessions`, { cursor })),
  turns: (agentId: string, sessionId: string, query: TurnQuery = {}) =>
    request<AgentTurnList>('GET', withQuery(
      `${agent(agentId)}/sessions/${encodeURIComponent(sessionId)}/turns`, query)),
}

export const agentKeys = {
  models: ['agent-models'] as const,
  agents: ['agents'] as const,
  sessions: (agentId: string) => ['agent-sessions', agentId] as const,
  turns: (agentId: string, sessionId: string) => ['agent-turns', agentId, sessionId] as const,
}
