import type { AgentTurn, AgentTurnList, TurnQuery } from './agentApi'
import { isTurnOpen, mergeTurns, type TurnLog } from './agentModel'

/** At most this many pages per pass in one poll: one pass refreshes open turns, one fetches newer turns. */
export const MAX_PAGES = 5

const lastTurnNo = (items: AgentTurn[]) => (items.length ? Math.max(...items.map(turn => turn.turnNo)) : undefined)

/**
 * One poll of a session's turn log.
 *
 * Unfinished turns are refreshed even when their IDs are unchanged. The earliest open turn, the one a
 * session is running, is refreshed on every poll. The other open turns are refreshed in cycles: a
 * cycle covers the open turns known when it started (up to `until`), continues across polls from
 * where the last poll stopped, and turns added meanwhile join the next cycle. So every open turn is
 * refreshed within a bounded number of polls however fast the session grows.
 *
 * Newer turns are then fetched from the latest turn known, following `hasMoreAfter`.
 */
export async function pollTurns(current: TurnLog, read: (query: TurnQuery) => Promise<AgentTurnList>, maxPages = MAX_PAGES): Promise<TurnLog> {
  let log: TurnLog = { ...current, cycle: undefined }
  const open = current.turns.filter(isTurnOpen).map(turn => turn.turnNo)
  if (open.length) {
    const cycle = current.cycle ?? { after: 0, until: Math.max(...open) }
    const earliest = Math.min(...open)
    let page = await read({ fromTurn: earliest })
    log = mergeTurns(log, page.items)
    // Turns up to the pointer were refreshed by this page or by earlier polls in this cycle.
    let pointer = Math.max(cycle.after, lastTurnNo(page.items) ?? earliest)
    for (let pages = 1; page.hasMoreAfter; pages++) {
      const next = log.turns.find(turn => isTurnOpen(turn) && turn.turnNo > pointer && turn.turnNo <= cycle.until)
      if (!next) break
      if (pages === maxPages) {
        log = { ...log, cycle: { after: pointer, until: cycle.until } }
        break
      }
      page = await read({ fromTurn: next.turnNo })
      log = mergeTurns(log, page.items)
      pointer = Math.max(pointer, lastTurnNo(page.items) ?? next.turnNo)
    }
  }
  for (let pages = 0; pages < maxPages; pages++) {
    const page = await read({ afterTurn: lastTurnNo(log.turns) ?? 0 })
    log = mergeTurns(log, page.items)
    if (!page.hasMoreAfter || !page.items.length) break
  }
  return log
}
