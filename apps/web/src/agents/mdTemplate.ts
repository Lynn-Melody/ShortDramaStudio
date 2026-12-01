import type { AgentDetail, AgentModel, SkillDetail, SkillSummary } from './agentApi'

/**
 * Markdown templates for agents and skills: an optional `---` frontmatter holding the settings and
 * a body holding the prompt or skill content. Importing only fills in a new-item form; exporting
 * writes the same format back, and a body survives export and import unchanged.
 *
 * The frontmatter reader takes the small YAML subset templates need: `key: value` scalars (plain,
 * single- or double-quoted), `|` / `>` block text, and lists written `[a, b]` or as `- item` lines.
 */

export const MAX_TEMPLATE_BYTES = 1024 * 1024
export const MAX_NAME = 200
export const MAX_TEXT = 50_000
export const MAX_DESCRIPTION = 2000

type Value = string | string[]
export type Template = { fields: Record<string, Value>; body: string }

export class TemplateError extends Error {}

/** Decode a template file, refusing anything that is not UTF-8 or too large to be a template. */
export async function readTemplateFile(file: File): Promise<string> {
  if (file.size > MAX_TEMPLATE_BYTES) throw new TemplateError('模板文件不能超过 1 MB。')
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer())
  } catch {
    throw new TemplateError('模板文件不是 UTF-8 编码。')
  }
}

const DELIMITER = /^---[ \t]*$/
const CLOSING = /^(---|\.\.\.)[ \t]*$/
const ENTRY = /^([A-Za-z_][\w-]*)[ \t]*:(?:[ \t]+(.*))?$/

export function parseTemplate(text: string): Template {
  const lines = text.replace(/^\uFEFF/, '').replace(/\r\n?/g, '\n').split('\n')
  if (!DELIMITER.test(lines[0])) return { fields: {}, body: trimBody(lines.join('\n'), false) }
  const end = lines.findIndex((line, index) => index > 0 && CLOSING.test(line))
  if (end < 0) throw new TemplateError('frontmatter 缺少结尾的「---」。')
  return { fields: parseFields(lines.slice(1, end)), body: trimBody(lines.slice(end + 1).join('\n'), true) }
}

/** Drop the blank line that separates frontmatter from the body, and the file's final newline. */
function trimBody(body: string, separated: boolean) {
  const start = separated && body.startsWith('\n') ? 1 : 0
  const stop = body.endsWith('\n') && body.length > start ? body.length - 1 : body.length
  return body.slice(start, stop)
}

const isBlank = (line: string) => !line.trim() || line.trimStart().startsWith('#')
const isIndented = (line: string) => /^[ \t]/.test(line)
const listItem = (line: string) => /^[ \t]*-(?:[ \t]+(.*))?$/.exec(line)

function parseFields(lines: string[]) {
  const fields: Record<string, Value> = {}
  for (let index = 0; index < lines.length; index++) {
    const line = lines[index]
    if (isBlank(line)) continue
    const match = ENTRY.exec(line)
    if (!match) throw new TemplateError(`frontmatter 第 ${index + 2} 行无法识别：${line.trim()}`)
    const [, key, raw = ''] = match
    // Lines belonging to this entry: indented ones, and `- item` lines directly under the key.
    const block: string[] = []
    while (index + 1 < lines.length) {
      const next = lines[index + 1]
      if (!isIndented(next) && !listItem(next) && next.trim()) break
      block.push(next)
      index++
    }
    while (block.length && !block[block.length - 1].trim()) block.pop()
    try {
      fields[key] = parseValue(raw.trim(), block)
    } catch (error) {
      if (!(error instanceof TemplateError)) throw error
      // Other tools' keys may use YAML this reader does not take; only the keys templates use must parse.
      if (KNOWN_KEYS.has(key)) throw new TemplateError(`frontmatter 字段「${key}」的格式无法识别。`)
      fields[key] = ''
    }
  }
  return fields
}

const KNOWN_KEYS = new Set(['name', 'model', 'skills', 'description'])

