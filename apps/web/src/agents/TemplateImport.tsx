import { useRef, useState } from 'react'
import { describeError } from './agentModel'
import { readTemplateFile, TemplateError } from './mdTemplate'

type Outcome = { fileName: string; notices: string[] } | { error: string }

/**
 * Pick a `.md` template to fill in a new-item form. `apply` reads the text into the form and returns
 * what the user should check; if it throws, the form is left as it was. `onBusyChange` lets the form
 * lock its fields and saving until the import has been applied.
 */
export function TemplateImport({ disabled, apply, onBusyChange }: {
  disabled?: boolean
  apply: (text: string, fileName: string) => Promise<string[]>
  onBusyChange: (busy: boolean) => void
}) {
  const input = useRef<HTMLInputElement>(null)
  const [busy, setBusy] = useState(false)
  const [outcome, setOutcome] = useState<Outcome | null>(null)

  const choose = async (file: File) => {
    setBusy(true)
    onBusyChange(true)
    setOutcome(null)
    try {
      const notices = await apply(await readTemplateFile(file), file.name)
      setOutcome({ fileName: file.name, notices })
    } catch (error) {
      setOutcome({ error: error instanceof TemplateError ? error.message : describeError(error) })
    } finally {
      setBusy(false)
      onBusyChange(false)
    }
  }

  const imported = outcome && 'fileName' in outcome ? outcome : null
  return (
    <div className="template-import">
      <div className="template-import-row">
        <button type="button" disabled={disabled || busy} onClick={() => input.current?.click()}>
          {busy ? '正在导入' : '从 .md 导入'}
        </button>
        <span className="hint">导入会覆盖名称和正文，保存前可修改。</span>
      </div>
      <input ref={input} type="file" accept=".md,.markdown,text/markdown" hidden aria-label="选择模板文件"
        onChange={event => {
          const file = event.target.files?.[0]
          event.target.value = ''
          if (file) void choose(file)
        }} />
      {outcome && 'error' in outcome && <p role="alert" className="error">导入失败：{outcome.error}</p>}
      {/* Mounted before any result, so screen readers announce the result and its notices together. */}
      <div role="status" className="template-notices">
        {imported && <p>已导入「{imported.fileName}」{imported.notices.length ? '，请检查：' : '。'}</p>}
        {imported && imported.notices.length > 0 && <ul>{imported.notices.map(notice => <li key={notice}>{notice}</li>)}</ul>}
      </div>
    </div>
  )
}
