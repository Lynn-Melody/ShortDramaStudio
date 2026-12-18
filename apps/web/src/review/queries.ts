import { useQuery } from '@tanstack/react-query'
import { keys } from '../actions'
import { api } from '../api'
import { useReviewPollInterval } from '../hooks'

/** The topbar badge: polled every 30 s while the page is visible, whichever workspace is open. */
export function useReviewSummary() {
  const interval = useReviewPollInterval()
  return useQuery({ queryKey: keys.reviewSummary, queryFn: api.reviewSummary, refetchInterval: interval })
}
