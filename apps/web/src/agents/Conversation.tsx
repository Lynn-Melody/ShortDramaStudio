import { useLayoutEffect, useRef, useState } from 'react'
import type { AgentSession, AgentTurn } from './agentApi'
import { describeError, formatTime, isTurnOpen, TURN_STATUS } from './agentModel'
import { useTurnLog } from './queries'

/** Where a reader left a session: pinned to the latest turn, or a turn and its offset from the top. */
export type Anchor = { atBottom: true } | { atBottom: false; turnId: string; offset: number }

const NEAR_BOTTOM = 30

/** The read-only history of one session, keeping the reader's place while turns arrive or older ones load. */
export function Conversation({ agentId, agentName, session, visible, anchors }: {
  agentId: string
  agentName: string
  session: AgentSession
  visible: boolean
  anchors: Map<string, Anchor>
}) {
  const { query, loadOlder } = useTurnLog(agentId, session.id)
  const turns = query.data?.turns ?? []
  const log = useRef<HTMLDivElement>(null)
  const key = `${agentId}/${session.id}`
  const [atBottom, setAtBottom] = useState(true)
  const [olderError, setOlderError] = useState<string | null>(null)
  const [loadingOlder, setLoadingOlder] = useState(false)

  const remember = () => {
    const element = log.current
    // A hidden log has no layout; leave the stored place untouched.
    if (!element || !visible || !element.clientHeight) return
    const pinned = element.scrollHeight - element.scrollTop - element.clientHeight < NEAR_BOTTOM
    const first = Array.from(element.querySelectorAll<HTMLElement>('[data-turn-id]'))
      .find(turn => turn.offsetTop + turn.offsetHeight > element.scrollTop)
    anchors.set(key, pinned || !first
      ? { atBottom: true }
      : { atBottom: false, turnId: first.dataset.turnId!, offset: first.offsetTop - element.scrollTop })
    setAtBottom(pinned || !first)
  }

  // Restore the place after every change of content, session or visibility, before the browser paints.
  useLayoutEffect(() => {
    const element = log.current
    if (!element || !visible || !query.data) return
    const anchor = anchors.get(key) ?? { atBottom: true }
    const target = anchor.atBottom ? null : element.querySelector<HTMLElement>(`[data-turn-id="${anchor.turnId}"]`)
    element.scrollTop = target && !anchor.atBottom ? target.offsetTop - anchor.offset : element.scrollHeight
    setAtBottom(!target)
  }, [anchors, key, visible, query.data])

  const older = async () => {
    remember()
    // Hold the current first turn in place while the earlier page is inserted above it.
    const element = log.current
    const first = element?.querySelector<HTMLElement>('[data-turn-id]')
    if (element && first) anchors.set(key, { atBottom: false, turnId: first.dataset.turnId!, offset: first.offsetTop - element.scrollTop })
    setOlderError(null)
    setLoadingOlder(true)
    await loadOlder().catch(exc => setOlderError(describeError(exc)))
    setLoadingOlder(false)
  }

  const jump = () => {
    const element = log.current
    if (!element) return
    anchors.set(key, { atBottom: true })
    element.scrollTop = element.scrollHeight
    setAtBottom(true)
    // The button disappears once at the bottom; keep keyboard focus in the log it moved.
    element.focus({ preventScroll: true })
  }

  return (
    <>
      <div className="session-context">
        <div>
          <strong>{session.name}</strong>
          <span className="agent-subtle readonly-label">只读</span>
        </div>
        {!atBottom && <button type="button" onClick={jump}>定位到最近 ↓</button>}
      </div>
      <div ref={log} className="conversation-log" role="log" aria-label="会话消息" tabIndex={0}
        onScroll={remember}>
        {query.isError && <p role="alert" className="error">会话读取失败：{describeError(query.error)}</p>}
        {query.isPending && <p className="empty">正在读取会话</p>}
        {query.data?.olderCursor && <button type="button" className="older-turns" disabled={loadingOlder}
          onClick={older}>{loadingOlder ? '正在加载' : '加载更早的轮次'}</button>}
        {olderError && <p role="alert" className="error">较早轮次读取失败：{olderError}</p>}
        {query.isSuccess && !turns.length && <p className="empty">这个会话还没有轮次</p>}
        {turns.map(turn => <Turn key={turn.id} turn={turn} agentName={agentName} />)}
      </div>
    </>
  )
}

function Turn({ turn, agentName }: { turn: AgentTurn; agentName: string }) {
  const status = TURN_STATUS[turn.status]
  const failed = status.tone === 'error'
  return (
    <article className="chat-turn" data-turn-id={turn.id} aria-label={`第 ${turn.turnNo} 轮`}>
      <div className="chat-message request">
        <div className="chat-meta"><span>{formatTime(turn.createdAt)}</span><strong>上游请求</strong></div>
        <div className="chat-bubble">{turn.prompt}</div>
        {turn.inputRefs.length > 0 && (
          <div className="chat-refs" aria-label="引用素材">
            {turn.inputRefs.map(ref => <span key={ref.versionId} className="agent-chip">{ref.assetKey} · {ref.kind}</span>)}
          </div>
        )}
      </div>
      <div className={`chat-message${failed ? ' message-error' : ''}`}>
        <div className="chat-meta">
          <strong>{agentName}</strong>
          {turn.finishedAt && <span>{formatTime(turn.finishedAt)}</span>}
        </div>
        <div className="chat-bubble">
          {isTurnOpen(turn) && <span className={`row-status ${status.tone}`}>{status.label}</span>}
          {failed && <>
            <span className="row-status error">{status.label}</span>
            <span className="chat-error">{turn.error?.detail || '未返回失败原因'}</span>
          </>}
          {turn.status === 'succeeded' && turn.reply}
        </div>
      </div>
    </article>
  )
}
