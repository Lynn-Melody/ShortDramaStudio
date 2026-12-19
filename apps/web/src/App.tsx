import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ReactFlowProvider } from '@xyflow/react'
import { type FormEvent, useEffect, useRef, useState } from 'react'
import { afterLogout, afterSwitch } from './actions'
import { AgentWorkspace } from './agents/AgentWorkspace'
import { AssetLibrary } from './AssetLibrary'
import { api, ApiError, type HumanReviewSettings, type ProjectDetail, type ProjectSummary, rememberCsrf, type Session } from './api'
import { usePollInterval, ViewVisible } from './hooks'
import { percent, PROJECT_STATUS, projectControl, projectNotes, storedTheme, type Theme, THEME_KEY } from './model'
import { type LocateRequest, TaskTree } from './TaskTree'
import { useReviewSummary } from './review/queries'
import { badgeText, badgeTone } from './review/reviewModel'
import { type ReviewTarget, ReviewWorkspace } from './review/ReviewWorkspace'

export function App() {
  const client = useQueryClient()
  const session = useQuery({ queryKey: ['session'], queryFn: api.session, retry: false })
  const [theme, setTheme] = useState<Theme>(() => storedTheme(globalThis.localStorage))
  const [view, setView] = useState<View>('projects')

  useEffect(() => {
    document.documentElement.dataset.theme = theme
    try {
      localStorage.setItem(THEME_KEY, theme)
    } catch {
      // Private browsing may refuse storage; the theme still applies for this page.
    }
  }, [theme])
  useEffect(() => {
    if (session.data) rememberCsrf(session.data)
  }, [session.data])

  const signedIn = (next: Session) => {
    rememberCsrf(next)
    client.setQueryData(['session'], next)
  }

  return (
    <>
      <header className="masthead">
        <div className="brand">
          <span className="brand-icon" aria-hidden="true">▥</span>
          <strong>片场</strong>
          <span className="brand-note">AI 短剧工作室</span>
        </div>
        {session.data?.authenticated && (
          <nav className="studio-nav" aria-label="工作区">
            <button type="button" aria-pressed={view === 'projects'} onClick={() => setView('projects')}>项目</button>
            <button type="button" aria-pressed={view === 'agents'} onClick={() => setView('agents')}>Agent 管理</button>
            <ReviewNavButton view={view} onSelect={() => setView('reviews')} />
          </nav>
        )}
        <div className="header-actions">
          {session.data?.authenticated && <span className="workspace"><span className="signal" />{session.data.username}</span>}
          <button type="button" aria-label={theme === 'dark' ? '切换明亮主题' : '切换深色主题'}
            onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')}>
            {theme === 'dark' ? '☀ 明亮' : '☾ 深色'}
          </button>
          {session.data?.authenticated && (
            <button type="button" onClick={async () => {
              await api.logout()
              // The old token is rotated by sign-out; the next unsafe request reads a fresh one.
              rememberCsrf({ authenticated: false, username: null, csrfToken: '' })
              const anonymous = await api.session().catch(() => null)
              if (anonymous) rememberCsrf(anonymous)
              await afterLogout(client, anonymous)
              setView('projects')
            }}>退出</button>
          )}
        </div>
      </header>
      {session.isPending && <p className="splash" role="status">正在连接 API</p>}
      {session.isError && <p className="splash" role="alert">API 暂不可用</p>}
      {session.data && !session.data.authenticated && <Login onSignedIn={signedIn} />}
      {session.data?.authenticated && <Workspaces view={view} setView={setView} />}
    </>
  )
}

type View = 'projects' | 'agents' | 'reviews'

/** The review count is polled for the badge whichever workspace is open; overdue reviews get a highlighted style. */
function ReviewNavButton({ view, onSelect }: { view: View; onSelect: () => void }) {
  const summary = useReviewSummary().data
  const tone = badgeTone(summary)
  const label = tone === 'none' ? '审核'
    : `审核，${summary!.pendingCount} 项待审${tone === 'overdue' ? `，${summary!.overdueCount} 项已超时` : ''}`
  return (
    <button type="button" aria-pressed={view === 'reviews'} aria-label={label} onClick={onSelect}>
      审核
      {tone !== 'none' && <span className={`nav-badge ${tone}`} aria-hidden="true">{badgeText(summary!.pendingCount)}</span>}
    </button>
  )
}

