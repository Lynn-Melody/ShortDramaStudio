import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { agentApi, type AgentDetail, type AgentSession, type AgentSummary } from './agentApi'
import { AGENT_STATUS, deletionBlock, describeError } from './agentModel'
import { AgentForm } from './AgentForm'
import { agentTemplate, downloadTemplate, templateFileName } from './mdTemplate'
import { Confirm, Modal } from './Modal'
import { afterAgentDeleted, afterAgentSaved } from './queries'

/** Each dialog is decided when it opens, so polling cannot turn a refusal into a deletion. */
type Dialog = { kind: 'edit' } | { kind: 'blocked'; reason: string } | { kind: 'delete' } | null

/**
 * The selected agent's identity and its management actions: start/stop, edit and delete.
 * Keyed by agent ID, so a change of selection closes any dialog opened for the previous agent.
 */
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
  const status = AGENT_STATUS[agent.status]
  const close = () => setDialog(null)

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
        <button type="button" disabled={!detail} onClick={() => setDialog({ kind: 'edit' })}>编辑</button>
        <button type="button" disabled={!detail}
          onClick={() => detail && downloadTemplate(templateFileName(detail.name, 'agent'), agentTemplate(detail))}>导出</button>
        <button type="button" className="danger" onClick={() => {
          remove.reset()
          const reason = deletionBlock(agent, sessions)
          setDialog(reason ? { kind: 'blocked', reason } : { kind: 'delete' })
        }}>删除</button>
      </div>
      {toggle.isError && <p role="alert" className="error">{started ? '停止' : '启动'}失败：{describeError(toggle.error)}</p>}
      <Modal open={dialog?.kind === 'edit'} title="编辑 Agent" onClose={close}>
        {detail && <AgentForm agent={detail} onSaved={close} onCancel={close} />}
      </Modal>
      <Modal open={dialog?.kind === 'blocked'} title="暂时无法删除" onClose={close}>
        {dialog?.kind === 'blocked' && <Confirm message={dialog.reason} confirmLabel="知道了" onCancel={close} />}
      </Modal>
      <Modal open={dialog?.kind === 'delete'} title="删除 Agent" onClose={close}>
        <Confirm message={`删除「${agent.name}」及其全部会话记录？删除后无法恢复。`} confirmLabel="确认删除"
          busy={remove.isPending} error={remove.isError ? `删除失败：${describeError(remove.error)}` : null}
          onConfirm={() => remove.mutate()} onCancel={close} />
      </Modal>
    </header>
  )
}
