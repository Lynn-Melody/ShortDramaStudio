import { createContext, useContext, useEffect, useState } from 'react'

/** The polling interval while the tab is visible; hidden tabs pause polling. */
export const POLL_MS = 2000

export function useDocumentVisible() {
  const [visible, setVisible] = useState(() => typeof document === 'undefined' || !document.hidden)
  useEffect(() => {
    const update = () => setVisible(!document.hidden)
    document.addEventListener('visibilitychange', update)
    return () => document.removeEventListener('visibilitychange', update)
  }, [])
  return visible
}

/** False inside a workspace that is kept mounted but hidden, so its queries stop polling. */
export const ViewVisible = createContext(true)

export function usePollInterval() {
  const view = useContext(ViewVisible)
  return useDocumentVisible() && view ? POLL_MS : false
}

export function useReducedMotion() {
  const [reduced, setReduced] = useState(() =>
    typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches)
  useEffect(() => {
    const query = window.matchMedia?.('(prefers-reduced-motion: reduce)')
    if (!query) return
    const update = () => setReduced(query.matches)
    query.addEventListener('change', update)
    return () => query.removeEventListener('change', update)
  }, [])
  return reduced
}

/** The review badge and queue are checked every 30 s while the page is visible, whichever workspace is open. */
export const REVIEW_POLL_MS = 30000

export function useReviewPollInterval(workspaceVisible = true) {
  return useDocumentVisible() && workspaceVisible ? REVIEW_POLL_MS : false
}