/** All workspaces stay mounted once opened so each keeps its selections and place; hidden ones stop polling. */
function Workspaces({ view, setView }: { view: View; setView: (view: View) => void }) {
  const [agentsOpened, setAgentsOpened] = useState(view === 'agents')
  const [reviewsOpened, setReviewsOpened] = useState(view === 'reviews')
  const [locate, setLocate] = useState<LocateRequest | null>(null)
  const [reviewTarget, setReviewTarget] = useState<ReviewTarget | null>(null)
  const nonce = useRef(0)
  useEffect(() => {
    if (view === 'agents') setAgentsOpened(true)
    if (view === 'reviews') setReviewsOpened(true)
  }, [view])
  return (
    <>
      <ViewVisible.Provider value={view === 'projects'}>
        <Workbench hidden={view !== 'projects'} locate={locate}
          onLocated={done => setLocate(current => (current?.nonce === done ? null : current))}
          onOpenReview={id => {
            setReviewTarget({ id, nonce: ++nonce.current })
            setView('reviews')
          }} />
      </ViewVisible.Provider>
      {(agentsOpened || view === 'agents') && <AgentWorkspace visible={view === 'agents'} />}
      {(reviewsOpened || view === 'reviews') && (
        <ReviewWorkspace visible={view === 'reviews'} target={reviewTarget} onLocate={(projectId, taskId) => {
          setLocate({ projectId, taskId, nonce: ++nonce.current })
          setView('projects')
        }} />
      )}
    </>
  )
}

function Login({ onSignedIn }: { onSignedIn: (session: Session) => void }) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const login = useMutation({ mutationFn: () => api.login(username, password), onSuccess: onSignedIn })
  return (
    <main className="login">
      <form className="pane" onSubmit={event => {
        event.preventDefault()
        login.mutate()
      }}>
        <h1>登录工作台</h1>
        <label htmlFor="username">账号</label>
        <input id="username" autoComplete="username" value={username} onChange={event => setUsername(event.target.value)} required />
        <label htmlFor="password">密码</label>
        <input id="password" type="password" autoComplete="current-password" value={password}
          onChange={event => setPassword(event.target.value)} required />
        {login.isError && <p role="alert" className="error">{(login.error as Error).message === 'Invalid username or password.'
          ? '账号或密码错误' : `登录失败：${(login.error as Error).message}`}</p>}
        <button type="submit" className="primary" disabled={login.isPending}>登录</button>
      </form>
    </main>
  )
}

function Workbench({ hidden, locate, onLocated, onOpenReview }: {
  hidden: boolean
  locate: LocateRequest | null
  onLocated: (nonce: number) => void
  onOpenReview: (reviewId: string) => void
}) {
  const client = useQueryClient()
  const interval = usePollInterval()
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [output, setOutput] = useState<{ id: string; name: string } | null>(null)
  const [creating, setCreating] = useState(false)
  const projects = useInfiniteQuery({
    queryKey: ['projects'],
    queryFn: ({ pageParam }) => api.projects(pageParam),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: page => page.nextCursor ?? undefined,
    refetchInterval: interval,
  })
  const list = projects.data?.pages.flatMap(page => page.results) ?? []
  const activeId = selectedId ?? list[0]?.id ?? null
  const project = useQuery({
    queryKey: ['project', activeId],
    queryFn: () => api.project(activeId!),
    enabled: activeId !== null,
    refetchInterval: interval,
  })

  // A locate request from the review workspace selects its project; the task tree then opens the task's subtree.
  useEffect(() => {
    if (!locate) return
    setSelectedId(locate.projectId)
    setOutput(null)
  }, [locate])

  const select = (id: string) => {
    setSelectedId(id)
    setOutput(null)
  }
  const created = async (detail: ProjectDetail) => {
    client.setQueryData(['project', detail.id], detail)
    await client.invalidateQueries({ queryKey: ['projects'] })
    select(detail.id)
  }

  return (
    <main className="layout" hidden={hidden}>
      <aside className="projects pane" aria-label="项目">
        <div className="pane-heading">
          <h2>项目列表</h2>
          <button type="button" className="new-button" onClick={() => setCreating(true)}>＋ 新建</button>
        </div>
        <div className="project-list">
          {projects.isError && <p role="alert" className="error">项目加载失败：{(projects.error as Error).message}</p>}
          {projects.isSuccess && !list.length && <p className="empty">还没有项目，点击「＋ 新建」输入 Idea。</p>}
          {list.map(item => <ProjectItem key={item.id} project={item} selected={item.id === activeId} onSelect={select} />)}
          {projects.hasNextPage && (
            <button type="button" className="more" onClick={() => projects.fetchNextPage()}>加载更多</button>
          )}
        </div>
      </aside>
      {project.data ? (
        <>
          <section className="production" aria-label="项目制作">
            <ProjectHeader project={project.data} />
            <ReactFlowProvider key={project.data.id}>
              <TaskTree project={project.data} onShowOutputs={setOutput} locate={locate} onLocated={onLocated}
                onOpenReview={onOpenReview} />
            </ReactFlowProvider>
          </section>
          <AssetLibrary key={project.data.id} project={project.data} output={output}
            onCloseOutput={() => setOutput(null)} />
        </>
      ) : (
        <section className="production placeholder pane">
          {project.isError ? <p role="alert">项目加载失败：{(project.error as Error).message}</p>
            : <p className="empty">{activeId ? '正在读取项目' : '创建项目后在这里查看制作进度'}</p>}
        </section>
      )}
      <CreateDialog open={creating} onClose={() => setCreating(false)} onCreated={created} />
    </main>
  )
}

