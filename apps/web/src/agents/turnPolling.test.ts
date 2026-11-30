import { describe, expect, it } from 'vitest'
import type { AgentTurn, AgentTurnList, TurnQuery } from './agentApi'
import { mergeTurns, type TurnLog } from './agentModel'
import { pollTurns } from './turnPolling'

/** A session on the service side, paging like the turns endpoint (fromTurn / afterTurn, ascending). */
class Session {
  turns: AgentTurn[] = []
  reads = 0
  constructor(readonly pageSize: number) {}

  add(count: number, status: AgentTurn['status'] = 'running') {
    for (let index = 0; index < count; index++) {
      const turnNo = this.turns.length + 1
      this.turns.push({
        id: `turn-${turnNo}`, runId: `run-${turnNo}`, turnNo, status, prompt: `p${turnNo}`, reply: null, error: null,
        inputRefs: [], createdAt: '2026-11-30T10:00:00Z', finishedAt: null,
      })
    }
  }

  finish(turnNo: number) {
    this.turns[turnNo - 1] = { ...this.turns[turnNo - 1], status: 'succeeded', reply: `reply ${turnNo}` }
  }

  read = async (query: TurnQuery): Promise<AgentTurnList> => {
    this.reads++
    const items = this.turns.filter(turn => (query.fromTurn !== undefined ? turn.turnNo >= query.fromTurn : turn.turnNo > query.afterTurn!))
    return { items: items.slice(0, this.pageSize).map(turn => ({ ...turn })), nextCursor: null, hasMoreAfter: items.length > this.pageSize }
  }

  /** What the page holds after the first read: the latest page. */
  latest(): TurnLog {
    return mergeTurns({ turns: [], olderCursor: null }, this.turns.slice(-this.pageSize).map(turn => ({ ...turn })))
  }
}

const statusOf = (log: TurnLog, turnNo: number) => log.turns.find(turn => turn.turnNo === turnNo)?.status

describe('turn polling', () => {
  it('refreshes the earliest open turn on every poll while later turns keep arriving', async () => {
    const session = new Session(2)
    session.add(1)
    let log = session.latest()
    for (let poll = 0; poll < 3; poll++) {
      session.add(10)
      log = await pollTurns(log, session.read)
    }
    session.finish(1)
    session.add(10)
    log = await pollTurns(log, session.read)
    expect(statusOf(log, 1)).toBe('succeeded')
  })

  it('reaches a middle open turn even when more open turns arrive each poll than one poll can refresh', async () => {
    // The reviewed case: two turns per page, turns 1-20 open, then turn 3 finishes while turn 1 keeps
    // running and eight more open turns arrive before every poll.
    const session = new Session(2)
    session.add(20)
    let log = mergeTurns({ turns: [], olderCursor: null }, session.turns.map(turn => ({ ...turn })))
    log = await pollTurns(log, session.read)
    session.finish(3)
    const polls: number[] = []
    for (let poll = 1; poll <= 12 && statusOf(log, 3) !== 'succeeded'; poll++) {
      session.add(8)
      log = await pollTurns(log, session.read)
      polls.push(poll)
    }
    expect(statusOf(log, 3)).toBe('succeeded')
    // A cycle covers the twenty turns known when it began: four pages per poll after the earliest.
    expect(polls.length).toBeLessThanOrEqual(4)
  })

  it('refreshes every open turn within a bounded number of polls, however fast the session grows', async () => {
    const session = new Session(2)
    session.add(30)
    let log = mergeTurns({ turns: [], olderCursor: null }, session.turns.map(turn => ({ ...turn })))
    log = await pollTurns(log, session.read)
    // Finish every other turn after the first; each must be seen while new open turns keep arriving.
    const finished = Array.from({ length: 14 }, (_, index) => index * 2 + 3)
    for (const turnNo of finished) session.finish(turnNo)
    for (let poll = 0; poll < 12; poll++) {
      session.add(12)
      log = await pollTurns(log, session.read)
    }
    expect(finished.filter(turnNo => statusOf(log, turnNo) !== 'succeeded')).toEqual([])
  })

  it('reads at most a fixed number of pages per poll', async () => {
    const session = new Session(2)
    session.add(100)
    let log = mergeTurns({ turns: [], olderCursor: null }, session.turns.map(turn => ({ ...turn })))
    session.add(100)
    session.reads = 0
    log = await pollTurns(log, session.read)
    expect(session.reads).toBeLessThanOrEqual(10)
    expect(log.cycle).toBeDefined()
  })

  it('fetches newer turns from the latest known turn and follows hasMoreAfter', async () => {
    const session = new Session(2)
    session.add(2, 'succeeded')
    let log = session.latest()
    session.add(5, 'succeeded')
    log = await pollTurns(log, session.read)
    expect(log.turns.map(turn => turn.turnNo)).toEqual([1, 2, 3, 4, 5, 6, 7])
  })
})
