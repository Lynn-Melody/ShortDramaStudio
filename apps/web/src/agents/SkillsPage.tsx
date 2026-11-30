import { useMutation, useQueryClient } from '@tanstack/react-query'
import { type FormEvent, useState } from 'react'
import { agentApi, agentKeys, type SkillDetail } from './agentApi'
import { describeError, isConflict } from './agentModel'
import { Confirm, Modal } from './Modal'
import { afterSkillChanged, useSkill, useSkills } from './queries'

type Dialog = 'create' | 'edit' | 'delete' | null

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
      client.removeQueries({ queryKey: agentKeys.skill(id) })
      await afterSkillChanged(client)
    },
  })
  const close = () => setDialog(null)

  return (
    <section className="skills-columns" aria-label="技能库" hidden={!visible}>
      <aside className="pane agent-directory" aria-label="技能列表">
        <div className="agent-pane-heading">
          <h2>技能库</h2>
          <button type="button" className="new-button" onClick={() => setDialog('create')}>＋ 新建</button>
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
        {skill && <SkillView skill={skill} onEdit={() => setDialog('edit')} onDelete={() => {
          remove.reset()
          setDialog('delete')
        }} />}
      </section>
      <Modal open={dialog === 'create' || dialog === 'edit'} title={dialog === 'edit' ? '编辑技能' : '新建技能'} onClose={close}>
        <SkillForm skill={dialog === 'edit' ? skill : undefined} onCancel={close} onSaved={saved => {
          close()
          setSelectedId(saved.id)
        }} />
      </Modal>
      <Modal open={dialog === 'delete'} title="删除技能" onClose={close}>
        {skill && <Confirm message={`删除「${skill.name}」？删除后无法恢复。`} confirmLabel="确认删除" busy={remove.isPending}
          error={remove.isError ? `删除失败：${describeError(remove.error)}` : null}
          onConfirm={() => remove.mutate(skill.id)} onCancel={close} />}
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

function SkillForm({ skill, onSaved, onCancel }: {
  skill?: SkillDetail
  onSaved: (detail: SkillDetail) => void
  onCancel: () => void
}) {
  const client = useQueryClient()
  const [name, setName] = useState(skill?.name ?? '')
  const [description, setDescription] = useState(skill?.description ?? '')
  const [content, setContent] = useState(skill?.content ?? '')
  const [version, setVersion] = useState(skill?.version)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    setBusy(true)
    setError(null)
    const fields = { name: name.trim(), description: description.trim(), content }
    try {
      const saved = skill
        ? await agentApi.updateSkill(skill.id, { ...fields, version })
        : await agentApi.createSkill(fields)
      await afterSkillChanged(client, saved)
      onSaved(saved)
    } catch (exc) {
      if (skill && isConflict(exc)) {
        const latest = await client.fetchQuery({ queryKey: agentKeys.skill(skill.id), queryFn: () => agentApi.skill(skill.id) })
          .catch(() => null)
        if (latest) setVersion(latest.version)
        setError(`技能已在别处更新${latest ? `（当前第 ${latest.version} 版）` : ''}。你的修改仍保留，确认后再次保存会覆盖最新内容。`)
      } else {
        setError(`保存失败：${describeError(exc)}`)
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <form onSubmit={submit}>
      <label htmlFor="skill-name">名称</label>
      <input id="skill-name" required maxLength={200} value={name} onChange={event => setName(event.target.value)} />
      <label htmlFor="skill-description">用途（可选）</label>
      <input id="skill-description" maxLength={2000} value={description} onChange={event => setDescription(event.target.value)} />
      <label htmlFor="skill-content">技能内容</label>
      <textarea id="skill-content" required rows={7} value={content} onChange={event => setContent(event.target.value)} />
      {error && <p role="alert" className="error">{error}</p>}
      <div className="agent-actions">
        <button type="button" onClick={onCancel}>取消</button>
        <button type="submit" className="primary" disabled={busy || !name.trim() || !content.trim()}>保存</button>
      </div>
    </form>
  )
}
