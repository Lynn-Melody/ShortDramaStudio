import { useMutation, useQueryClient } from '@tanstack/react-query'
import { type FormEvent, useState } from 'react'
import { agentApi, agentKeys, type SkillDetail } from './agentApi'
import { changedFields, describeError } from './agentModel'
import { downloadTemplate, skillFromTemplate, skillTemplate, templateFileName } from './mdTemplate'
import { Confirm, Modal } from './Modal'
import { TemplateImport } from './TemplateImport'
import { afterSkillChanged, afterSkillDeleted, useSkill, useSkills } from './queries'
import { useVersionedSave } from './useVersionedSave'

/** A dialog keeps the skill it was opened for, whatever the selection or polling does meanwhile. */
type Dialog = { kind: 'create' } | { kind: 'edit' | 'delete'; skill: SkillDetail } | null

/** The shared skill library: the list on the left, the selected skill and where it is mounted on the right. */
export function SkillsPage({ visible }: { visible: boolean }) {
  const client = useQueryClient()
  const skills = useSkills()
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [dialog, setDialog] = useState<Dialog>(null)
  const active = skills.items.find(skill => skill.id === selectedId) ?? skills.items[0] ?? null
  const detail = useSkill(active?.id ?? null)
  const skill = detail.data
  const remove = useMutation({
    mutationFn: (id: string) => agentApi.deleteSkill(id),
    onSuccess: async (_, id) => {
      setDialog(null)
      setSelectedId(null)
      await afterSkillDeleted(client, id)
    },
  })
  const close = () => setDialog(null)

  return (
    <section className="skills-columns" aria-label="技能库" hidden={!visible}>
      <aside className="pane agent-directory" aria-label="技能列表">
        <div className="agent-pane-heading">
          <h2>技能库</h2>
          <button type="button" className="new-button" onClick={() => setDialog({ kind: 'create' })}>＋ 新建</button>
        </div>
        <div className="agent-list">
          {skills.query.isError && <p role="alert" className="error">技能读取失败：{describeError(skills.query.error)}</p>}
          {skills.query.isSuccess && !skills.items.length && <p className="empty">还没有技能</p>}
          {skills.items.map(item => (
            <button key={item.id} type="button" className="agent-row" aria-pressed={item.id === active?.id}
              onClick={() => setSelectedId(item.id)}>
              <span className="agent-glyph" aria-hidden="true">✧</span>
              <span>
                <strong>{item.name}</strong>
                {item.description && <span className="agent-subtle">{item.description}</span>}
              </span>
            </button>
          ))}
          {skills.query.hasNextPage && <button type="button" className="more" onClick={() => skills.query.fetchNextPage()}>加载更多</button>}
        </div>
      </aside>
      <section className="pane skill-detail" aria-label="技能详情">
        {!active && <p className="empty">新建技能后可将它挂载到专业 Agent</p>}
        {active && detail.isError && <p role="alert" className="error agent-notice">技能读取失败：{describeError(detail.error)}</p>}
        {active && !skill && detail.isPending && <p className="empty">正在读取技能</p>}
        {skill && <SkillView skill={skill} onEdit={() => setDialog({ kind: 'edit', skill })} onDelete={() => {
          remove.reset()
          setDialog({ kind: 'delete', skill })
        }} />}
      </section>
      <Modal open={dialog?.kind === 'create' || dialog?.kind === 'edit'} title={dialog?.kind === 'edit' ? '编辑技能' : '新建技能'}
        onClose={close}>
        <SkillForm skill={dialog?.kind === 'edit' ? dialog.skill : undefined} onCancel={close} onSaved={saved => {
          close()
          setSelectedId(saved.id)
        }} />
      </Modal>
      <Modal open={dialog?.kind === 'delete'} title="删除技能" onClose={close}>
        {dialog?.kind === 'delete' && <Confirm message={`删除「${dialog.skill.name}」？删除后无法恢复。`} confirmLabel="确认删除"
          busy={remove.isPending} error={remove.isError ? `删除失败：${describeError(remove.error)}` : null}
          onConfirm={() => remove.mutate(dialog.skill.id)} onCancel={close} />}
      </Modal>
    </section>
  )
}