function parseValue(value: string, block: string[]): Value {
  if (/^[|>][+-]?$/.test(value)) return blockText(block, value.startsWith('>'))
  const content = block.filter(line => !isBlank(line))
  if (content.length) {
    if (value) throw new TemplateError('value and block')
    return content.map(line => {
      const item = listItem(line)
      if (!item) throw new TemplateError('not a list')
      return scalar((item[1] ?? '').trim())
    })
  }
  if (value.startsWith('[')) return flowList(value)
  return scalar(value)
}

function blockText(block: string[], folded: boolean) {
  const indent = Math.min(...block.filter(line => line.trim()).map(line => /^[ \t]*/.exec(line)![0].length))
  const lines = block.map(line => line.slice(Number.isFinite(indent) ? indent : 0))
  return (folded ? lines.join('\n').replace(/([^\n])\n(?=[^\n])/g, '$1 ') : lines.join('\n')).trimEnd()
}

function scalar(value: string): string {
  if (value.startsWith('"')) {
    try {
      const parsed: unknown = JSON.parse(value)
      if (typeof parsed === 'string') return parsed
    } catch { /* reported below */ }
    throw new TemplateError('bad double-quoted string')
  }
  if (value.startsWith("'")) {
    if (!/^'(?:[^']|'')*'$/.test(value)) throw new TemplateError('bad single-quoted string')
    return value.slice(1, -1).replace(/''/g, "'")
  }
  return value.replace(/[ \t]+#.*$/, '').trim()
}

function flowList(value: string): string[] {
  if (!value.endsWith(']')) throw new TemplateError('unclosed list')
  const inner = value.slice(1, -1)
  const items: string[] = []
  let current = ''
  let quote = ''
  for (const char of inner) {
    if (quote) {
      current += char
      if (char === quote) quote = ''
    } else if (char === '"' || char === "'") {
      quote = char
      current += char
    } else if (char === ',') {
      items.push(current)
      current = ''
    } else current += char
  }
  if (quote) throw new TemplateError('unclosed quote')
  items.push(current)
  const parsed = items.map(item => item.trim())
  if (parsed.length === 1 && !parsed[0]) return []
  if (parsed.some(item => !item)) throw new TemplateError('empty item')
  return parsed.map(scalar)
}

/** Write a template; strings that YAML could read as something else are double-quoted. */
export function formatTemplate(fields: [string, Value][], body: string) {
  const lines = ['---']
  for (const [key, value] of fields) {
    if (typeof value === 'string') lines.push(`${key}: ${quote(value)}`)
    else if (!value.length) lines.push(`${key}: []`)
    else lines.push(`${key}:`, ...value.map(item => `  - ${quote(item)}`))
  }
  lines.push('---', '', `${body}\n`)
  return lines.join('\n')
}

