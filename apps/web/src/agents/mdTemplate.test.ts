import { describe, expect, it } from 'vitest'
import type { AgentDetail, SkillDetail } from './agentApi'
import {
  agentFromTemplate, agentTemplate, parseTemplate, readTemplateFile, skillFromTemplate, skillTemplate,
  TemplateError, templateFileName,
} from './mdTemplate'

const models = [{ id: 'model-a', name: '测试模型 A' }, { id: 'model-b', name: '测试模型 B' }]
const skill = (id: string, name: string) => ({ id, name, description: '', version: 1 })
const skills = [skill('s1', '分场结构'), skill('s2', '角色一致性'), skill('s3', '重名'), skill('s4', '重名')]
const empty = { name: '', modelId: '', prompt: '', skillIds: [] }
const BOM = String.fromCharCode(0xfeff)

describe('template parsing', () => {
  it('reads scalars, quoted values, block text and both list forms', () => {
    const template = parseTemplate([
      '---',
      '# a comment',
      'name: 短剧编剧  # trailing comment',
      'model: "model: a"',
      "quoted: 'it''s'",
      'flow: [分场结构, "a, b", \'c\']',
      'block:',
      '  - 一',
      '- 二',
      'text: |',
      '  第一行',
      '    缩进',
      'folded: >',
      '  一',
      '  二',
      'none: []',
      '---',
      '',
      '正文',
    ].join('\n'))
    expect(template.fields).toEqual({
      name: '短剧编剧', model: 'model: a', quoted: "it's", flow: ['分场结构', 'a, b', 'c'], block: ['一', '二'],
      text: '第一行\n  缩进', folded: '一 二', none: [],
    })
    expect(template.body).toBe('正文')
  })

  it('keeps the body line breaks as written, dropping only the final break and the BOM', () => {
    expect(parseTemplate(`${BOM}第一行\r\n第二行\r\n`)).toEqual({ fields: {}, body: '第一行\r\n第二行' })
    expect(parseTemplate('正文\n\n')).toEqual({ fields: {}, body: '正文\n' })
    expect(parseTemplate('---\r\nname: 甲\r\n---\r\n\r\n一\r\n二\r\n')).toEqual({ fields: { name: '甲' }, body: '一\r\n二' })
    expect(parseTemplate('---\nname: 甲\n---\n正文\r').body).toBe('正文')
    expect(parseTemplate('甲\r\n乙\n')).toEqual({ fields: {}, body: '甲\r\n乙' })
    expect(parseTemplate('---\rname: 甲\r---\r正文\r')).toEqual({ fields: { name: '甲' }, body: '正文' })
  })

  it('reads every body back unchanged after export, whatever its line breaks', () => {
    const bodies = ['', 'x', 'x\r', '\r', '\n', '\r\n', 'x\r\n', '\r\nx', '\rx\n\r', '\n\nx\n\n', 'a\n---\nb', '---']
    for (const content of bodies) {
      const text = skillTemplate({ id: 's', name: '甲', description: '', content, version: 1, agents: [] })
      expect(skillFromTemplate(text, 'a.md', { name: '', description: '', content: '' }).draft.content).toBe(content)
    }
  })

  it('reads escaped quotes in lists and comments after quoted values or the closing bracket', () => {
    expect(parseTemplate('---\nskills: ["a\\", b", \'c, d\', e] # 注释\nname: "甲" # 注释\n---\n').fields)
      .toEqual({ skills: ['a", b', 'c, d', 'e'], name: '甲' })
    expect(parseTemplate('---\nskills: ["剪辑] #参考", 分镜]\n---\n').fields).toEqual({ skills: ['剪辑] #参考', '分镜'] })
    expect(parseTemplate('---\nskills: [a] b\n---\n').fields).toEqual({ skills: null })
  })

  it('rejects unclosed frontmatter and lines that are not entries', () => {
    expect(() => parseTemplate('---\nname: a\n正文')).toThrow(/结尾/)
    expect(() => parseTemplate('---\n就是一行字\n---\n')).toThrow(/第 2 行/)
  })

  it('marks values outside the supported subset, whatever the key', () => {
    const fields = parseTemplate([
      '---', 'a: {broken', 'b: [x, y', 'c: x: y', 'd: *alias', 'e: "bad \\x41"', 'f:', '  nested: map', '---', '',
    ].join('\n')).fields
    expect(fields).toEqual({ a: null, b: null, c: null, d: null, e: null, f: null })
  })
})

