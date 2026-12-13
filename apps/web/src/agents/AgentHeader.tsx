import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { agentApi, type AgentSummary } from './agentApi'
import { describeError, positionStatus } from './agentModel'
import { AgentForm } from './AgentForm'
import { Modal } from './Modal'
import { afterAgentSaved } from './queries'

export function AgentHeader({ agent }: { agent: AgentSummary }) {
  const client = useQueryClient()
  const [editing, setEditing] = useState(false)
  const started = agent.status === 'started'
  const status = positionStatus(agent)
  const imagesOnly = !agent.implemented && agent.role === 'quality_reviewer'
  const canStart = agent.modelId && (agent.implemented || imagesOnly)
  const toggle = useMutation({
    mutationFn: () => (started ? agentApi.stop(agent.id) : agentApi.start(agent.id)),
    onSuccess: saved => afterAgentSaved(client, saved),
  })
  const close = () => setEditing(false)

  return (
    <header className="agent-context">
      <div className="agent-heading-identity">
        <span className="agent-glyph" aria-hidden="true">{Array.from(agent.name)[0]}</span>
        <div>
          <h2>{agent.name}</h2>
          <span className="agent-subtle">{agent.modelName || '未配置模型'}</span>
        </div>
        <span className={`row-status ${status.tone}`} role="status">{status.label}</span>
      </div>
      <div className="agent-actions">
        <button type="button" disabled={toggle.isPending || (!started && !canStart)}
          onClick={() => toggle.mutate()}>{started ? '停止' : '启动'}{imagesOnly && '图片审核'}</button>
        <button type="button" disabled={toggle.isPending} onClick={() => {
          toggle.reset()
          setEditing(true)
        }}>配置模型</button>
      </div>
      <p className="agent-duty">{agent.description}</p>
      {toggle.isError && <p role="alert" className="error">{started ? '停止' : '启动'}失败：{describeError(toggle.error)}</p>}
      <Modal open={editing} title={`${agent.name} · 配置模型`} onClose={close}>
        <AgentForm agent={agent} onSaved={close} onCancel={close} />
      </Modal>
    </header>
  )
}
