import { type QueryClient, useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { useCallback } from 'react'
import { usePollInterval } from '../hooks'
import { agentApi, agentKeys, type AgentDetail, type SkillDetail } from './agentApi'
import { mergeTurns, nextTurnQuery, type TurnLog } from './agentModel'

type Page<T> = { items: T[]; nextCursor: string | null }

function useCursorList<T>(queryKey: readonly unknown[], read: (cursor?: string) => Promise<Page<T>>, enabled = true) {
  const interval = usePollInterval()
  const query = useInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam }) => read(pageParam),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: page => page.nextCursor ?? undefined,
    refetchInterval: interval,
    enabled,
  })
  return { query, items: query.data?.pages.flatMap(page => page.items) ?? [] }
}

export const useAgents = () => useCursorList(agentKeys.agents, agentApi.agents)
export const useSkills = () => useCursorList(agentKeys.skills, agentApi.skills)
export const useSessions = (agentId: string | null) =>
  useCursorList(agentKeys.sessions(agentId ?? ''), cursor => agentApi.sessions(agentId!, cursor), agentId !== null)

export function useAgent(id: string | null) {
  const interval = usePollInterval()
  return useQuery({ queryKey: agentKeys.agent(id ?? ''), queryFn: () => agentApi.agent(id!), enabled: id !== null, refetchInterval: interval })
}

export function useSkill(id: string | null) {
  const interval = usePollInterval()
  return useQuery({ queryKey: agentKeys.skill(id ?? ''), queryFn: () => agentApi.skill(id!), enabled: id !== null, refetchInterval: interval })
}

export const useModels = () => useQuery({ queryKey: agentKeys.models, queryFn: agentApi.models, staleTime: 60_000 })

/** Follow up to this many pages of newer turns in one refresh. */
const MAX_FORWARD_PAGES = 5

/**
 * The turn log of one session. The first read takes the latest page; later polls only refresh
 * unfinished turns and fetch newer ones, merging by turn ID into whatever is cached at that moment.
 */
export function useTurnLog(agentId: string, sessionId: string) {
  const client = useQueryClient()
  const interval = usePollInterval()
  const queryKey = agentKeys.turns(agentId, sessionId)
  const query = useQuery({
    queryKey,
    queryFn: async (): Promise<TurnLog> => {
      const current = client.getQueryData<TurnLog>(queryKey)
      if (!current) {
        const page = await agentApi.turns(agentId, sessionId)
        return mergeTurns({ turns: [], olderCursor: null }, page.items, page.nextCursor)
      }
      let log = current
      let turnQuery = nextTurnQuery(current.turns)
      for (let index = 0; index < MAX_FORWARD_PAGES; index++) {
        const page = await agentApi.turns(agentId, sessionId, turnQuery)
        log = mergeTurns(log, page.items)
        if (!page.hasMoreAfter || !page.items.length) break
        turnQuery = { afterTurn: Math.max(...page.items.map(turn => turn.turnNo)) }
      }
      const latest = client.getQueryData<TurnLog>(queryKey) ?? current
      return mergeTurns(latest, log.turns)
    },
    refetchInterval: interval,
  })
  const loadOlder = useCallback(async () => {
    const key = agentKeys.turns(agentId, sessionId)
    // An in-flight poll was computed without the older page; cancel it so it cannot drop that page.
    await client.cancelQueries({ queryKey: key })
    const current = client.getQueryData<TurnLog>(key)
    if (!current?.olderCursor) return
    const page = await agentApi.turns(agentId, sessionId, { cursor: current.olderCursor })
    client.setQueryData<TurnLog>(key, latest => mergeTurns(latest ?? current, page.items, page.nextCursor))
  }, [client, agentId, sessionId])
  return { query, loadOlder }
}

/** Write a saved agent, then refresh lists and the skills whose mount lists may have changed. */
export async function afterAgentSaved(client: QueryClient, detail: AgentDetail) {
  client.setQueryData(agentKeys.agent(detail.id), detail)
  await Promise.all([
    client.invalidateQueries({ queryKey: agentKeys.agents }),
    client.invalidateQueries({ queryKey: agentKeys.allSkills }),
  ])
}

export async function afterAgentDeleted(client: QueryClient, agentId: string) {
  client.removeQueries({ queryKey: agentKeys.agent(agentId) })
  client.removeQueries({ queryKey: agentKeys.sessions(agentId) })
  client.removeQueries({ queryKey: ['agent-turns', agentId] })
  await Promise.all([
    client.invalidateQueries({ queryKey: agentKeys.agents }),
    client.invalidateQueries({ queryKey: agentKeys.allSkills }),
  ])
}

/** A saved or deleted skill changes the skill summaries shown on agent details. */
export async function afterSkillChanged(client: QueryClient, detail?: SkillDetail) {
  if (detail) client.setQueryData(agentKeys.skill(detail.id), detail)
  await Promise.all([
    client.invalidateQueries({ queryKey: agentKeys.skills }),
    client.invalidateQueries({ queryKey: agentKeys.allAgents }),
  ])
}
