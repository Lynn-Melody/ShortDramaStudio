import { type InfiniteData, type QueryClient, useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { useCallback } from 'react'
import { usePollInterval } from '../hooks'
import { agentApi, agentKeys, type AgentDetail } from './agentApi'
import { addOlderTurns, mergeTurns, type TurnLog } from './agentModel'
import { pollTurns } from './turnPolling'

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
export const useSessions = (agentId: string | null) =>
  useCursorList(agentKeys.sessions(agentId ?? ''), cursor => agentApi.sessions(agentId!, cursor), agentId !== null)

export const useModels = () => useQuery({ queryKey: agentKeys.models, queryFn: agentApi.models, staleTime: 60_000 })

/**
 * The turn log of one session. The first read takes the latest page; each later poll refreshes open
 * turns and fetches newer ones (see pollTurns). Results merge by turn ID into whatever is cached
 * when the poll returns.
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
      const polled = await pollTurns(current, turnQuery => agentApi.turns(agentId, sessionId, turnQuery))
      const latest = client.getQueryData<TurnLog>(queryKey) ?? current
      return { ...mergeTurns(latest, polled.turns), cycle: polled.cycle }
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

/** Keep the revised position visible immediately, then refresh the directory. */
export async function afterAgentSaved(client: QueryClient, detail: AgentDetail) {
  await client.cancelQueries({ queryKey: agentKeys.agents })
  client.setQueryData<InfiniteData<Page<AgentDetail>>>(agentKeys.agents, data => data && {
    ...data,
    pages: data.pages.map(page => ({
      ...page, items: page.items.map(item => item.id === detail.id ? detail : item),
    })),
  })
  await client.invalidateQueries({ queryKey: agentKeys.agents })
}
