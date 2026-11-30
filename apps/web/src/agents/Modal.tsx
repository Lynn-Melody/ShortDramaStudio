import { type ReactNode, useEffect, useId, useRef } from 'react'

/** A modal dialog whose content mounts only while open, so each opening starts from fresh state. */
export function Modal({ open, title, onClose, children }: {
  open: boolean
  title: string
  onClose: () => void
  children: ReactNode
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const titleId = useId()
  useEffect(() => {
    const element = dialog.current
    if (!element) return
    if (open && !element.open) element.showModal()
    if (!open && element.open) element.close()
  }, [open])
  return (
    <dialog ref={dialog} className="studio-dialog" aria-labelledby={titleId} onClose={onClose}>
      <div className="dialog-heading">
        <h2 id={titleId}>{title}</h2>
        <button type="button" aria-label="关闭" onClick={onClose}>×</button>
      </div>
      {open && children}
    </dialog>
  )
}

/** A confirmation inside a Modal; the error from a failed attempt stays visible for another try. */
export function Confirm({ message, confirmLabel, busy, error, onConfirm, onCancel }: {
  message: string
  confirmLabel: string
  busy?: boolean
  error?: string | null
  onConfirm?: () => void
  onCancel: () => void
}) {
  return (
    <form method="dialog" onSubmit={event => {
      event.preventDefault()
      if (onConfirm) onConfirm()
      else onCancel()
    }}>
      <p className="confirm-copy">{message}</p>
      {error && <p role="alert" className="error">{error}</p>}
      <div className="agent-actions">
        {onConfirm && <button type="button" onClick={onCancel}>取消</button>}
        <button type="submit" className={onConfirm ? 'primary danger-confirm' : 'primary'} disabled={busy}>{confirmLabel}</button>
      </div>
    </form>
  )
}
