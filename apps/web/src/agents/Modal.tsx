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
