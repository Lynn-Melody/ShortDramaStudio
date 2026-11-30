import { type InfiniteData, type QueryClient, useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { useCallback } from 'react'
import { usePollInterval } from '../hooks'
import { agentApi, agentKeys, type AgentDetail, type SkillDetail } from './agentApi'
import { addOlderTurns, mergeTurns, newerTurnQuery, openTurnQuery, remainingOpenQuery, type TurnLog } from './agentModel'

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
 * The turn log of one session. The first read takes the latest page. Each later poll refreshes
 * unfinished turns: the earliest every time, then later open ones round-robin from where the previous
 * poll stopped. It then continues fetching newer turns from the latest one known, so new
 * turns keep arriving however long an old turn stays open. Results merge by turn ID into whatever
 * is cached when the poll returns.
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
      let refresh = openTurnQuery(current.turns)
      let stoppedAt: number | undefined
      for (let index = 0; refresh; index++) {
        if (index === MAX_FORWARD_PAGES) {
          // Too many open turns for one poll: the next poll continues from here.
          stoppedAt = Math.max(...log.turns.filter(turn => turn.turnNo < refresh!.fromTurn!).map(turn => turn.turnNo), 0)
          break
        }
        const page = await agentApi.turns(agentId, sessionId, refresh)
        log = mergeTurns(log, page.items)
        // The earliest open turn comes first on every poll; the rest of the budget continues the round.
        refresh = remainingOpenQuery(log.turns, page, index === 0 ? current.refreshAfter : 0)
      }
      for (let index = 0; index < MAX_FORWARD_PAGES; index++) {
        const page = await agentApi.turns(agentId, sessionId, newerTurnQuery(log.turns))
        log = mergeTurns(log, page.items)
        if (!page.hasMoreAfter || !page.items.length) break
      }
      const latest = client.getQueryData<TurnLog>(queryKey) ?? current
      return { ...mergeTurns(latest, log.turns), refreshAfter: stoppedAt }
    },
    refetchInterval: interval,
  })
  const loadOlder = useCallback(async () => {
    const key = agentKeys.turns(agentId, sessionId)
    // An in-flight poll was computed without the older page; cancel it so it cannot drop that page.
    await client.cancelQueries({ queryKey: key })
    const cursor = client.getQueryData<TurnLog>(key)?.olderCursor
    if (!cursor) return
    const page = await agentApi.turns(agentId, sessionId, { cursor })
    // Write only onto the log this page continues: not after the session was removed, and not twice.
    client.setQueryData<TurnLog>(key, latest =>
      latest && latest.olderCursor === cursor ? addOlderTurns(latest, page.items, page.nextCursor) : latest)
  }, [client, agentId, sessionId])
  return { query, loadOlder }
}

/** Remove a deleted item from a cached cursor list at once, before the list is read again. */
function dropFromList(client: QueryClient, queryKey: readonly unknown[], id: string) {
  client.setQueryData<InfiniteData<Page<{ id: string }>>>(queryKey, data => data && {
    ...data, pages: data.pages.map(page => ({ ...page, items: page.items.filter(item => item.id !== id) })),
  })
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
  await client.cancelQueries({ queryKey: agentKeys.agents })
  dropFromList(client, agentKeys.agents, agentId)
  client.removeQueries({ queryKey: agentKeys.agent(agentId) })
  client.removeQueries({ queryKey: agentKeys.sessions(agentId) })
  client.removeQueries({ queryKey: ['agent-turns', agentId] })
  await Promise.all([
    client.invalidateQueries({ queryKey: agentKeys.agents }),
    client.invalidateQueries({ queryKey: agentKeys.allSkills }),
  ])
}

export async function afterSkillDeleted(client: QueryClient, skillId: string) {
  await client.cancelQueries({ queryKey: agentKeys.skills })
  dropFromList(client, agentKeys.skills, skillId)
  client.removeQueries({ queryKey: agentKeys.skill(skillId) })
  await afterSkillChanged(client)
}

/** A saved or deleted skill changes the skill summaries shown on agent details. */
export async function afterSkillChanged(client: QueryClient, detail?: SkillDetail) {
  if (detail) client.setQueryData(agentKeys.skill(detail.id), detail)
  await Promise.all([
    client.invalidateQueries({ queryKey: agentKeys.skills }),
    client.invalidateQueries({ queryKey: agentKeys.allAgents }),
  ])
}
