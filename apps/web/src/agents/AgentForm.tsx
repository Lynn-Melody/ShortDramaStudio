import { type InfiniteData, useQueryClient } from '@tanstack/react-query'
import { type FormEvent, useState } from 'react'
import { agentApi, agentKeys, type AgentDetail, type SkillList, type SkillSummary } from './agentApi'
import { changedFields, describeError, toggleSkill } from './agentModel'
import { agentFromTemplate } from './mdTemplate'
import { TemplateImport } from './TemplateImport'
import { useVersionedSave } from './useVersionedSave'
import { afterAgentSaved, readAllSkills, useModels, useSkills } from './queries'

const MAX_SKILLS = 50
const MAX_TEXT = 50_000

type Draft = { name: string; modelId: string; prompt: string; skillIds: string[] }
const draftOf = (agent?: AgentDetail): Draft => ({
  name: agent?.name ?? '', modelId: agent?.modelId ?? '', prompt: agent?.prompt ?? '',
  skillIds: agent?.skills.map(skill => skill.id) ?? [],
})

/**
 * Create an agent, or edit one. An edit sends only the fields changed since the version it was
 * opened at, so a retry after someone else's save does not overwrite their other changes.
 */
export function AgentForm({ agent, onSaved, onCancel }: {
  agent?: AgentDetail
  onSaved: (detail: AgentDetail) => void
  onCancel: () => void
}) {
  const client = useQueryClient()
  const models = useModels()
  const skills = useSkills()
  const [draft, setDraft] = useState(() => draftOf(agent))
  const [importing, setImporting] = useState(false)
  // Skills a template mounted, listed even while they sit on pages the skill list has not loaded.
  const [importedSkills, setImportedSkills] = useState<SkillSummary[]>([])
  // Listed skills an import found gone from the library and not mounted, hidden until the list is
  // next refreshed (it was at version `at`), so they cannot be mounted again meanwhile.
  const [gone, setGone] = useState<{ ids: ReadonlySet<string>; at: number } | null>(null)
  const save = useVersionedSave({
    initial: agent, draftOf, setDraft, versionOf: detail => detail.configVersion,
    readLatest: () => client.fetchQuery({ queryKey: agentKeys.agent(agent!.id), queryFn: () => agentApi.agent(agent!.id) }),
    write: (base, current) => base
      ? agentApi.updateAgent(base.id, { ...changedFields(current, draftOf(base)), configVersion: base.configVersion })
      : agentApi.createAgent(current),
    afterSave: async saved => {
      await afterAgentSaved(client, saved)
      onSaved(saved)
    },
  })
  const set = <K extends keyof Draft>(key: K, value: Draft[K]) => setDraft(current => ({ ...current, [key]: value }))

  const modelOptions = models.data?.items ?? []
  const missingModel = agent && !modelOptions.some(model => model.id === agent.modelId)
  const tooManySkills = draft.skillIds.length > MAX_SKILLS
  // Product requires a prompt on creation; an existing agent saved with an empty one stays editable.
  const promptMissing = !agent && !draft.prompt.trim()
  const listed = new Set(skills.items.map(skill => skill.id))
  const hidden = gone && gone.at === skills.query.dataUpdatedAt ? gone.ids : null
  const skillOptions = [
    ...skills.items.filter(skill => !hidden?.has(skill.id)),
    ...importedSkills.filter(skill => !listed.has(skill.id)),
  ]

  // Template skills are matched by name against the whole library; the ones mounted keep their
  // checkbox whatever page the list has reached. Fields stay locked meanwhile.
  const importTemplate = async (text: string, fileName: string) => {
    let listedAtRead = { ids: [] as string[], at: 0 }
    const [modelList, skillList] = await Promise.all([
      client.fetchQuery({ queryKey: agentKeys.models, queryFn: agentApi.models, staleTime: 60_000 })
        .then(list => list.items, () => null),
      // The list as cached when the library read returns is what the read can judge.
      readAllSkills().then(items => {
        const state = client.getQueryState<InfiniteData<SkillList>>(agentKeys.skills)
        listedAtRead = { ids: state?.data?.pages.flatMap(page => page.items.map(skill => skill.id)) ?? [], at: state?.dataUpdatedAt ?? 0 }
        return items
      }).catch(() => null),
    ])
    const catalog = { models: modelList, skills: skillList }
    const imported = agentFromTemplate(text, fileName, draft, catalog)
    setDraft(latest => agentFromTemplate(text, fileName, latest, catalog).draft)
    // List the skills now mounted: from the library as just read, or, for one it no longer has, the
    // summary listed before, so it can still be unmounted. Unmounted ones that are gone drop out.
    if (skillList) {
      const mountedIds = imported.draft.skillIds
      const inLibrary = new Set(skillList.map(skill => skill.id))
      setImportedSkills(previous => [
        ...skillList.filter(skill => mountedIds.includes(skill.id)),
        ...previous.filter(skill => mountedIds.includes(skill.id) && !inLibrary.has(skill.id)),
      ])
      setGone({ ids: new Set(listedAtRead.ids.filter(id => !inLibrary.has(id) && !mountedIds.includes(id))), at: listedAtRead.at })
      // Read the list again soon, so it catches up with the library just read; a read in flight,
      // such as a page the user asked for, is left to finish rather than cancelled.
      void client.invalidateQueries({ queryKey: agentKeys.skills }, { cancelRefetch: false })
    }
    return imported.notices
  }

  const submit = (event: FormEvent) => {
    event.preventDefault()
    if (importing) return
    void save.submit({ ...draft, name: draft.name.trim() })
  }

  return (
    <form onSubmit={submit}>
      {!agent && <TemplateImport disabled={save.busy} apply={importTemplate} onBusyChange={setImporting} />}
      <fieldset className="form-fields" disabled={save.busy || importing}>
      <label htmlFor="agent-name">名称</label>
      <input id="agent-name" required maxLength={200} value={draft.name} onChange={event => set('name', event.target.value)} />
      <label htmlFor="agent-model">模型</label>
      <select id="agent-model" required value={draft.modelId} onChange={event => set('modelId', event.target.value)}>
        <option value="" disabled>{models.isPending ? '正在读取模型' : '选择模型'}</option>
        {missingModel && <option value={agent.modelId}>{agent.modelName}</option>}
        {modelOptions.map(model => <option key={model.id} value={model.id}>{model.name}</option>)}
      </select>
      {models.isError && <p role="alert" className="error">模型列表读取失败：{describeError(models.error)}</p>}
      <label htmlFor="agent-prompt">提示词</label>
      <textarea id="agent-prompt" required={!agent} maxLength={MAX_TEXT} rows={5} value={draft.prompt}
        onChange={event => set('prompt', event.target.value)} />
      <fieldset>
        <legend>挂载技能</legend>
        {skillOptions.map(skill => (
          <label key={skill.id}>
            <input type="checkbox" checked={draft.skillIds.includes(skill.id)}
              onChange={event => set('skillIds', toggleSkill(draft.skillIds, skill.id, event.target.checked))} />
            {skill.name}
          </label>
        ))}
        {skills.query.isSuccess && !skillOptions.length && <p className="agent-subtle">技能库暂无技能</p>}
        {skills.query.isError && <p role="alert" className="error">技能读取失败：{describeError(skills.query.error)}</p>}
        {skills.query.hasNextPage && (
          <button type="button" className="more" onClick={() => skills.query.fetchNextPage()}>加载更多技能</button>
        )}
      </fieldset>
      </fieldset>
      {tooManySkills && <p role="alert" className="error">一个 Agent 最多挂载 {MAX_SKILLS} 项技能。</p>}
      {save.message && <p role="alert" className="error">{save.message}</p>}
      <div className="agent-actions">
        <button type="button" onClick={onCancel}>取消</button>
        <button type="submit" className="primary"
          disabled={save.busy || importing || !draft.name.trim() || !draft.modelId || promptMissing || tooManySkills}>保存</button>
      </div>
    </form>
  )
}
