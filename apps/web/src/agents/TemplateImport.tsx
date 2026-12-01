import { useRef, useState } from 'react'
import { describeError } from './agentModel'
import { readTemplateFile, TemplateError } from './mdTemplate'

type Outcome = { fileName: string; notices: string[] } | { error: string }

/**
 * Pick a `.md` template to fill in a new-item form. `apply` reads the text into the form and returns
 * what the user should check; if it throws, the form is left as it was.
 */
export function TemplateImport({ disabled, apply }: {
  disabled?: boolean
  apply: (text: string, fileName: string) => Promise<string[]>
}) {
  const input = useRef<HTMLInputElement>(null)
  const [busy, setBusy] = useState(false)
  const [outcome, setOutcome] = useState<Outcome | null>(null)

  const choose = async (file: File) => {
    setBusy(true)
    setOutcome(null)
    try {
      const notices = await apply(await readTemplateFile(file), file.name)
      setOutcome({ fileName: file.name, notices })
    } catch (error) {
      setOutcome({ error: error instanceof TemplateError ? error.message : describeError(error) })
    } finally {
      setBusy(false)
    }
  }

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
      {outcome && 'fileName' in outcome && (
        <div role="status" className="template-notices">
          <p>已导入「{outcome.fileName}」{outcome.notices.length ? '，请检查：' : '。'}</p>
          {outcome.notices.length > 0 && <ul>{outcome.notices.map(notice => <li key={notice}>{notice}</li>)}</ul>}
        </div>
      )}
    </div>
  )
}
