import { useQueryClient } from '@tanstack/react-query'
import { type FormEvent, useState } from 'react'
import { agentApi, agentKeys, type AgentDetail } from './agentApi'
import { describeError, isConflict, toggleSkill } from './agentModel'
import { afterAgentSaved, useModels, useSkills } from './queries'

/** Create an agent, or edit one against the configuration version it was opened with. */
export function AgentForm({ agent, onSaved, onCancel }: {
  agent?: AgentDetail
  onSaved: (detail: AgentDetail) => void
  onCancel: () => void
}) {
  const client = useQueryClient()
  const models = useModels()
  const skills = useSkills()
  const [name, setName] = useState(agent?.name ?? '')
  const [modelId, setModelId] = useState(agent?.modelId ?? '')
  const [prompt, setPrompt] = useState(agent?.prompt ?? '')
  const [skillIds, setSkillIds] = useState(() => agent?.skills.map(skill => skill.id) ?? [])
  const [configVersion, setConfigVersion] = useState(agent?.configVersion)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const modelOptions = models.data?.items ?? []
  const missingModel = agent && !modelOptions.some(model => model.id === agent.modelId)

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    setBusy(true)
    setError(null)
    const fields = { name: name.trim(), modelId, prompt, skillIds }
    try {
      const saved = agent
        ? await agentApi.updateAgent(agent.id, { ...fields, configVersion })
        : await agentApi.createAgent(fields)
      await afterAgentSaved(client, saved)
      onSaved(saved)
    } catch (exc) {
      if (agent && isConflict(exc)) {
        // Keep the user's edits; the next save applies them on top of the version just read.
        const latest = await client.fetchQuery({ queryKey: agentKeys.agent(agent.id), queryFn: () => agentApi.agent(agent.id) })
          .catch(() => null)
        if (latest) setConfigVersion(latest.configVersion)
        setError(`配置已在别处更新${latest ? `（当前第 ${latest.configVersion} 版）` : ''}。你的修改仍保留，确认后再次保存会覆盖最新配置。`)
      } else {
        setError(`保存失败：${describeError(exc)}`)
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <form onSubmit={submit}>
      <label htmlFor="agent-name">名称</label>
      <input id="agent-name" required maxLength={200} value={name} onChange={event => setName(event.target.value)} />
      <label htmlFor="agent-model">模型</label>
      <select id="agent-model" required value={modelId} onChange={event => setModelId(event.target.value)}>
        <option value="" disabled>{models.isPending ? '正在读取模型' : '选择模型'}</option>
        {missingModel && <option value={agent.modelId}>{agent.modelName}</option>}
        {modelOptions.map(model => <option key={model.id} value={model.id}>{model.name}</option>)}
      </select>
      {models.isError && <p role="alert" className="error">模型列表读取失败：{describeError(models.error)}</p>}
      <label htmlFor="agent-prompt">提示词</label>
      <textarea id="agent-prompt" required rows={5} value={prompt} onChange={event => setPrompt(event.target.value)} />
      <fieldset>
        <legend>挂载技能</legend>
        {skills.items.map(skill => (
          <label key={skill.id}>
            <input type="checkbox" checked={skillIds.includes(skill.id)}
              onChange={event => setSkillIds(ids => toggleSkill(ids, skill.id, event.target.checked))} />
            {skill.name}
          </label>
        ))}
        {skills.query.isSuccess && !skills.items.length && <p className="agent-subtle">技能库暂无技能</p>}
        {skills.query.isError && <p role="alert" className="error">技能读取失败：{describeError(skills.query.error)}</p>}
        {skills.query.hasNextPage && (
          <button type="button" className="more" onClick={() => skills.query.fetchNextPage()}>加载更多技能</button>
        )}
      </fieldset>
      {error && <p role="alert" className="error">{error}</p>}
      <div className="agent-actions">
        <button type="button" onClick={onCancel}>取消</button>
        <button type="submit" className="primary" disabled={busy || !name.trim() || !modelId || !prompt.trim()}>保存</button>
      </div>
    </form>
  )
}
