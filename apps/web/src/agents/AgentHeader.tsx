import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { agentApi, type AgentDetail, type AgentSession, type AgentSummary } from './agentApi'
import { AGENT_STATUS, deletionBlock, describeError } from './agentModel'
import { AgentForm } from './AgentForm'
import { Confirm, Modal } from './Modal'
import { afterAgentDeleted, afterAgentSaved } from './queries'

type Dialog = 'edit' | 'delete' | null

/** The selected agent's identity and its management actions: start/stop, edit and delete. */
export function AgentHeader({ summary, detail, sessions, onDeleted }: {
  summary: AgentSummary
  detail: AgentDetail | undefined
  sessions: AgentSession[]
  onDeleted: () => void
}) {
  const client = useQueryClient()
  const [dialog, setDialog] = useState<Dialog>(null)
  const agent = detail ?? summary
  const started = agent.status === 'started'
  const toggle = useMutation({
    mutationFn: () => (started ? agentApi.stop(agent.id) : agentApi.start(agent.id)),
    onSuccess: saved => afterAgentSaved(client, saved),
  })
  const remove = useMutation({
    mutationFn: () => agentApi.deleteAgent(agent.id),
    onSuccess: async () => {
      setDialog(null)
      onDeleted()
      await afterAgentDeleted(client, agent.id)
    },
  })
  const blocked = deletionBlock(agent, sessions)
  const status = AGENT_STATUS[agent.status]

  return (
    <header className="agent-context">
      <div className="agent-heading-identity">
        <span className="agent-glyph" aria-hidden="true">{Array.from(agent.name)[0]}</span>
        <div>
          <h2>{agent.name}</h2>
          <span className="agent-subtle">{agent.modelName}</span>
        </div>
        <span className={`row-status ${status.tone}`} role="status" aria-label={`Agent 状态：${status.label}`}>{status.label}</span>
      </div>
      <div className="agent-actions">
        <button type="button" disabled={toggle.isPending} onClick={() => toggle.mutate()}>{started ? '停止' : '启动'}</button>
        <button type="button" disabled={!detail} onClick={() => setDialog('edit')}>编辑</button>
        <button type="button" className="danger" onClick={() => {
          remove.reset()
          setDialog('delete')
        }}>删除</button>
      </div>
      {toggle.isError && <p role="alert" className="error">{started ? '停止' : '启动'}失败：{describeError(toggle.error)}</p>}
      <Modal open={dialog === 'edit'} title="编辑 Agent" onClose={() => setDialog(null)}>
        {detail && <AgentForm agent={detail} onSaved={() => setDialog(null)} onCancel={() => setDialog(null)} />}
      </Modal>
      <Modal open={dialog === 'delete'} title={blocked ? '暂时无法删除' : '删除 Agent'} onClose={() => setDialog(null)}>
        {blocked
          ? <Confirm message={blocked} confirmLabel="知道了" onCancel={() => setDialog(null)} />
          : <Confirm message={`删除「${agent.name}」及其全部会话记录？删除后无法恢复。`} confirmLabel="确认删除"
            busy={remove.isPending} error={remove.isError ? `删除失败：${describeError(remove.error)}` : null}
            onConfirm={() => remove.mutate()} onCancel={() => setDialog(null)} />}
      </Modal>
    </header>
  )
}