function SkillView({ skill, onEdit, onDelete }: { skill: SkillDetail; onEdit: () => void; onDelete: () => void }) {
  const mounted = skill.agents.length > 0
  return (
    <>
      <div className="skill-heading">
        <span className="agent-glyph" aria-hidden="true">✧</span>
        <h2>{skill.name}</h2>
        <div className="agent-actions">
          <button type="button" onClick={onEdit}>编辑</button>
          <button type="button" onClick={() => downloadTemplate(templateFileName(skill.name, 'skill'), skillTemplate(skill))}>导出</button>
          <button type="button" className="danger" disabled={mounted} onClick={onDelete}>删除</button>
        </div>
      </div>
      <div className="skill-body">
        {skill.description && <><h2>用途</h2><p>{skill.description}</p></>}
        <h2>技能内容</h2>
        <p>{skill.content}</p>
        <h2>挂载情况</h2>
        {mounted ? (
          <>
            <div className="agent-chips" aria-label="已挂载的 Agent">
              {skill.agents.map(agent => <span key={agent.id} className="agent-chip">{agent.name}</span>)}
            </div>
            <p className="agent-subtle">解除全部挂载后可删除此技能。</p>
          </>
        ) : <p className="agent-subtle">未挂载</p>}
      </div>
    </>
  )
}

type Draft = { name: string; description: string; content: string }
const draftOf = (skill?: SkillDetail): Draft =>
  ({ name: skill?.name ?? '', description: skill?.description ?? '', content: skill?.content ?? '' })

/** Create a skill, or edit one sending only the fields changed since the version it was opened at. */
function SkillForm({ skill, onSaved, onCancel }: {
  skill?: SkillDetail
  onSaved: (detail: SkillDetail) => void
  onCancel: () => void
}) {
  const client = useQueryClient()
  const [draft, setDraft] = useState(() => draftOf(skill))
  const [importing, setImporting] = useState(false)
  const save = useVersionedSave({
    initial: skill, draftOf, setDraft, versionOf: detail => detail.version,
    readLatest: () => client.fetchQuery({ queryKey: agentKeys.skill(skill!.id), queryFn: () => agentApi.skill(skill!.id) }),
    write: (base, current) => base
      ? agentApi.updateSkill(base.id, { ...changedFields(current, draftOf(base)), version: base.version })
      : agentApi.createSkill(current),
    afterSave: async saved => {
      await afterSkillChanged(client, saved)
      onSaved(saved)
    },
  })
  const set = (key: keyof Draft, value: string) => setDraft(current => ({ ...current, [key]: value }))

  const submit = (event: FormEvent) => {
    event.preventDefault()
    if (importing) return
    void save.submit({ ...draft, name: draft.name.trim(), description: draft.description.trim() })
  }

  const importTemplate = async (text: string, fileName: string) => {
    const { notices } = skillFromTemplate(text, fileName, draft)
    setDraft(latest => skillFromTemplate(text, fileName, latest).draft)
    return notices
  }

  return (
    <form onSubmit={submit}>
      {!skill && <TemplateImport disabled={save.busy} apply={importTemplate} onBusyChange={setImporting} />}
      <fieldset className="form-fields" disabled={save.busy || importing}>
      <label htmlFor="skill-name">名称</label>
      <input id="skill-name" required maxLength={200} value={draft.name} onChange={event => set('name', event.target.value)} />
      <label htmlFor="skill-description">用途（可选）</label>
      <input id="skill-description" maxLength={2000} value={draft.description} onChange={event => set('description', event.target.value)} />
      <label htmlFor="skill-content">技能内容</label>
      <textarea id="skill-content" required maxLength={50_000} rows={7} value={draft.content}
        onChange={event => set('content', event.target.value)} />
      </fieldset>
      {save.message && <p role="alert" className="error">{save.message}</p>}
      <div className="agent-actions">
        <button type="button" onClick={onCancel}>取消</button>
        <button type="submit" className="primary" disabled={save.busy || importing || !draft.name.trim() || !draft.content.trim()}>保存</button>
      </div>
    </form>
  )
}