function ProjectItem({ project, selected, onSelect }: {
  project: ProjectSummary
  selected: boolean
  onSelect: (id: string) => void
}) {
  const status = PROJECT_STATUS[project.status]
  return (
    <button type="button" className="project-item" aria-pressed={selected} onClick={() => onSelect(project.id)}>
      <span className="project-name">{project.name}</span>
      <span className="project-meta">
        <span className={`state ${status.tone.replace('_', '-')}`}>{status.label}</span>
        {project.reviewPendingCount > 0 && <span className="review-count-chip">待审 {project.reviewPendingCount}</span>}
        <span>{percent(project.progress)}%</span>
      </span>
    </button>
  )
}

const humanReviewOptions = [
  { key: 'seriesStory', label: '全剧故事定稿', description: '故事通过 AI 审核后，等待人工确认再定稿。' },
  { key: 'characterFront', label: '人物正面基准', description: '人工确认人物正面基准图后，再制作侧面和背面。' },
  { key: 'aiReviewOverride', label: 'AI 成图审核阻塞裁决', description: '成图被 AI 审核阻塞时，由人工决定是否采用或返工。' },
] as const satisfies readonly { key: keyof HumanReviewSettings; label: string; description: string }[]

function ProjectHeader({ project }: { project: ProjectDetail }) {
  const client = useQueryClient()
  const control = projectControl(project)
  const status = PROJECT_STATUS[project.status]
  const toggle = useMutation({
    mutationFn: () => (control!.action === 'pause' ? api.pause(project.id) : api.resume(project.id)),
    onSuccess: summary => afterSwitch(client, summary),
  })
  const notes = projectNotes(project)
  const value = percent(project.progress)
  return (
    <div className="project-header pane">
      <div>
        <div className="project-kicker">项目概览</div>
        <h1>{project.name}</h1>
      </div>
      <div className="project-actions">
        <span className={`state ${status.tone.replace('_', '-')}`} role="status" aria-label={`项目状态：${status.label}`}>
          {status.label}
        </span>
        {control && (
          <button type="button" disabled={toggle.isPending} onClick={() => toggle.mutate()}>{control.label}</button>
        )}
      </div>
      <div className="progress-label"><span>制作进度</span><strong>{value}%</strong></div>
      <progress max={100} value={value} aria-label="制作进度" />
      {notes.length > 0 && <div className="project-summary">{notes.join(' · ')}</div>}
      <details className="project-summary project-review-settings" key={project.id}>
        <summary>人工审核设置</summary>
        <dl>
          {humanReviewOptions.map(({ key, label }) => (
            <div key={key}>
              <dt>{label}</dt>
              <dd>{project.humanReview[key] ? '开启' : '关闭'}</dd>
            </div>
          ))}
        </dl>
      </details>
      {toggle.isError && <p role="alert" className="error project-summary">操作失败：{(toggle.error as Error).message}</p>}
    </div>
  )
}