describe('agent templates', () => {
  const detail: AgentDetail = {
    id: 'a1', name: '编剧: "悬疑"', modelId: 'model-b', modelName: '测试模型 B', status: 'stopped', configVersion: 3,
    prompt: '\n  第一行 # 不是注释\r\n---\n结尾\n', skills: [skills[0], skills[1]],
  }

  it('round-trips an exported agent into the same form contents', () => {
    const text = agentTemplate(detail)
    expect(text.startsWith('---\nname: "编剧: \\"悬疑\\""\nmodel: model-b\nskills:\n  - 分场结构\n  - 角色一致性\n---\n\n')).toBe(true)
    const imported = agentFromTemplate(text, 'ignored.md', empty, { models, skills })
    expect(imported).toEqual({
      draft: { name: detail.name, modelId: 'model-b', prompt: detail.prompt, skillIds: ['s1', 's2'] }, notices: [],
    })
  })

  it('matches models by ID then name and reports what it cannot match', () => {
    const text = '---\nmodel: 测试模型 A\nskills: [分场结构, 未知技能, 重名, 分场结构]\ndescription: x\ntools: Read\n---\n提示'
    const imported = agentFromTemplate(text, '编剧.md', empty, { models, skills })
    expect(imported.draft).toEqual({ name: '编剧', modelId: 'model-a', prompt: '提示', skillIds: ['s1'] })
    expect(imported.notices).toEqual([
      '已忽略未识别的字段：description、tools', '未找到技能：未知技能', '有多个同名技能，请手动勾选：重名',
    ])

    const missing = agentFromTemplate('---\nmodel: gone\n---\n提示', 'a.md', { ...empty, modelId: 'model-b' }, { models, skills })
    expect(missing.draft.modelId).toBe('model-b')
    expect(missing.notices).toEqual(['模型「gone」不可用，请手动选择。'])
  })

  it('keeps the current model and skills when the template does not name them', () => {
    const current = { name: '旧', modelId: 'model-a', prompt: '旧', skillIds: ['s2'] }
    expect(agentFromTemplate('只有正文\n', 'new.markdown', current, { models, skills }).draft)
      .toEqual({ name: 'new', modelId: 'model-a', prompt: '只有正文', skillIds: ['s2'] })
  })

  it('reports what it could not check when the model list or skill library is unavailable', () => {
    const current = { ...empty, modelId: 'model-a', skillIds: ['s2'] }
    const imported = agentFromTemplate('---\nmodel: model-b\nskills: 分场结构\n---\n', 'a.md', current, { models: null, skills: null })
    expect(imported.draft).toMatchObject({ modelId: 'model-a', skillIds: ['s2'] })
    expect(imported.notices).toEqual(['模型列表读取失败，请手动选择模型「model-b」。', '技能库读取失败，未导入技能：分场结构'])
  })

  it('refuses unreadable fields it uses and ignores unreadable fields it does not', () => {
    const context = { models, skills }
    expect(() => agentFromTemplate('---\nname: {broken\n---\n', 'a.md', empty, context)).toThrow('frontmatter 字段「name」的格式无法识别。')
    expect(() => agentFromTemplate('---\nskills: [a, b\n---\n', 'a.md', empty, context)).toThrow(/skills/)
    expect(() => agentFromTemplate('---\nmodel: [a]\n---\n', 'a.md', empty, context)).toThrow(/model.*应为文本/)
    const ignored = agentFromTemplate('---\ndescription:\n  nested: map\n---\n提示', 'a.md', empty, context)
    expect(ignored.notices).toEqual(['已忽略未识别的字段：description'])
    expect(() => skillFromTemplate('---\ndescription:\n  nested: map\n---\n内容', 'a.md', { name: '', description: '', content: '' }))
      .toThrow(/description/)
  })

  it('accepts names and prompts at the limits and refuses longer or multi-line names', () => {
    const context = { models, skills }
    expect(agentFromTemplate(`---\nname: ${'名'.repeat(200)}\n---\n${'x'.repeat(50_000)}`, 'a.md', empty, context).draft.prompt)
      .toHaveLength(50_000)
    expect(() => agentFromTemplate(`---\nname: ${'名'.repeat(201)}\n---\n`, 'a.md', empty, context)).toThrow(TemplateError)
    expect(() => agentFromTemplate('x'.repeat(50_001), 'a.md', empty, context)).toThrow(/提示词/)
    expect(() => agentFromTemplate('---\nname: |\n  甲\n  乙\n---\n', 'a.md', empty, context)).toThrow('名称不能包含换行。')
  })
})

describe('skill templates', () => {
  const current = { name: '', description: '', content: '' }

  it('round-trips an exported skill and keeps the description when the template has none', () => {
    const detail: SkillDetail = {
      id: 's1', name: 'true', description: '统一剧本场次格式', content: '用场号标记场景。\r\n', version: 2, agents: [],
    }
    const text = skillTemplate(detail)
    expect(text).toBe('---\nname: "true"\ndescription: 统一剧本场次格式\n---\n\n用场号标记场景。\r\n\n')
    expect(skillFromTemplate(text, 'x.md', current).draft).toEqual({ name: 'true', description: '统一剧本场次格式', content: detail.content })
    expect(skillFromTemplate('内容', '技能.md', { ...current, description: '原用途' }).draft)
      .toEqual({ name: '技能', description: '原用途', content: '内容' })
  })

  it('refuses descriptions that are too long or span lines', () => {
    expect(skillFromTemplate(`---\ndescription: ${'x'.repeat(2000)}\n---\n`, 'a.md', current).draft.description).toHaveLength(2000)
    expect(() => skillFromTemplate(`---\ndescription: ${'x'.repeat(2001)}\n---\n`, 'a.md', current)).toThrow(/用途/)
    expect(() => skillFromTemplate('---\ndescription: |\n  甲\n  乙\n---\n', 'a.md', current)).toThrow('用途不能包含换行。')
  })
})

describe('template files', () => {
  it('reads UTF-8 and refuses other encodings and oversized files', async () => {
    await expect(readTemplateFile(new File([`${BOM}中文`], 'a.md'))).resolves.toBe('中文')
    await expect(readTemplateFile(new File([new Uint8Array([0xd6, 0xd0])], 'a.md'))).rejects.toThrow(/UTF-8/)
    await expect(readTemplateFile(new File([new Uint8Array(1024 * 1024 + 1)], 'a.md'))).rejects.toThrow(/1 MB/)
  })

  it('names downloads safely', () => {
    expect(templateFileName('编剧/分镜: v2?', 'agent')).toBe('编剧_分镜_ v2_.md')
    expect(templateFileName(' .. ', 'agent')).toBe('agent.md')
  })
})
