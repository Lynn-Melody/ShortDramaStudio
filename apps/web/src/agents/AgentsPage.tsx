import { useRef, useState } from 'react'
import type { AgentSession, AgentSummary } from './agentApi'
import { AGENT_STATUS, describeError, formatTime, isMissing, SESSION_STATUS } from './agentModel'
import { AgentForm } from './AgentForm'
import { AgentHeader } from './AgentHeader'
import { type Anchor, Conversation } from './Conversation'
import { Modal } from './Modal'
import { useAgent, useAgents, useSessions } from './queries'

/** Agents, the selected agent's sessions and the selected session's history, left to right. */
export function AgentsPage({ visible }: { visible: boolean }) {
  const agents = useAgents()
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [sessionByAgent, setSessionByAgent] = useState<Record<string, string>>({})
  const [creating, setCreating] = useState(false)
  // Reading positions survive switching sessions, tabs and workspaces for as long as the page lives.
  const anchors = useRef(new Map<string, Anchor>()).current

  const list = agents.items
  const active = list.find(agent => agent.id === selectedId) ?? list[0] ?? null
  const detail = useAgent(active?.id ?? null)
  const sessions = useSessions(active?.id ?? null)
  const session = active
    ? sessions.items.find(item => item.id === sessionByAgent[active.id]) ?? sessions.items[0] ?? null
    : null

  const forget = (agentId: string) => {
    setSelectedId(null)
    setSessionByAgent(({ [agentId]: _, ...rest }) => rest)
    for (const key of anchors.keys()) if (key.startsWith(`${agentId}/`)) anchors.delete(key)
  }

  return (
    <section className="agent-columns" aria-label="专业 Agent" hidden={!visible}>
      <aside className="pane agent-directory" aria-label="Agent 列表">
        <div className="agent-pane-heading">
          <h2>专业 Agent</h2>
          <button type="button" className="new-button" onClick={() => setCreating(true)}>＋ 新建</button>
        </div>
        <div className="agent-list">
          {agents.query.isError && <p role="alert" className="error">Agent 读取失败：{describeError(agents.query.error)}</p>}
          {agents.query.isSuccess && !list.length && <p className="empty">还没有 Agent，点击「＋ 新建」配置专业 Agent。</p>}
          {list.map(agent => (
            <AgentRow key={agent.id} agent={agent} selected={agent.id === active?.id} onSelect={() => setSelectedId(agent.id)} />
          ))}
          {agents.query.hasNextPage && <button type="button" className="more" onClick={() => agents.query.fetchNextPage()}>加载更多</button>}
        </div>
      </aside>
      <aside className="pane agent-directory" aria-label="会话列表">
        <div className="agent-pane-heading">
          <h2>会话</h2>
          {active && sessions.query.isSuccess && <span>{sessions.items.length}{sessions.query.hasNextPage ? '+' : ''} 个</span>}
        </div>
        <div className="agent-list">
          {sessions.query.isError && <p role="alert" className="error">会话读取失败：{describeError(sessions.query.error)}</p>}
          {active && sessions.query.isSuccess && !sessions.items.length && <p className="empty">还没有会话</p>}
          {active && sessions.items.map(item => (
            <SessionRow key={item.id} session={item} selected={item.id === session?.id}
              onSelect={() => setSessionByAgent(current => ({ ...current, [active.id]: item.id }))} />
          ))}
          {sessions.query.hasNextPage && <button type="button" className="more" onClick={() => sessions.query.fetchNextPage()}>加载更多</button>}
        </div>
      </aside>
      <section className="pane agent-conversation" aria-label="会话记录">
        {active ? (
          <>
            <AgentHeader key={active.id} summary={active} detail={detail.data} sessions={sessions.items} onDeleted={() => forget(active.id)} />
            {detail.isError && !isMissing(detail.error) && (
              <p role="alert" className="error agent-notice">配置读取失败：{describeError(detail.error)}</p>
            )}
            {session
              ? <Conversation key={session.id} agentId={active.id} agentName={active.name} session={session}
                visible={visible} anchors={anchors} />
              : <><div className="session-context" /><p className="empty">上游请求发出后，会话记录将在这里出现</p></>}
          </>
        ) : <p className="empty">新建专业 Agent 后可查看会话记录</p>}
      </section>
      <Modal open={creating} title="新建专业 Agent" onClose={() => setCreating(false)}>
        <AgentForm onCancel={() => setCreating(false)} onSaved={saved => {
          setCreating(false)
          setSelectedId(saved.id)
        }} />
      </Modal>
    </section>
  )
}

function AgentRow({ agent, selected, onSelect }: { agent: AgentSummary; selected: boolean; onSelect: () => void }) {
  const status = AGENT_STATUS[agent.status]
  return (
    <button type="button" className="agent-row" aria-pressed={selected} onClick={onSelect}>
      <span className="agent-glyph" aria-hidden="true">{Array.from(agent.name)[0]}</span>
      <span>
        <strong>{agent.name}</strong>
        <span className="agent-subtle">{agent.modelName}</span>
        <span className={`row-status ${status.tone}`}>{status.label}</span>
      </span>
    </button>
  )
}

function SessionRow({ session, selected, onSelect }: { session: AgentSession; selected: boolean; onSelect: () => void }) {
  const status = SESSION_STATUS[session.status]
  return (
    <button type="button" className="agent-row session-row" aria-pressed={selected} onClick={onSelect}>
      <strong>{session.name}</strong>
      <span className={`row-status ${status.tone}`}>{status.label}</span>
      <span className="agent-subtle">{formatTime(session.lastActivityAt)}</span>
    </button>
  )
}
