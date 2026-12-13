import { useQueryClient } from '@tanstack/react-query'
import { type FormEvent, useState } from 'react'
import { agentApi, type AgentSummary } from './agentApi'
import { describeError, isStaleVersion } from './agentModel'
import { afterAgentSaved, useModels } from './queries'

export function AgentForm({ agent, onSaved, onCancel }: {
  agent: AgentSummary
  onSaved: () => void
  onCancel: () => void
}) {
  const client = useQueryClient()
  const models = useModels()
  // Polling must not change the version against which the user opened this form.
  const [base, setBase] = useState(agent)
  const [modelId, setModelId] = useState(agent.modelId)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const options = models.data?.items ?? []
  const available = options.some(item => item.id === modelId)

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    if (busy || !available || modelId === base.modelId) return
    setBusy(true)
    setMessage('')
    try {
      const saved = await agentApi.updateAgent(base.id, { modelId, configVersion: base.configVersion })
      await afterAgentSaved(client, saved)
      onSaved()
    } catch (exc) {
      const latest = isStaleVersion(exc) ? await agentApi.agent(base.id).catch(() => null) : null
      if (latest) {
        setBase(latest)
        setMessage(`已在别处保存了第 ${latest.configVersion} 版，当前模型为「${latest.modelName}」。${latest.modelId === modelId
          ? '与你的选择相同，无需再次保存。' : '确认后可再次保存你的选择。'}`)
      } else {
        setMessage(`保存失败：${describeError(exc)}`)
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <form onSubmit={submit}>
      <label htmlFor="agent-model">模型</label>
      <select id="agent-model" required disabled={busy || !options.length}
        value={modelId} onChange={event => setModelId(event.target.value)}>
        <option value="" disabled>{models.isPending ? '正在读取模型' : '选择模型'}</option>
        {modelId && !available && <option value={modelId} disabled>{base.modelName || modelId}（不可用）</option>}
        {options.map(model => <option key={model.id} value={model.id}>{model.name} · {model.id}</option>)}
      </select>
      {models.isError && <p role="alert" className="error">模型列表读取失败：{describeError(models.error)}</p>}
      {models.isSuccess && !options.length && <p role="alert" className="error">暂无可选模型，请联系管理员配置。</p>}
      <p className="agent-subtle">{agent.role === 'sound_director'
        ? '配音音效尚未开放，可预先选择模型。'
        : '保存后，新请求将使用所选模型。已有会话和处理中的请求不受影响。'}</p>
      {message && <p role="alert" className="error">{message}</p>}
      <div className="agent-actions">
        <button type="button" onClick={onCancel}>取消</button>
        <button type="submit" className="primary" disabled={busy || !available || modelId === base.modelId}>保存</button>
      </div>
    </form>
  )
}
