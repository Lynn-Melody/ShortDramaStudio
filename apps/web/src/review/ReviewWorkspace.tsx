import './review.css'
import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { afterDecision, keys } from '../actions'
import { api, ApiError, type ReviewDecision, type ReviewDetail, type ReviewItem, type ReviewKind } from '../api'
import { ViewVisible, useReviewPollInterval } from '../hooks'
import { formatTime } from '../model'
import {
  COMMENT_MAX, conflictMessage, COST_NOTE, DECISION_LABELS, formatWait, itemLocation, type JsonNode, jsonTree, KIND_LABELS,
  needsComment, nextReviewId, orderStoryFields, PAUSED_NOTE, validateDecision,
} from './reviewModel'

export type ReviewTarget = { id: string; nonce: number }

const KINDS = Object.keys(KIND_LABELS) as ReviewKind[]

/** Stays mounted once opened, so the filters, selection, drafts and reading position survive workspace switches. */
export function ReviewWorkspace({ visible, target, onLocate }: {
  visible: boolean
  target: ReviewTarget | null
  onLocate: (projectId: string, taskId: string) => void
}) {
  const client = useQueryClient()
  const interval = useReviewPollInterval(visible)
  const [projectId, setProjectId] = useState('')
  const [kind, setKind] = useState<'' | ReviewKind>('')
  // undefined: follow the first item in the queue; a string: the chosen review; null: none chosen.
  const [selectedId, setSelectedId] = useState<string | null | undefined>(undefined)
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  // Submission messages live here, by review, so a detail view remounted by a list refresh still shows them.
  const [errors, setErrors] = useState<Record<string, string>>({})

  const filter = { projectId, kind }
  const list = useInfiniteQuery({
    queryKey: [...keys.reviewList, filter],
    queryFn: ({ pageParam }) => api.reviews({
      projectId: projectId || undefined, kind: kind || undefined, cursor: pageParam, limit: 50,
    }),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: page => page.nextCursor ?? undefined,
    refetchInterval: interval,
  })
  const projects = useQuery({ queryKey: [...keys.projects, 'review-filter'], queryFn: () => api.projects(), enabled: visible })
  const items = list.data?.pages.flatMap(page => page.results) ?? []
  const activeId = selectedId === undefined ? items[0]?.id ?? null : selectedId

  useEffect(() => {
    if (!target) return
    setProjectId('')
    setKind('')
    setSelectedId(target.id)
  }, [target])

  // A submission pins its review, so a queue refresh while it is in flight cannot swap the view away.
  const submitting = (item: ReviewDetail) => {
    setSelectedId(current => (current === undefined ? item.id : current))
    setErrors(({ [item.id]: _, ...rest }) => rest)
  }
  const decided = (item: ReviewDetail) => {
    // Move on only if the user is still looking at the review they decided; a submission pinned it, so a
    // changed filter or another choice in the meantime is left alone.
    setSelectedId(current => (current === item.id ? nextReviewId(items, item.id) ?? undefined : current))
    setDrafts(({ [item.id]: _, ...rest }) => rest)
    return afterDecision(client, item.projectId)
  }
  // Someone else decided first: the review stays on screen with its conflict and saved decision until the user moves on.
  const failed = (item: ReviewDetail, message: string, conflict: boolean) => {
    setErrors(current => ({ ...current, [item.id]: message }))
    return conflict ? afterDecision(client, item.projectId) : Promise.resolve()
  }
  const projectOptions = (projects.data?.results ?? []).filter(item => item.reviewPendingCount > 0 || item.id === projectId)

  return (
    <main className="review-workspace" hidden={!visible}>
      <aside className="review-queue pane" aria-label="待审列表">
        <div className="review-pane-heading">
          <h2>待审核</h2>
          <span className="review-subtle">{items.length ? `${items.length}${list.hasNextPage ? '+' : ''} 项` : ''}</span>
        </div>
        <div className="review-filters">
          <label>
            <span>项目</span>
            <select value={projectId} onChange={event => { setProjectId(event.target.value); setSelectedId(undefined) }}>
              <option value="">全部项目</option>
              {projectOptions.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
            </select>
          </label>
          <label>
            <span>类型</span>
            <select value={kind} onChange={event => { setKind(event.target.value as '' | ReviewKind); setSelectedId(undefined) }}>
              <option value="">全部类型</option>
              {KINDS.map(value => <option key={value} value={value}>{KIND_LABELS[value]}</option>)}
            </select>
          </label>
        </div>
        <div className="review-list">
          {list.isError && <p role="alert" className="error">待审列表加载失败：{(list.error as Error).message}</p>}
          {list.isSuccess && !items.length && <p className="empty">暂无待审核</p>}
          {items.map(item => (
            <ReviewRow key={item.id} item={item} selected={item.id === activeId} onSelect={() => setSelectedId(item.id)} />
          ))}
          {list.hasNextPage && (
            <button type="button" className="more" disabled={list.isFetchingNextPage} onClick={() => list.fetchNextPage()}>加载更多</button>
          )}
        </div>
      </aside>
      <ViewVisible.Provider value={visible}>
        <ReviewDetailView
          key={activeId ?? 'none'}
          reviewId={activeId}
          visible={visible}
          draft={activeId ? drafts[activeId] ?? '' : ''}
          onDraft={text => activeId && setDrafts(current => ({ ...current, [activeId]: text }))}
          error={activeId ? errors[activeId] ?? null : null}
          onError={message => activeId && setErrors(current => {
            const { [activeId]: _, ...rest } = current
            return message ? { ...rest, [activeId]: message } : rest
          })}
          onSubmitting={submitting}
          onDecided={decided}
          onFailed={failed}
          onLocate={onLocate}
          empty={list.isSuccess && !items.length}
        />
      </ViewVisible.Provider>
    </main>
  )
}

function ReviewRow({ item, selected, onSelect }: { item: ReviewItem; selected: boolean; onSelect: () => void }) {
  const place = itemLocation(item)
  return (
    <button type="button" className={`review-row${item.overdue ? ' overdue' : ''}`} aria-pressed={selected} onClick={onSelect}>
      <span className="review-row-title">{item.title}</span>
      <span className="review-subtle">{item.projectName}{place ? ` · ${place}` : ''}</span>
      <span className="review-row-meta">
        <span className="review-kind">{KIND_LABELS[item.kind]}</span>
        <span className="review-subtle">第 {item.round} 轮</span>
        <span className={item.overdue ? 'review-wait overdue' : 'review-wait'}>
          {item.overdue ? '超时 · ' : ''}已等 {formatWait(item.createdAt, Date.now())}
        </span>
      </span>
    </button>
  )
}

function ReviewDetailView({
  reviewId, visible, draft, onDraft, error, onError, onSubmitting, onDecided, onFailed, onLocate, empty,
}: {
  reviewId: string | null
  visible: boolean
  draft: string
  onDraft: (text: string) => void
  error: string | null
  onError: (message: string | null) => void
  onSubmitting: (review: ReviewDetail) => void
  onDecided: (review: ReviewDetail) => Promise<void>
  onFailed: (review: ReviewDetail, message: string, conflict: boolean) => Promise<void>
  onLocate: (projectId: string, taskId: string) => void
  empty: boolean
}) {
  const detail = useQuery({
    queryKey: keys.reviewDetail(reviewId ?? ''),
    queryFn: () => api.review(reviewId!),
    enabled: reviewId !== null,
    // The image URL is temporary: read the review again shortly before it expires.
    refetchInterval: query => {
      const expires = query.state.data?.image?.expiresAt
      if (!expires || !visible) return false
      return Math.max(5000, Date.parse(expires) - Date.now() - 30000)
    },
  })
  const review = detail.data
  if (!reviewId) {
    return (
      <>
        <section className="review-content pane" aria-label="审核内容">
          <p className="empty review-empty">{empty ? '暂无待审核' : '选择左侧的待审事项'}</p>
        </section>
        <section className="review-decision pane" aria-label="审核结论" />
      </>
    )
  }
  if (!review) {
    return (
      <>
        <section className="review-content pane" aria-label="审核内容">
          {detail.isError
            ? <p role="alert" className="error review-empty">审核详情加载失败：{(detail.error as Error).message}</p>
            : <p className="empty review-empty">正在读取审核内容</p>}
        </section>
        <section className="review-decision pane" aria-label="审核结论" />
      </>
    )
  }
  return (
    <>
      <ReviewContent review={review} />
      <DecisionPanel review={review} draft={draft} onDraft={onDraft} error={error} onError={onError}
        onSubmitting={onSubmitting} onDecided={onDecided} onFailed={onFailed} onLocate={onLocate} />
    </>
  )
}

function ReviewContent({ review }: { review: ReviewDetail }) {
  const place = itemLocation(review)
  const aiHeading = review.kind === 'image_review_override' ? 'AI 审核问题' : 'AI 审核意见'
  return (
    <section className="review-content pane" aria-label="审核内容">
      <header className="review-content-heading">
        <div className="review-kicker">{KIND_LABELS[review.kind]} · 第 {review.round} 轮</div>
        <h1>{review.title}</h1>
        <div className="review-subtle">
          {review.projectName}{place ? ` · ${place}` : ''} · 提交于 {formatTime(review.createdAt)}
          {review.overdue && <span className="review-wait overdue"> · 已超时</span>}
        </div>
      </header>
      <div className="review-body">
        {review.previousComment && (
          <Section title="上一轮意见"><p className="review-quote">{review.previousComment}</p></Section>
        )}
        {review.story !== null && review.story !== undefined && (
          <Section title="故事稿"><JsonView node={jsonTree(review.story)} story /></Section>
        )}
        {review.image && (
          <Section title={review.kind === 'character_front' ? '候选正面图' : '候选图'}>
            <a href={review.image.url} target="_blank" rel="noreferrer" className="review-image-link">
              <img className="review-image" src={review.image.url} alt={`${review.title}候选图`} />
            </a>
          </Section>
        )}
        {review.prompt && <Section title="提示词"><p className="review-prompt">{review.prompt}</p></Section>}
        {review.checks.length > 0 && (
          <Section title="验收项">
            <ul className="review-checks">{review.checks.map((check, index) => <li key={index}>{check}</li>)}</ul>
          </Section>
        )}
        {review.aiReview !== null && review.aiReview !== undefined && (
          <Section title={aiHeading}><JsonView node={jsonTree(review.aiReview)} /></Section>
        )}
        {review.history.length > 0 && (
          <Section title="返工记录">
            <ol className="review-history">
              {review.history.map((entry, index) => <li key={index}><JsonView node={jsonTree(entry)} /></li>)}
            </ol>
          </Section>
        )}
      </div>
    </section>
  )
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return <section className="review-section"><h2>{title}</h2>{children}</section>
}

/** Free-form JSON as nested labelled blocks. */
function JsonView({ node, story = false }: { node: JsonNode; story?: boolean }) {
  if (node.kind === 'text') return <p className="json-text">{node.text}</p>
  if (node.kind === 'list') {
    if (!node.items.length) return <p className="json-text">—</p>
    return <ul className="json-list">{node.items.map((item, index) => <li key={index}><JsonView node={item} /></li>)}</ul>
  }
  const fields = story ? orderStoryFields(node.fields) : node.fields
  return (
    <dl className="json-fields">
      {fields.map(field => (
        <div key={field.key} className={`json-field ${field.value.kind === 'text' ? 'inline' : 'block'}`}>
          <dt>{field.label}</dt>
          <dd><JsonView node={field.value} /></dd>
        </div>
      ))}
    </dl>
  )
}

const DECISION_ORDER: ReviewDecision[] = ['approve', 'force_adopt', 'revise', 'redo', 'keep_blocked']

function DecisionPanel({ review, draft, onDraft, error, onError, onSubmitting, onDecided, onFailed, onLocate }: {
  review: ReviewDetail
  draft: string
  onDraft: (text: string) => void
  error: string | null
  onError: (message: string | null) => void
  onSubmitting: (review: ReviewDetail) => void
  onDecided: (review: ReviewDetail) => Promise<void>
  onFailed: (review: ReviewDetail, message: string, conflict: boolean) => Promise<void>
  onLocate: (projectId: string, taskId: string) => void
}) {
  const [busy, setBusy] = useState(false)
  const open = review.state === 'pending'
  const allowed = DECISION_ORDER.filter(decision => review.allowedDecisions.includes(decision))
  const length = draft.trim().length

  const submit = async (decision: ReviewDecision) => {
    const problem = validateDecision(decision, draft)
    if (problem) {
      onError(problem)
      return
    }
    setBusy(true)
    onSubmitting(review)
    try {
      await api.decide(review.id, decision, draft.trim())
      await onDecided(review)
    } catch (exc) {
      if (exc instanceof ApiError) {
        const field = exc.fields.comment?.[0] ?? exc.fields.decision?.[0]
        const conflict = exc.code === 'review_decided' || exc.code === 'review_stale'
        await onFailed(review, conflictMessage(exc.code) ?? field ?? `提交失败：${exc.message}`, conflict)
      } else {
        await onFailed(review, `提交失败：${(exc as Error).message}`, false)
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="review-decision pane" aria-label="审核结论">
      <div className="review-pane-heading"><h2>审核结论</h2></div>
      <div className="review-decision-body">
        {review.projectPaused && open && <p className="review-notice" role="status">{PAUSED_NOTE}</p>}
        {!open && <FinishedNotice review={review} />}
        {open && (
          <>
            <label htmlFor="review-comment">意见{allowed.some(needsComment) ? '（定向退回、退回重做必填）' : '（选填）'}</label>
            <textarea id="review-comment" rows={6} value={draft} maxLength={COMMENT_MAX + 200}
              aria-invalid={length > COMMENT_MAX} aria-describedby="review-comment-count"
              onChange={event => { onDraft(event.target.value); onError(null) }}
              placeholder="写明需要修改的地方，退回时会交给执行者" />
            <div id="review-comment-count" className={`review-count${length > COMMENT_MAX ? ' over' : ''}`}>{length}/{COMMENT_MAX}</div>
            <div className="review-actions" role="group" aria-label="选择结论">
              {allowed.map(decision => (
                <div className="review-action" key={decision}>
                  <button type="button" className={decision === 'approve' ? 'primary' : undefined} disabled={busy}
                    onClick={() => submit(decision)}>{DECISION_LABELS[decision]}</button>
                  {review.costlyDecisions.includes(decision) && <span className="review-cost">{COST_NOTE}</span>}
                </div>
              ))}
            </div>
          </>
        )}
        {error && <p role="alert" className="error review-error">{error}</p>}
        <button type="button" className="review-locate" onClick={() => onLocate(review.projectId, review.taskId)}>在项目中定位</button>
      </div>
    </section>
  )
}

function FinishedNotice({ review }: { review: ReviewDetail }) {
  const done = review.state === 'decided'
  return (
    <div className="review-notice" role="status">
      <strong>{done ? '这项审核已有结论' : '这项审核已不再等待'}</strong>
      {done && review.decision && <p>结论：{DECISION_LABELS[review.decision]}</p>}
      {done && review.comment && <p className="review-quote">{review.comment}</p>}
      {!done && <p>稿件或候选已更新，或任务已不在等待审核。</p>}
    </div>
  )
}