function CreateDialog({ open, onClose, onCreated }: {
  open: boolean
  onClose: () => void
  onCreated: (project: ProjectDetail) => Promise<void>
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [idea, setIdea] = useState('')
  const [reviewDraft, setReviewDraft] = useState<HumanReviewSettings | null>(null)
  // A stable client UUID makes a resubmitted creation replay instead of duplicating the project.
  const [projectId, setProjectId] = useState(() => crypto.randomUUID())
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const defaults = useQuery({
    queryKey: ['project-defaults'],
    queryFn: api.projectDefaults,
    enabled: open && reviewDraft === null,
    retry: false,
    refetchOnWindowFocus: false,
  })
  const humanReview = reviewDraft ?? (defaults.isSuccess && !defaults.isFetching ? defaults.data.humanReview : null)

  useEffect(() => {
    const element = dialog.current
    if (!element) return
    if (open && !element.open) element.showModal()
    if (!open && element.open) element.close()
  }, [open])

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    if (busy || !idea.trim() || !humanReview) return
    setBusy(true)
    setError(null)
    setReviewDraft(humanReview)
    try {
      const project = await api.createProject(idea, projectId, humanReview)
      setIdea('')
      setProjectId(crypto.randomUUID())
      setReviewDraft(null)
      onClose()
      await onCreated(project)
    } catch (exc) {
      setError(exc instanceof ApiError && exc.fields.idea ? `Idea 无效：${exc.fields.idea.join('；')}` : `创建失败：${(exc as Error).message}`)
    } finally {
      setBusy(false)
    }
  }

  const updateReview = (next: HumanReviewSettings) => {
    if (!humanReview || humanReviewOptions.every(({ key }) => humanReview[key] === next[key])) return
    setReviewDraft(next)
    setProjectId(crypto.randomUUID())
    setError(null)
  }

  return (
    <dialog ref={dialog} className="create-dialog" aria-labelledby="create-title" onClose={onClose}>
      <form onSubmit={submit}>
        <div className="dialog-heading">
          <h2 id="create-title">创建项目</h2>
          <button type="button" aria-label="关闭" onClick={onClose}>×</button>
        </div>
        <label htmlFor="idea">短剧 Idea</label>
        <textarea id="idea" rows={5} required disabled={busy} value={idea} onChange={event => {
          setIdea(event.target.value)
          setProjectId(crypto.randomUUID())
        }} placeholder="例如：一名失业配音员发现，自己能听见角色没说出口的台词。" />
        <fieldset className="create-review-settings" disabled={busy} aria-describedby="create-review-note">
          <legend>人工审核设置</legend>
          <p id="create-review-note">项目创建后，审核设置固定。</p>
          {humanReview ? (
            <>
              <div className="create-review-actions">
                <button type="button" onClick={() => updateReview({
                  seriesStory: true, characterFront: true, aiReviewOverride: true,
                })}>全选</button>
                <button type="button" onClick={() => updateReview({
                  seriesStory: false, characterFront: false, aiReviewOverride: false,
                })}>清空</button>
              </div>
              {humanReviewOptions.map(({ key, label, description }) => (
                <div className="create-review-option" key={key}>
                  <input type="checkbox" id={`create-review-${key}`} aria-describedby={`create-review-${key}-note`}
                    checked={humanReview[key]} onChange={event => updateReview({ ...humanReview, [key]: event.target.checked })} />
                  <label htmlFor={`create-review-${key}`}>{label}</label>
                  <p id={`create-review-${key}-note`}>{description}</p>
                </div>
              ))}
            </>
          ) : defaults.isError && !defaults.isFetching ? (
            <>
              <p role="alert" className="error">无法读取人工审核默认设置：{defaults.error.message}</p>
              <button type="button" onClick={() => defaults.refetch()}>重试</button>
            </>
          ) : <p role="status">正在读取人工审核默认设置</p>}
        </fieldset>
        {error && <p role="alert" className="error">{error}</p>}
        <div className="dialog-actions">
          <button type="submit" className="primary" disabled={busy || !idea.trim() || !humanReview}>创建项目</button>
        </div>
      </form>
    </dialog>
  )
}
