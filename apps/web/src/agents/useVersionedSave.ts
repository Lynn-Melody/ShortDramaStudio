import { useState } from 'react'
import { describeError, FIELD_LABELS, isConflict, rebaseDraft } from './agentModel'

/**
 * Save a form against the version it was opened at. When another save got there first (409 with a
 * newer version), the draft moves onto that version: untouched fields take the new values and the
 * user's own changes stay for another save. Any other failure keeps the draft and shows the reason.
 * Fields are read-only while a save is pending (see `busy`), so the draft passed in is still current.
 */
export function useVersionedSave<T, D extends Record<string, unknown>>({ initial, draftOf, setDraft, versionOf, readLatest, write, afterSave }: {
  initial: T | undefined
  draftOf: (value: T) => D
  setDraft: (draft: D) => void
  versionOf: (value: T) => number
  readLatest: () => Promise<T>
  write: (base: T | undefined, draft: D) => Promise<T>
  afterSave: (saved: T) => Promise<void>
}) {
  const [base, setBase] = useState(initial)
  const [message, setMessage] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const submit = async (draft: D) => {
    setBusy(true)
    setMessage(null)
    try {
      await afterSave(await write(base, draft))
    } catch (exc) {
      const latest = base && isConflict(exc) ? await readLatest().catch(() => null) : null
      if (base && latest && versionOf(latest) !== versionOf(base)) {
        const rebased = rebaseDraft(draft, draftOf(base), draftOf(latest))
        setBase(latest)
        setDraft(rebased.draft)
        const both = rebased.overlapping.map(key => FIELD_LABELS[key] ?? key).join('、')
        // The service does not say which conflict this was, so its own reason is shown too.
        setMessage(`保存未成功：${describeError(exc)}
已在别处保存了第 ${versionOf(latest)} 版，未修改的内容已更新为最新值。${both
          ? `你和对方都修改了：${both}，再次保存将采用你的内容。`
          : '你的修改仍保留，可再次保存。'}`)
      } else {
        setMessage(`保存失败：${describeError(exc)}`)
      }
    } finally {
      setBusy(false)
    }
  }
  return { submit, busy, message }
}