const RESERVED = /^(true|false|yes|no|on|off|null|~|[-+]?(\d|\.\d))/i
function quote(value: string) {
  const plain = value === value.trim() && /^[^\s\-?:,[\]{}#&*!|>'"%@`][^:#\n\r\t]*$/.test(value) && !RESERVED.test(value)
  return plain ? value : JSON.stringify(value)
}

const fileStem = (fileName: string) => fileName.replace(/\.(md|markdown)$/i, '').trim()

/** A name for a downloaded template that every desktop file system accepts. */
export function templateFileName(name: string, fallback: string) {
  // eslint-disable-next-line no-control-regex
  const safe = name.replace(/[\\/:*?"<>|\u0000-\u001f]/g, '_').replace(/[. ]+$/, '').trim()
  return `${safe || fallback}.md`
}

function stringField(template: Template, key: string) {
  const value = template.fields[key]
  if (value === undefined) return undefined
  if (typeof value !== 'string') throw new TemplateError(`frontmatter 字段「${key}」应为文本。`)
  return value
}

function listField(template: Template, key: string) {
  const value = template.fields[key]
  if (value === undefined) return undefined
  if (typeof value === 'string') return value ? [value] : []
  return value
}

function nameOf(template: Template, fileName: string) {
  const name = (stringField(template, 'name') ?? fileStem(fileName)).trim()
  if (name.length > MAX_NAME) throw new TemplateError(`名称不能超过 ${MAX_NAME} 字。`)
  return name
}

function checkBody(body: string, label: string) {
  if (body.length > MAX_TEXT) throw new TemplateError(`${label}不能超过 ${MAX_TEXT} 字。`)
  return body
}

const unknownFields = (template: Template, known: string[]) => {
  const extra = Object.keys(template.fields).filter(key => !known.includes(key))
  return extra.length ? [`已忽略未识别的字段：${extra.join('、')}`] : []
}

export type AgentDraft = { name: string; modelId: string; prompt: string; skillIds: string[] }
export type Imported<D> = { draft: D; notices: string[] }

/**
 * Fill an agent form from a template. Name and prompt are replaced; model and skills are replaced
 * only when the template names them, matched against what this studio has (null: could not be
 * read). Anything that cannot be matched is reported, never created.
 */
export function agentFromTemplate(text: string, fileName: string, current: AgentDraft, catalog: {
  models: AgentModel[] | null
  skills: SkillSummary[] | null
}): Imported<AgentDraft> {
  const template = parseTemplate(text)
  const draft = { ...current, name: nameOf(template, fileName), prompt: checkBody(template.body, '提示词') }
  const notices = unknownFields(template, ['name', 'model', 'skills'])

  const model = stringField(template, 'model')?.trim()
  if (model && !catalog.models) {
    notices.push(`模型列表读取失败，请手动选择模型「${model}」。`)
  } else if (model && catalog.models) {
    const byName = catalog.models.filter(item => item.name === model)
    const found = catalog.models.find(item => item.id === model) ?? (byName.length === 1 ? byName[0] : undefined)
    if (found) draft.modelId = found.id
    else notices.push(`模型「${model}」不可用，请手动选择。`)
  }

  const skills = listField(template, 'skills')?.map(item => item.trim()).filter(Boolean)
  if (skills) {
    if (!catalog.skills) {
      notices.push(`技能库读取失败，未导入技能：${skills.join('、')}`)
    } else {
      const ids: string[] = []
      const missing: string[] = []
      const ambiguous: string[] = []
      for (const name of new Set(skills)) {
        const found = catalog.skills.filter(skill => skill.name === name)
        if (found.length === 1) ids.push(found[0].id)
        else (found.length ? ambiguous : missing).push(name)
      }
      draft.skillIds = ids
      if (missing.length) notices.push(`未找到技能：${missing.join('、')}`)
      if (ambiguous.length) notices.push(`有多个同名技能，请手动勾选：${ambiguous.join('、')}`)
    }
  }
  return { draft, notices }
}

export function agentTemplate(agent: AgentDetail) {
  return formatTemplate([
    ['name', agent.name], ['model', agent.modelId], ['skills', agent.skills.map(skill => skill.name)],
  ], agent.prompt)
}

export type SkillDraft = { name: string; description: string; content: string }

export function skillFromTemplate(text: string, fileName: string, current: SkillDraft): Imported<SkillDraft> {
  const template = parseTemplate(text)
  const description = stringField(template, 'description')?.trim()
  if (description !== undefined && description.length > MAX_DESCRIPTION) {
    throw new TemplateError(`用途不能超过 ${MAX_DESCRIPTION} 字。`)
  }
  return {
    draft: {
      name: nameOf(template, fileName),
      description: description ?? current.description,
      content: checkBody(template.body, '技能内容'),
    },
    notices: unknownFields(template, ['name', 'description']),
  }
}

export function skillTemplate(skill: SkillDetail) {
  return formatTemplate([['name', skill.name], ['description', skill.description]], skill.content)
}

/** Save text as a Markdown file through the browser's download. */
export function downloadTemplate(fileName: string, text: string) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/markdown;charset=utf-8' }))
  const link = document.createElement('a')
  link.href = url
  link.download = fileName
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 0)
}
