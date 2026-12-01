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
/** A null field holds a value outside the supported subset: refused if used, ignored otherwise. */
export type Template = { fields: Record<string, Value | null>; body: string }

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

// A line break is CRLF, LF or a lone CR, and a file may mix them.
const BREAK = /\r\n|\r|\n/
const OPENING = /^---[ \t]*(?:\r\n|\r|\n|$)/
const CLOSING = /^(?:---|\.\.\.)[ \t]*(?:\r\n|\r|\n|$)/m
const ENTRY = /^([A-Za-z_][\w-]*)[ \t]*:(?:[ \t]+(.*))?$/

/**
 * Split a template into frontmatter fields and body. The body keeps its own line breaks; only one
 * line break right after the frontmatter (the blank separator line) and one at the very end of the
 * file are dropped, so whatever formatTemplate writes reads back unchanged.
 */
export function parseTemplate(text: string): Template {
  const source = text.replace(/^\uFEFF/, '')
  const opening = OPENING.exec(source)
  if (!opening) return { fields: {}, body: source.replace(/(?:\r\n|\r|\n)$/, '') }
  const rest = source.slice(opening[0].length)
  const closing = CLOSING.exec(rest)
  if (!closing) throw new TemplateError('frontmatter 缺少结尾的「---」。')
  const body = rest.slice(closing.index + closing[0].length).replace(/^(?:\r\n|\r|\n)/, '')
  return { fields: parseFields(rest.slice(0, closing.index).split(BREAK)), body: body.replace(/(?:\r\n|\r|\n)$/, '') }
}

const isBlank = (line: string) => !line.trim() || line.trimStart().startsWith('#')
const isIndented = (line: string) => /^[ \t]/.test(line)
const listItem = (line: string) => /^[ \t]*-(?:[ \t]+(.*))?$/.exec(line)

/** Every line must be a `key: value` entry or belong to one; otherwise the whole file is refused. */
function parseFields(lines: string[]) {
  const fields: Template['fields'] = {}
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
      fields[key] = null
    }
  }
  return fields
}

function parseValue(value: string, block: string[]): Value {
  if (/^[|>][+-]?$/.test(value)) return blockText(block, value.startsWith('>'))
  const content = block.filter(line => !isBlank(line))
  if (content.length) {
    if (value && !value.startsWith('#')) throw new TemplateError('value and block')
    return content.map(line => {
      const item = listItem(line)
      if (!item) throw new TemplateError('not a list')
      return scalar(item[1] ?? '')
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

const DOUBLE = /^"((?:[^"\\]|\\.)*)"[ \t]*(?:#.*)?$/
const SINGLE = /^'((?:[^']|'')*)'[ \t]*(?:#.*)?$/

/** A quoted or plain scalar; anything YAML would read as a structure or alias is refused. */
function scalar(raw: string): string {
  const value = raw.trim()
  if (value.startsWith('"')) {
    const match = DOUBLE.exec(value)
    if (match) {
      try {
        return JSON.parse(`"${match[1]}"`) as string
      } catch { /* a YAML escape JSON does not share */ }
    }
    throw new TemplateError('bad double-quoted string')
  }
  if (value.startsWith("'")) {
    const match = SINGLE.exec(value)
    if (!match) throw new TemplateError('bad single-quoted string')
    return match[1].replace(/''/g, "'")
  }
  const plain = value.replace(/(?:^|[ \t]+)#.*$/, '').trim()
  if (/^[[\]{}&*!|>%@`]/.test(plain) || /^[-?:](?:[ \t]|$)/.test(plain) || /:(?:[ \t]|$)/.test(plain)) {
    throw new TemplateError('not a plain scalar')
  }
  return plain
}

/** A `[a, "b", 'c']` list; a comment may follow the closing bracket, outside any quotes. */
function flowList(value: string): string[] {
  const items: string[] = []
  let current = ''
  let quote = ''
  let escaped = false
  let end = -1
  for (let index = 1; index < value.length && end < 0; index++) {
    const char = value[index]
    if (quote) {
      current += char
      if (escaped) escaped = false
      else if (quote === '"' && char === '\\') escaped = true
      else if (char === quote) quote = ''
    } else if (char === '"' || char === "'") {
      quote = char
      current += char
    } else if (char === ',') {
      items.push(current)
      current = ''
    } else if (char === ']') {
      end = index
    } else current += char
  }
  if (end < 0) throw new TemplateError('unclosed list')
  if (!/^(?:[ \t]+#.*)?$/.test(value.slice(end + 1))) throw new TemplateError('text after list')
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
  // The reader drops one final line break; after a lone CR, a LF would join it into one CRLF.
  lines.push('---', '', `${body}${body.endsWith('\r') ? '\r' : '\n'}`)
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

const unreadable = (key: string) => new TemplateError(`frontmatter 字段「${key}」的格式无法识别。`)

function stringField(template: Template, key: string) {
  const value = template.fields[key]
  if (value === undefined) return undefined
  if (value === null) throw unreadable(key)
  if (typeof value !== 'string') throw new TemplateError(`frontmatter 字段「${key}」应为文本。`)
  return value
}

function listField(template: Template, key: string) {
  const value = template.fields[key]
  if (value === undefined) return undefined
  if (value === null) throw unreadable(key)
  if (typeof value === 'string') return value ? [value] : []
  return value
}

/** Names and descriptions are edited in single-line inputs, which would hide their line breaks. */
function singleLine(value: string, label: string, max: number) {
  if (/[\r\n]/.test(value)) throw new TemplateError(`${label}不能包含换行。`)
  if (value.length > max) throw new TemplateError(`${label}不能超过 ${max} 字。`)
  return value
}

const nameOf = (template: Template, fileName: string) =>
  singleLine((stringField(template, 'name') ?? fileStem(fileName)).trim(), '名称', MAX_NAME)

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
  const given = stringField(template, 'description')?.trim()
  return {
    draft: {
      name: nameOf(template, fileName),
      description: given === undefined ? current.description : singleLine(given, '用途', MAX_DESCRIPTION),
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
