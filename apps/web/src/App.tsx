import { LazyMotion, MotionConfig, domMax } from 'motion/react'
import {
  Suspense,
  startTransition,
  lazy,
  type RefObject,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from 'react'
import { Link, NavLink, Navigate, Route, Routes, useLocation, useNavigate, useParams } from 'react-router-dom'
import { BrandMark, TelegramPlaneMark } from './components/BrandMarks'
import { DataDeletionPanel } from './components/DataDeletionPanel'
import { Icon, type IconName } from './components/Icon'
import { InvitationEntry } from './components/InvitationEntry'
import { ResourceEmpty, ResourceLoading } from './components/ResourceState'
import { UnsavedChangesProvider } from './components/UnsavedChangesProvider'
import { WorkspaceCodeEntry } from './components/WorkspaceCodeEntry'
import { XDeveloperGuide } from './components/XDeveloperGuide'
import { Disclosure } from './components/ui/Disclosure'
import { GroupedList } from './components/ui/GroupedList'
import { consumeAlertLogin, parseAlertLink, rememberAlertLogin } from './lib/alertLink'
import {
  ApiError,
  fetchCurrentSession,
  fetchLoginMethods,
  fetchSystemStatus,
  loginWithDemo,
  loginWithTelegramMiniApp,
  logout,
  startTelegramBrowserLogin,
  type AuthSession,
  type AuthWorkspace,
  type SystemStatus,
  type WorkspaceRole,
  type WorkspaceSettings,
} from './lib/api'
import { startFrontendMetrics } from './lib/metricsFrontend'
import { hasMiniAppContext, loadTelegramSdk } from './lib/telegramSdk'
import { useConfirmLeave } from './lib/unsavedChanges'
import { useDialogFocus } from './lib/useDialogFocus'
import { useMediaQuery } from './lib/useMediaQuery'
import { DeliveriesPage } from './pages/DeliveriesPage'
import { RulesPage } from './pages/RulesPage'
import { SettingsPage } from './pages/SettingsPage'
import './App.css'

const AdminPage = lazy(() => import('./pages/AdminPage').then((m) => ({ default: m.AdminPage })))
const AlertsPage = lazy(() => import('./pages/AlertsPage').then((m) => ({ default: m.AlertsPage })))
const ChannelDetailsPage = lazy(() =>
  import('./pages/ChannelDetailsPage').then((m) => ({ default: m.ChannelDetailsPage })),
)
const ChannelsPage = lazy(() => import('./pages/ChannelsPage').then((m) => ({ default: m.ChannelsPage })))
const MembersPage = lazy(() => import('./pages/MembersPage').then((m) => ({ default: m.MembersPage })))
const SourcesPage = lazy(() => import('./pages/SourcesPage').then((m) => ({ default: m.SourcesPage })))

const MOBILE_SCROLL_THRESHOLD = 36
const previewNotice = '本机演示 · 仅虚构数据，不会发送，关闭服务后清空'

function noopSubscribe() {
  return () => {}
}

function subscribeWindowScroll(onStoreChange: () => void) {
  window.addEventListener('scroll', onStoreChange, { passive: true })
  return () => window.removeEventListener('scroll', onStoreChange)
}

function getWindowScrolledSnapshot() {
  return window.scrollY > MOBILE_SCROLL_THRESHOLD
}

function getNeverScrolledSnapshot() {
  return false
}

type NavSection = {
  to: string
  label: string
  icon: IconName
  matchesDesktop: (pathname: string) => boolean
  matchesMobile: (pathname: string) => boolean
}

type SidebarResourceLink = {
  to: string
  label: string
  icon: IconName
  ownerOnly?: boolean
  matches: (pathname: string) => boolean
}

type MobileRouteMeta = {
  title: string
  backTo?: string
  backLabel?: string
}

type AccountAnchor = 'workspace' | 'avatar'

const navSections: NavSection[] = [
  {
    to: '/',
    label: '转发',
    icon: 'rules',
    matchesDesktop: (pathname) => pathname === '/' || pathname === '/rules',
    matchesMobile: (pathname) => pathname === '/' || pathname === '/rules',
  },
  {
    to: '/deliveries',
    label: '记录',
    icon: 'deliveries',
    matchesDesktop: (pathname) => pathname.startsWith('/deliveries'),
    matchesMobile: (pathname) => pathname.startsWith('/deliveries'),
  },
  {
    to: '/settings',
    label: '设置',
    icon: 'settings',
    matchesDesktop: (pathname) => pathname.startsWith('/settings') || pathname.startsWith('/members'),
    matchesMobile: (pathname) =>
      pathname.startsWith('/settings') ||
      pathname.startsWith('/sources') ||
      pathname.startsWith('/channels') ||
      pathname.startsWith('/members') ||
      pathname.startsWith('/alerts') ||
      pathname.startsWith('/admin'),
  },
]

const sidebarResources: SidebarResourceLink[] = [
  {
    to: '/sources',
    label: 'X 账号',
    icon: 'source',
    matches: (pathname) => pathname.startsWith('/sources'),
  },
  {
    to: '/channels',
    label: 'Telegram 频道',
    icon: 'channel',
    matches: (pathname) => pathname.startsWith('/channels'),
  },
  {
    to: '/alerts',
    label: '异常排查',
    icon: 'review',
    matches: (pathname) => pathname.startsWith('/alerts'),
  },
  {
    to: '/admin',
    label: '平台管理',
    icon: 'permissions',
    ownerOnly: true,
    matches: (pathname) => pathname.startsWith('/admin'),
  },
]

function getMobileRouteMeta(pathname: string, search: string): MobileRouteMeta {
  if (pathname === '/' || pathname === '/rules') return { title: '转发' }
  if (pathname.startsWith('/deliveries')) return { title: '记录' }
  if (pathname.startsWith('/settings')) return { title: '设置' }
  if (pathname.startsWith('/sources')) return { title: 'X 账号', backTo: '/settings', backLabel: '设置' }
  if (
    (pathname.startsWith('/channels/') && pathname.length > '/channels/'.length) ||
    (pathname === '/channels' && Boolean(new URLSearchParams(search).get('channel')))
  ) {
    return { title: '频道详情', backTo: '/channels', backLabel: '频道' }
  }
  if (pathname === '/channels' || pathname === '/channels/') {
    return { title: 'Telegram 频道', backTo: '/settings', backLabel: '设置' }
  }
  if (pathname.startsWith('/members')) return { title: '成员管理', backTo: '/settings', backLabel: '设置' }
  if (pathname.startsWith('/alerts')) return { title: '通道告警', backTo: '/deliveries', backLabel: '记录' }
  if (pathname.startsWith('/admin')) return { title: '平台管理', backTo: '/settings', backLabel: '设置' }
  return { title: '转发' }
}

function ChannelDetailsRoute({
  workspaceId,
  timezone,
  role,
}: {
  workspaceId: string
  timezone: string
  role: WorkspaceRole
}) {
  const { channelId } = useParams()
  if (!channelId) return <Navigate to="/channels" replace />
  return (
    <ChannelDetailsPage
      key={`${workspaceId}:${channelId}`}
      workspaceId={workspaceId}
      channelId={channelId}
      timezone={timezone}
      role={role}
    />
  )
}

type WorkspaceSession = AuthSession & { current_workspace: AuthWorkspace }

function platformOwner(session: AuthSession) {
  return session.user.is_platform_owner === true || (session.user.is_platform_owner === undefined && session.user.is_platform_admin)
}

function savedWorkspace(userId: string) {
  try {
    return window.sessionStorage.getItem(`relaydesk.workspace.${userId}`)
  } catch {
    return null
  }
}

function rememberWorkspace(userId: string, workspaceId: string | null) {
  try {
    const key = `relaydesk.workspace.${userId}`
    if (workspaceId) window.sessionStorage.setItem(key, workspaceId)
    else window.sessionStorage.removeItem(key)
  } catch {
    // Use in-memory state when session storage is blocked.
  }
}

function collectorMode(status: SystemStatus) {
  if (status.x_collector_provider === 'auto') return '混合采集'
  return status.x_credentials_required === false ? '免 API 采集' : '官方 API'
}

const roleLabels: Record<WorkspaceRole, string> = {
  owner: '空间所有者',
  admin: '空间管理员',
  operator: '操作员',
  viewer: '只读成员',
}

function displayName(session: AuthSession) {
  return [session.user.first_name, session.user.last_name].filter(Boolean).join(' ')
}

function avatarGlyph(session: AuthSession) {
  const name = displayName(session).trim()
  const chars = Array.from(name)
  if (chars.length === 0) return 'P'
  if (/[\u3400-\u9fff\uf900-\ufaff]/.test(chars[0] ?? '')) return chars[0]
  return chars.slice(0, 2).join('').toUpperCase()
}

function LoginScreen({ onAuthenticated }: { onAuthenticated: (session: AuthSession) => void }) {
  const localPreview = import.meta.env.VITE_LOCAL_PREVIEW === 'true'
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState(() =>
    !localPreview && new URLSearchParams(window.location.search).get('telegram_login') === 'failed'
      ? 'Telegram 登录未完成，请重新尝试'
      : '',
  )
  const [initData, setInitData] = useState(localPreview ? '' : window.Telegram?.WebApp?.initData ?? '')
  const [sdkLoading, setSdkLoading] = useState(!localPreview && hasMiniAppContext() && !initData)
  const [browserEnabled, setBrowserEnabled] = useState<boolean | null>(null)
  const [methodsFailed, setMethodsFailed] = useState(false)
  const miniApp = !localPreview && hasMiniAppContext()
  const demoEnabled = localPreview || import.meta.env.VITE_DEMO_AUTH === 'true'

  useEffect(() => {
    if (localPreview) return
    fetchLoginMethods()
      .then((methods) => setBrowserEnabled(methods.telegram_browser === true))
      .catch(() => setMethodsFailed(true))
    if (new URLSearchParams(window.location.search).has('telegram_login')) {
      window.history.replaceState(window.history.state, '', window.location.pathname + window.location.hash)
    }
    if (!hasMiniAppContext()) return
    let active = true
    loadTelegramSdk()
      .then(() => {
        if (!active) return
        setInitData(window.Telegram?.WebApp?.initData ?? '')
        window.Telegram?.WebApp?.ready?.()
        window.Telegram?.WebApp?.expand?.()
      })
      .catch((reason) => {
        if (active) setError(reason instanceof Error ? reason.message : 'Telegram 组件加载失败')
      })
      .finally(() => {
        if (active) setSdkLoading(false)
      })
    return () => {
      active = false
    }
  }, [localPreview])

  async function browserLogin() {
    setSubmitting(true)
    setError('')
    try {
      rememberAlertLogin(window.location.pathname + window.location.search + window.location.hash)
      const result = await startTelegramBrowserLogin()
      let url: URL
      try {
        url = new URL(result.authorization_url)
      } catch {
        throw new Error('登录地址无效，请重试')
      }
      if (url.origin !== 'https://oauth.telegram.org' || url.pathname !== '/auth' || url.username || url.password) {
        throw new Error('登录地址无效，请重试')
      }
      window.location.assign(url.href)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '无法开始登录，请重试')
      setSubmitting(false)
    }
  }

  async function authenticate(mode: 'telegram' | 'demo') {
    setSubmitting(true)
    setError('')
    try {
      const session = mode === 'telegram' ? await loginWithTelegramMiniApp(initData) : await loginWithDemo()
      onAuthenticated(session)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '登录失败，请稍后重试')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <main className="login-shell">
      <section className="login-stage" aria-labelledby="login-title">
        <div className="login-brand-stack">
          <BrandMark size={60} />
          <strong className="login-brand-name">Papervane</strong>
        </div>

        <h1 className="login-hero-title" id="login-title">
          把 X 上的新帖，
          <br />
          自动送到 Telegram 频道
        </h1>
        <p className="login-hero-desc">关注公开账号，按规则自动同步到指定频道。</p>

        <div className="login-action-group">
          <div className="login-actions">
            {initData && (
              <button
                className="btn login-cta-primary"
                type="button"
                disabled={submitting}
                onClick={() => authenticate('telegram')}
              >
                <TelegramPlaneMark size={18} />
                <span>{submitting ? '正在验证…' : '使用 Telegram 身份进入'}</span>
              </button>
            )}
            {sdkLoading && (
              <p className="login-note" role="status">
                正在加载 Telegram 登录组件…
              </p>
            )}
            {!initData && browserEnabled && (
              <button className="btn login-cta-primary" type="button" disabled={submitting} onClick={browserLogin}>
                <TelegramPlaneMark size={18} />
                <span>{submitting ? '正在前往 Telegram…' : '使用 Telegram 登录'}</span>
              </button>
            )}
            {!initData && demoEnabled && (
              <button
                className={browserEnabled ? 'btn login-cta-secondary' : 'btn login-cta-primary'}
                type="button"
                disabled={submitting}
                onClick={() => authenticate('demo')}
              >
                {submitting ? '正在进入…' : localPreview ? '进入本机体验' : '进入本地演示工作空间'}
              </button>
            )}
            {!initData && !demoEnabled && browserEnabled === false && (
              <p className="login-note">浏览器登录尚未配置，请从 Telegram Mini App 打开。</p>
            )}
            {!initData && methodsFailed && (
              <p className="login-note" role="alert">
                无法获取登录方式，请刷新重试。
              </p>
            )}
            {miniApp && !initData && !sdkLoading && (
              <button className="btn login-cta-secondary" type="button" onClick={() => window.location.reload()}>
                重新加载 Telegram 组件
              </button>
            )}
          </div>
          {error && (
            <p className="login-error" role="alert">
              {error}
            </p>
          )}
          <small className="login-foot">{localPreview ? previewNotice : '由 Telegram 验证身份，无需额外密码。'}</small>
        </div>
      </section>
    </main>
  )
}

function AccountMenu({
  open,
  mobile,
  anchor,
  close,
  returnFocusRef,
  session,
  status,
  loggingOut,
  onWorkspaceChange,
  onLogout,
}: {
  open: boolean
  mobile: boolean
  anchor: AccountAnchor
  close: () => void
  returnFocusRef: RefObject<HTMLButtonElement | null>
  session: WorkspaceSession
  status: SystemStatus | null
  loggingOut: boolean
  onWorkspaceChange: (id: string) => boolean
  onLogout: () => void
}) {
  const menuRef = useRef<HTMLElement>(null)
  useDialogFocus(open, menuRef, close, returnFocusRef)
  const workspace = session.current_workspace
  const hasMultipleWorkspaces = session.workspaces.length > 1

  return (
    <>
      <button
        className="account-menu-backdrop"
        type="button"
        tabIndex={-1}
        aria-hidden="true"
        hidden={!open}
        onClick={close}
      />
      <section
        ref={menuRef}
        className={mobile ? 'account-menu account-menu-sheet' : 'account-menu lg-glass'}
        data-anchor={mobile ? undefined : anchor}
        role="dialog"
        aria-modal="true"
        aria-label="账户与工作空间"
        tabIndex={-1}
        hidden={!open}
        aria-hidden={!open ? true : undefined}
        inert={!open ? true : undefined}
      >
        <div className="account-sheet-grabber" aria-hidden="true" />

        <div className="account-menu-head">
          <span className="account-menu-avatar" aria-hidden="true">
            {avatarGlyph(session)}
          </span>
          <div className="account-menu-identity">
            <strong>{displayName(session)}</strong>
            <small>{platformOwner(session) ? '平台所有者' : roleLabels[workspace.role]}</small>
          </div>
          <button
            className="icon-button account-menu-close"
            type="button"
            aria-label="关闭账户菜单"
            data-autofocus
            onClick={close}
          >
            <span className="account-menu-close-dot" aria-hidden="true">
              <Icon name="close" size={16} />
            </span>
          </button>
        </div>

        <div className="account-menu-section">
          <span className="account-menu-label">{hasMultipleWorkspaces ? '工作空间' : '当前工作空间'}</span>
          {mobile && hasMultipleWorkspaces ? (
            <ul className="account-ws-list" aria-label="工作空间列表">
              {session.workspaces.map((item) => {
                const isCurrent = item.id === workspace.id
                return (
                  <li key={item.id}>
                    <button
                      type="button"
                      className={isCurrent ? 'account-ws-row active' : 'account-ws-row'}
                      aria-current={isCurrent ? 'true' : undefined}
                      onClick={() => {
                        if (isCurrent) {
                          close()
                          return
                        }
                        if (onWorkspaceChange(item.id)) close()
                      }}
                    >
                      <span className="account-menu-ws-glyph" aria-hidden="true">
                        {Array.from(item.name)[0]}
                      </span>
                      <span className="account-ws-copy">
                        {isCurrent ? <strong>{item.name}</strong> : <span className="account-ws-name">{item.name}</span>}
                        <small>{roleLabels[item.role]}</small>
                      </span>
                      {isCurrent && (
                        <span className="account-ws-check" aria-hidden="true">
                          <Icon name="check" size={16} color="accent" />
                        </span>
                      )}
                    </button>
                  </li>
                )
              })}
            </ul>
          ) : (
            <>
              <div className="account-menu-workspace">
                <span className="account-menu-ws-glyph" aria-hidden="true">
                  {Array.from(workspace.name)[0]}
                </span>
                <strong>{workspace.name}</strong>
              </div>
              {hasMultipleWorkspaces && (
                <label className="workspace-picker">
                  <span className="sr-only">切换工作空间</span>
                  <select
                    value={workspace.id}
                    onChange={(event) => {
                      if (onWorkspaceChange(event.target.value)) close()
                    }}
                  >
                    {session.workspaces.map((item) => (
                      <option key={item.id} value={item.id}>
                        {item.name}
                      </option>
                    ))}
                  </select>
                </label>
              )}
            </>
          )}
        </div>

        <div className="account-menu-actions">
          {platformOwner(session) && (
            <NavLink className="account-menu-item" to="/admin" onClick={close}>
              <Icon name="permissions" size={18} />
              <span>平台管理</span>
            </NavLink>
          )}
          <button
            className="account-menu-item danger"
            type="button"
            disabled={loggingOut}
            onClick={() => {
              close()
              onLogout()
            }}
          >
            <Icon name="logout" size={18} />
            <span>{loggingOut ? '正在退出…' : '退出登录'}</span>
          </button>
        </div>

        <div className="account-menu-footer">
          <div className="account-menu-status">
            <span className="account-menu-status-main">
              <span className={status ? 'dot-online' : 'dot-offline'} aria-hidden="true" />
              <span>{status ? '管理服务可用' : '管理服务未连接'}</span>
            </span>
            {status?.x_credentials_required === false && <span className="topbar-mode-tag">{collectorMode(status)}</span>}
          </div>
        </div>
      </section>
    </>
  )
}

function Dashboard({ session: initialSession, onSessionExpired }: { session: AuthSession; onSessionExpired: () => void }) {
  const confirmLeave = useConfirmLeave()
  const navigate = useNavigate()
  const location = useLocation()
  const alertTarget = parseAlertLink(location.pathname + location.search + location.hash)
  const [session, setSession] = useState(() => {
    const selectedId = alertTarget?.workspace ?? savedWorkspace(initialSession.user.id)
    return {
      ...initialSession,
      current_workspace: initialSession.workspaces.find((workspace) => workspace.id === selectedId) ?? initialSession.current_workspace,
    }
  })
  const alertWorkspace = alertTarget ? session.workspaces.find((item) => item.id === alertTarget.workspace) : undefined
  const displayedSession = alertWorkspace ? { ...session, current_workspace: alertWorkspace } : session
  const timezone = displayedSession.current_workspace?.timezone ?? 'Asia/Shanghai'
  const mobileNavigation = useMediaQuery('(max-width: 760px)')
  const mobileHeaderScrolled = useSyncExternalStore(
    mobileNavigation ? subscribeWindowScroll : noopSubscribe,
    mobileNavigation ? getWindowScrolledSnapshot : getNeverScrolledSnapshot,
    getNeverScrolledSnapshot,
  )
  const [accountOpen, setAccountOpen] = useState(false)
  const [accountAnchor, setAccountAnchor] = useState<AccountAnchor>('avatar')
  const avatarButtonRef = useRef<HTMLButtonElement>(null)
  const workspaceButtonRef = useRef<HTMLButtonElement>(null)
  const welcomeGuideWrapRef = useRef<HTMLDivElement>(null)
  const closeAccount = useCallback(() => setAccountOpen(false), [])
  const toggleAccountMenu = useCallback((anchor: AccountAnchor) => {
    setAccountAnchor(anchor)
    setAccountOpen((open) => (open && accountAnchor === anchor ? false : true))
  }, [accountAnchor])
  const [toast, setToast] = useState<{ message: string; open: boolean } | null>(null)
  const [toastHovered, setToastHovered] = useState(false)
  const [toastFocused, setToastFocused] = useState(false)
  const toastOriginRef = useRef<HTMLElement | null>(null)
  const arrivalRef = useRef<{ workspaceId: string; message: string; allowFocus: boolean } | null>(null)

  useEffect(() => {
    const preserveUserFocus = () => {
      if (arrivalRef.current) arrivalRef.current.allowFocus = false
    }
    document.addEventListener('pointerdown', preserveUserFocus, true)
    document.addEventListener('keydown', preserveUserFocus, true)
    return () => {
      document.removeEventListener('pointerdown', preserveUserFocus, true)
      document.removeEventListener('keydown', preserveUserFocus, true)
    }
  }, [])
  useEffect(() => {
    if (location.pathname !== '/') arrivalRef.current = null
  }, [location.pathname])

  const completeArrival = useCallback((workspaceId: string) => {
    const arrival = arrivalRef.current
    if (!arrival || arrival.workspaceId !== workspaceId) return
    arrivalRef.current = null
    const heading = document.querySelector<HTMLElement>('#main-content .page-header h1, #main-content h1')
    if (
      arrival.allowFocus &&
      heading &&
      (!document.activeElement || document.activeElement === document.body || document.activeElement === document.documentElement)
    ) {
      heading.tabIndex = -1
      heading.focus()
    }
    const active = document.activeElement
    toastOriginRef.current =
      active instanceof HTMLElement &&
      active !== document.body &&
      active !== document.documentElement &&
      !active.closest('.toast, [hidden], [inert]')
        ? active
        : null
    setToast({ message: arrival.message, open: true })
  }, [])

  const dismissToast = useCallback((restoreFocus = false) => {
    if (restoreFocus || document.activeElement?.closest('.toast')) {
      const origin = toastOriginRef.current
      const target = origin?.matches(':disabled')
        ? origin.closest('form')?.querySelector<HTMLElement>('input:not(:disabled), select:not(:disabled), button:not(:disabled)')
        : origin
      if (target?.isConnected && !target.closest('[hidden], [inert]')) target.focus()
      if (
        document.activeElement?.closest('.toast') ||
        document.activeElement === document.body ||
        document.activeElement === document.documentElement
      ) {
        document.getElementById('main-content')?.focus()
      }
    }
    setToast((current) => (current ? { ...current, open: false } : null))
    setToastHovered(false)
    setToastFocused(false)
  }, [])

  useEffect(() => {
    if (!toast?.open || toastHovered || toastFocused) return
    const timer = window.setTimeout(dismissToast, 3200)
    return () => window.clearTimeout(timer)
  }, [toast, toastHovered, toastFocused, dismissToast])

  const [status, setStatus] = useState<SystemStatus | null>(null)
  const [statusUnavailable, setStatusUnavailable] = useState(false)
  const [loggingOut, setLoggingOut] = useState(false)

  const hasAccess = Boolean(session.current_workspace) || platformOwner(session)
  useEffect(() => {
    if (!hasAccess) return
    let active = true
    fetchSystemStatus().then((value) => {
      if (!active) return
      setStatus(value)
      setStatusUnavailable(false)
    }).catch(() => {
      if (!active) return
      setStatus(null)
      setStatusUnavailable(true)
    })
    return () => { active = false }
  }, [hasAccess])

  // A webview can return to the foreground immediately after the first paint.
  // Subscribe before paint so that this first session check cannot be missed.
  useLayoutEffect(() => {
    let sequence = 0
    const checkSession = () => {
      const requestId = ++sequence
      fetchCurrentSession()
        .then((current) => {
          if (requestId !== sequence) return
          if (current.user.id !== initialSession.user.id) {
            onSessionExpired()
            return
          }
          setSession((previous) => ({
            ...current,
            current_workspace: current.workspaces.find((item) => item.id === previous.current_workspace?.id) ?? current.current_workspace,
          }))
        })
        .catch((reason) => {
          if (requestId === sequence && reason instanceof ApiError && reason.status === 401) onSessionExpired()
        })
    }
    const handleVisibilityChange = () => {
      if (document.visibilityState === 'visible') checkSession()
    }
    const timer = window.setInterval(checkSession, 60_000)
    document.addEventListener('visibilitychange', handleVisibilityChange)
    return () => {
      sequence++
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', handleVisibilityChange)
    }
  }, [initialSession.user.id, onSessionExpired])

  const handleWelcomeGuideToggle = useCallback((isOpen: boolean) => {
    if (!isOpen) return
    const innerGuide = welcomeGuideWrapRef.current?.querySelector<HTMLDetailsElement>('details.x-developer-guide')
    if (innerGuide && !innerGuide.open) innerGuide.open = true
  }, [])

  function notify(message: string) {
    if (document.activeElement instanceof HTMLElement && !document.activeElement.closest('.toast')) {
      toastOriginRef.current = document.activeElement
    }
    setToast({ message, open: true })
  }

  function updateWorkspaceSettings(workspaceId: string, settings: WorkspaceSettings) {
    setSession((current) => ({
      ...current,
      current_workspace:
        current.current_workspace?.id === workspaceId ? { ...current.current_workspace, ...settings } : current.current_workspace,
      workspaces: current.workspaces.map((workspace) =>
        workspace.id === workspaceId ? { ...workspace, ...settings } : workspace,
      ),
    }))
  }

  async function handleLogout() {
    if (!confirmLeave()) return
    setLoggingOut(true)
    try {
      await logout()
    } catch (reason) {
      if (!(reason instanceof ApiError && reason.status === 401)) {
        notify(reason instanceof Error ? reason.message : '退出失败，请重试')
        setLoggingOut(false)
        return
      }
    }
    onSessionExpired()
  }

  const workspace = session.current_workspace
  const refreshSession = async () => {
    const current = await fetchCurrentSession()
    if (current.user.id !== initialSession.user.id) {
      onSessionExpired()
      return
    }
    setSession((previous) => ({
      ...current,
      current_workspace: current.workspaces.find((item) => item.id === previous.current_workspace?.id) ?? current.current_workspace,
    }))
  }

  const enterWorkspace = (current: AuthSession, kind: 'created' | 'joined') => {
    const target = current.current_workspace
    if (target) {
      arrivalRef.current = {
        workspaceId: target.id,
        message: `${kind === 'created' ? '已创建' : '已加入'}「${target.name}」。`,
        allowFocus: true,
      }
      rememberWorkspace(current.user.id, target.id)
    }
    setSession(current)
    if (target) navigate('/')
  }
  const joined = (current: AuthSession) => enterWorkspace(current, 'joined')

  if (!workspace) {
    const isOwner = platformOwner(session)
    const noApiMode = status?.x_credentials_required === false
    return (
      <main className="access-welcome">
        <div className="access-welcome-heading">
          <div className="brand">
            <span className="brand-mark">
              <BrandMark size={28} />
            </span>
            <strong>Papervane</strong>
          </div>
          <button className="btn btn-secondary btn-compact" type="button" disabled={loggingOut} onClick={handleLogout}>
            退出登录
          </button>
        </div>

        {import.meta.env.VITE_LOCAL_PREVIEW === 'true' && <p className="local-preview-notice">{previewNotice}</p>}
        <section className="access-welcome-card">
          <h1>{isOwner ? '开始管理工作空间' : '欢迎，开始你的第一条转发'}</h1>
          <p className="form-note">
            {isOwner
              ? noApiMode
                ? '为自己或管理员开通空间，连接频道与 X 账号即可开始转发。'
                : '为自己或管理员开通空间，再配置 X 凭证与转发规则。'
              : '输入开通码建立工作空间，或凭邀请码加入已有空间。'}
          </p>
          <p className="welcome-identity">
            当前登录：{displayName(session)}
            {isOwner ? ' · 平台所有者' : ''}
          </p>
          {isOwner ? (
            <Suspense fallback={<ResourceLoading label="正在加载页面…" />}>
              <AdminPage actorId={session.user.id} timezone={timezone} onWorkspaceCreated={refreshSession} />
            </Suspense>
          ) : (
            <WorkspaceCodeEntry
              key={session.user.id}
              onCreated={(current) => enterWorkspace(current, 'created')}
              onSessionExpired={onSessionExpired}
            />
          )}
        </section>

        <GroupedList className="welcome-extras">
          {!isOwner && (
            <Disclosure icon="members" summary="受邀协作？加入已有工作空间">
              <InvitationEntry onJoined={joined} onSessionExpired={onSessionExpired} />
            </Disclosure>
          )}
          <Disclosure
            className="welcome-guide-disclosure"
            icon="guide"
            summary={noApiMode ? '官方 X API 接入指南（可选）' : '接入准备与 X API 指南'}
            contentClassName="welcome-guide-body"
            onToggle={handleWelcomeGuideToggle}
          >
            <div ref={welcomeGuideWrapRef}>
              <XDeveloperGuide audience={isOwner ? 'manager' : 'pending'} optional={noApiMode} />
            </div>
          </Disclosure>
          <Disclosure icon="permissions" summary="账户与数据">
            <DataDeletionPanel onDeleted={onSessionExpired} />
          </Disclosure>
        </GroupedList>
      </main>
    )
  }

  const activeWorkspace = displayedSession.current_workspace ?? workspace
  const isOwner = platformOwner(session)
  const canManage = activeWorkspace.role === 'owner' || activeWorkspace.role === 'admin'
  const mobileRoute = getMobileRouteMeta(location.pathname, location.search)
  const visibleResources = sidebarResources.filter((item) => !item.ownerOnly || isOwner)
  const syncStatusLabel = import.meta.env.VITE_LOCAL_PREVIEW === 'true' ? '本机模拟 · 已隔离外部服务' : status
    ? status.external_delivery === 'configuration_pending'
      ? '转发配置未完成'
      : `${collectorMode(status)} · 管理已连接`
    : statusUnavailable ? '服务状态读取失败' : '管理服务连接中'
  const accountReturnFocusRef = !mobileNavigation && accountAnchor === 'workspace' ? workspaceButtonRef : avatarButtonRef

  const handleWorkspaceChange = (id: string) => {
    if (id === activeWorkspace.id || !confirmLeave(true)) return false
    const selectedWorkspace = session.workspaces.find((item) => item.id === id)
    if (!selectedWorkspace) return false
    const destination = location.pathname === '/alerts' || location.pathname.startsWith('/channels/')
      ? '/channels' : location.pathname
    rememberWorkspace(session.user.id, selectedWorkspace.id)
    startTransition(() => {
      navigate(destination, { replace: true })
      setSession({ ...session, current_workspace: selectedWorkspace })
    })
    dismissToast()
    return true
  }

  return (
    <div className={mobileNavigation ? 'app-shell is-mobile' : 'app-shell is-desktop'}>
      <a className="skip-link" href="#main-content">
        跳到主要内容
      </a>

      {!mobileNavigation && (
        <aside
          className="macos-sidebar lg-glass lg-sidebar"
          aria-label="工作空间导航"
          inert={accountOpen ? true : undefined}
          aria-hidden={accountOpen ? true : undefined}
        >
          <div className="sidebar-brand-row">
            <Link className="sidebar-brand" to="/">
              <BrandMark size={26} />
              <span className="sidebar-brand-name">Papervane</span>
            </Link>
          </div>

          <button
            ref={workspaceButtonRef}
            className="sidebar-workspace-btn"
            type="button"
            aria-label={`切换工作空间：${activeWorkspace.name}`}
            aria-haspopup="dialog"
            aria-expanded={accountOpen && accountAnchor === 'workspace'}
            onClick={() => toggleAccountMenu('workspace')}
          >
            <span className="sidebar-workspace-left">
              <span className="sidebar-workspace-badge" aria-hidden="true">
                {Array.from(activeWorkspace.name)[0] ?? 'P'}
              </span>
              <span className="sidebar-workspace-name">{activeWorkspace.name}</span>
            </span>
            <svg
              className="sidebar-workspace-chevrons"
              width="14"
              height="14"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.1"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
              focusable="false"
            >
              <path d="M7.5 9.5L12 5l4.5 4.5" />
              <path d="M7.5 14.5L12 19l4.5-4.5" />
            </svg>
          </button>

          <div className="sidebar-scroll">
            <nav aria-label="主要导航" className="sidebar-nav">
              {navSections.map(({ to, label, icon, matchesDesktop }) => {
                const active = matchesDesktop(location.pathname)
                return (
                  <Link
                    key={to}
                    to={to}
                    className={active ? 'sidebar-item active' : 'sidebar-item'}
                    aria-current={active ? 'page' : undefined}
                  >
                    <Icon name={icon} size={18} state={active ? 'active' : 'default'} />
                    <span>{label}</span>
                  </Link>
                )
              })}
            </nav>

            <div className="sidebar-section-label" id="sidebar-resources-label">
              资源
            </div>
            <nav className="sidebar-nav" aria-labelledby="sidebar-resources-label">
              {visibleResources.map(({ to, label, icon, matches }) => {
                const active = matches(location.pathname)
                return (
                  <Link
                    key={to}
                    to={to}
                    className={active ? 'sidebar-item active' : 'sidebar-item'}
                    aria-current={active ? 'page' : undefined}
                  >
                    <Icon name={icon} size={18} state={active ? 'active' : 'default'} />
                    <span>{label}</span>
                  </Link>
                )
              })}
            </nav>
          </div>

          <div className="sidebar-footer">
            <div className="sidebar-sync">
              <span className={status?.external_delivery === 'available' ? 'sidebar-sync-dot online' : 'sidebar-sync-dot offline'} aria-hidden="true" />
              <span className="sidebar-sync-label">{syncStatusLabel}</span>
            </div>
            <button
              ref={avatarButtonRef}
              className="sidebar-account-btn"
              type="button"
              aria-label="账户与工作空间"
              aria-haspopup="dialog"
              aria-expanded={accountOpen && accountAnchor === 'avatar'}
              onClick={() => toggleAccountMenu('avatar')}
            >
              <span className="sidebar-account-left">
                <span className="sidebar-account-avatar" aria-hidden="true">
                  {avatarGlyph(session)}
                </span>
                <span className="sidebar-account-meta">
                  <span className="sidebar-account-name">{displayName(session)}</span>
                  <span className="sidebar-account-role">{isOwner ? '平台所有者' : roleLabels[activeWorkspace.role]}</span>
                </span>
              </span>
              <span className="sidebar-account-more" aria-hidden="true">
                <Icon name="more" size={16} />
              </span>
            </button>
          </div>
        </aside>
      )}

      {mobileNavigation && (
        <>
          <div
            className={
              mobileHeaderScrolled
                ? 'scroll-edge-top mobile-scroll-edge-top is-scrolled'
                : 'scroll-edge-top mobile-scroll-edge-top'
            }
            aria-hidden="true"
          />
          <header
            className={mobileHeaderScrolled ? 'mobile-header is-scrolled' : 'mobile-header'}
            inert={accountOpen ? true : undefined}
          >
            <div className="mobile-header-left">
              {mobileRoute.backTo && (
                <Link
                  className="mobile-back-btn lg-glass lg-pill"
                  to={mobileRoute.backTo}
                  aria-label={mobileRoute.backLabel ? `返回${mobileRoute.backLabel}` : '返回'}
                >
                  <Icon name="back" size={14} weight="bold" />
                  <span>{mobileRoute.backLabel ?? '返回'}</span>
                </Link>
              )}
            </div>

            <div className="mobile-header-title">
              <span aria-hidden="true">{mobileRoute.title}</span>
              <small title={activeWorkspace.name}>{activeWorkspace.name}</small>
            </div>

            <div className="mobile-header-right">
              <button
                ref={avatarButtonRef}
                className="mobile-avatar-orb lg-glass lg-orb"
                type="button"
                aria-label="账户与工作空间"
                aria-haspopup="dialog"
                aria-expanded={accountOpen}
                onClick={() => toggleAccountMenu('avatar')}
              >
                <span className="mobile-avatar-glyph" aria-hidden="true">
                  {avatarGlyph(session)}
                </span>
              </button>
            </div>
          </header>
        </>
      )}

      <main
        id="main-content"
        tabIndex={-1}
        className={mobileNavigation ? 'main-shell' : 'main-shell macos-main'}
        inert={accountOpen ? true : undefined}
      >
        <div className="content-wrap">
          {import.meta.env.VITE_LOCAL_PREVIEW === 'true' && <p className="local-preview-notice">{previewNotice}</p>}
          <Suspense fallback={<ResourceLoading label="正在加载页面…" />}>
            <Routes key={`${workspace.id}:${workspace.role}`}>
              <Route path="/" element={<RulesPage timezone={timezone} workspaceId={workspace.id} role={workspace.role} notify={notify} onReady={completeArrival} />} />
              <Route path="/rules" element={<RulesPage timezone={timezone} workspaceId={workspace.id} role={workspace.role} notify={notify} />} />
              <Route path="/deliveries" element={<DeliveriesPage timezone={timezone} workspaceId={workspace.id} role={workspace.role} notify={notify} />} />
              <Route path="/sources" element={<SourcesPage workspaceId={workspace.id} role={workspace.role} demo={session.user.telegram_id < 0} notify={notify} />} />
              <Route path="/channels" element={<ChannelsPage timezone={timezone} workspaceId={workspace.id} workspaceName={workspace.name} role={workspace.role} demo={session.user.telegram_id < 0} notify={notify} />} />
              <Route
                path="/channels/:channelId"
                element={<ChannelDetailsRoute workspaceId={workspace.id} timezone={timezone} role={workspace.role} />}
              />
              <Route path="/templates" element={<Navigate to="/settings#format" replace />} />
              <Route
                path="/members"
                element={
                  <MembersPage
                    userId={session.user.id}
                    demo={session.user.telegram_id < 0}
                    workspaceId={workspace.id}
                    workspaceName={workspace.name}
                    role={workspace.role}
                    timezone={timezone}
                    notify={notify}
                    onJoined={joined}
                    isPlatformOwner={isOwner}
                    onOwnershipTransferred={refreshSession}
                  />
                }
              />
              <Route
                path="/settings"
                element={
                  <SettingsPage
                    workspaceId={workspace.id}
                    demo={session.user.telegram_id < 0}
                    workspaceName={workspace.name}
                    role={workspace.role}
                    isPlatformOwner={isOwner}
                    notify={notify}
                    onSaved={updateWorkspaceSettings}
                    onCreated={(current) => enterWorkspace(current, 'created')}
                    onSessionExpired={onSessionExpired}
                    onDeleted={() => {
                      rememberWorkspace(session.user.id, null)
                      onSessionExpired()
                    }}
                  />
                }
              />
              <Route
                path="/alerts"
                element={
                  !location.search && !location.hash ? (
                    <ResourceEmpty
                      title="异常排查"
                      description="先核对结果未知的消息，再查看发送失败记录和频道权限。"
                      action={
                        <nav className="form-actions" aria-label="排查入口">
                          <Link className="btn btn-primary" to="/deliveries?status=uncertain">核对消息</Link>
                          <Link className="btn btn-secondary" to="/deliveries?status=failed">发送失败</Link>
                          <Link className="btn btn-secondary" to="/channels?status=attention">频道权限</Link>
                        </nav>
                      }
                    />
                  ) : alertTarget && alertWorkspace ? (
                    <AlertsPage
                      key={alertTarget.path}
                      workspaceId={alertTarget.workspace}
                      channelId={alertTarget.channel}
                      eventId={alertTarget.event}
                      timezone={timezone}
                      onOpenWorkspace={() => {
                        rememberWorkspace(session.user.id, alertWorkspace.id)
                        setSession({ ...session, current_workspace: alertWorkspace })
                      }}
                    />
                  ) : (
                    <ResourceEmpty
                      title="无法查看此频道告警"
                      description="链接无效，或当前账号不在目标工作空间。请使用有权限的 Telegram 账号登录。"
                    />
                  )
                }
              />
              <Route
                path="/admin"
                element={
                  isOwner ? (
                    <AdminPage actorId={session.user.id} timezone={timezone} onWorkspaceCreated={refreshSession} />
                  ) : (
                    <ResourceEmpty
                      title="没有平台运营权限"
                      description="此页面仅向平台所有者开放。你仍可以使用已授权的工作空间。"
                    />
                  )
                }
              />
              <Route path="*" element={<Navigate to="/" replace />} />
            </Routes>
          </Suspense>
        </div>
      </main>

      {mobileNavigation && (
        <>
          <div className="scroll-edge-bottom" aria-hidden="true" />
          <div className="mobile-dock" inert={accountOpen ? true : undefined}>
            <nav className="mobile-tabbar lg-glass" aria-label="主要导航" inert={accountOpen ? true : undefined}>
              {navSections.map(({ to, label, icon, matchesMobile }) => {
                const active = matchesMobile(location.pathname)
                return (
                  <Link key={to} to={to} className={active ? 'active' : undefined} aria-current={active ? 'page' : undefined}>
                    <Icon name={icon} size={20} state={active ? 'active' : 'default'} />
                    <span>{label}</span>
                  </Link>
                )
              })}
            </nav>

            {canManage && (
              <Link className="mobile-fab-orb lg-glass lg-orb lg-orb-lg" to="/?new=1" aria-label="新建规则">
                <Icon name="add" size={22} />
              </Link>
            )}
          </div>
        </>
      )}

      <AccountMenu
        open={accountOpen}
        mobile={mobileNavigation}
        anchor={accountAnchor}
        close={closeAccount}
        returnFocusRef={accountReturnFocusRef}
        session={{ ...displayedSession, current_workspace: activeWorkspace }}
        status={status}
        loggingOut={loggingOut}
        onWorkspaceChange={handleWorkspaceChange}
        onLogout={() => void handleLogout()}
      />

      <div
        className="toast lg-glass"
        role="status"
        hidden={!toast?.open}
        aria-hidden={!toast?.open ? true : undefined}
        inert={!toast?.open ? true : undefined}
        onMouseEnter={() => setToastHovered(true)}
        onMouseLeave={() => setToastHovered(false)}
        onFocus={() => setToastFocused(true)}
        onBlur={(event) => {
          if (!event.currentTarget.contains(event.relatedTarget)) setToastFocused(false)
        }}
      >
        <Icon name="check" size={18} />
        <span>{toast?.message}</span>
        <button className="toast-dismiss icon-button" type="button" aria-label="关闭提示" onClick={() => dismissToast(true)}>
          <Icon name="close" size={16} />
        </button>
      </div>
    </div>
  )
}

function AuthenticatedApp() {
  const navigate = useNavigate()
  const restoreAlertLogin = useCallback(() => {
    const target = consumeAlertLogin()
    if (target && window.location.pathname === '/' && !new URLSearchParams(window.location.search).has('telegram_login')) {
      navigate(target, { replace: true })
    }
  }, [navigate])
  const [state, setState] = useState<'loading' | 'anonymous' | 'authenticated' | 'error'>('loading')
  const [session, setSession] = useState<AuthSession | null>(null)
  useEffect(() => {
    if (state === 'authenticated' && session && (session.current_workspace || platformOwner(session))) {
      return startFrontendMetrics()
    }
  }, [state, session])
  const [loadError, setLoadError] = useState('')

  const applySessionError = useCallback((reason: unknown) => {
    setSession(null)
    if (reason instanceof ApiError && reason.status === 401) {
      setState('anonymous')
    } else {
      setLoadError(reason instanceof Error ? reason.message : '暂时无法连接登录服务')
      setState('error')
    }
  }, [])

  const retrySession = useCallback(() => {
    setState('loading')
    setLoadError('')
    fetchCurrentSession()
      .then((current) => {
        restoreAlertLogin()
        setSession(current)
        setState('authenticated')
      })
      .catch(applySessionError)
  }, [applySessionError, restoreAlertLogin])

  useEffect(() => {
    fetchCurrentSession()
      .then((current) => {
        restoreAlertLogin()
        setSession(current)
        setState('authenticated')
      })
      .catch(applySessionError)
  }, [applySessionError, restoreAlertLogin])

  const handleAuthenticated = useCallback((current: AuthSession) => {
    setSession(current)
    setState('authenticated')
  }, [])

  const handleSessionExpired = useCallback(() => {
    setSession(null)
    setState('anonymous')
  }, [])

  if (state === 'loading') {
    return (
      <main className="auth-state" aria-live="polite">
        <div className="glass-panel auth-state-card">
          <span className="resource-state-icon loading" aria-hidden="true">
            <Icon name="loading" size={24} motion="spin" />
          </span>
          <p>正在检查登录状态…</p>
        </div>
      </main>
    )
  }
  if (state === 'error') {
    return (
      <main className="auth-state">
        <div className="glass-panel auth-state-card">
          <span className="resource-state-icon error" aria-hidden="true">
            <Icon name="warning" size={24} />
          </span>
          <h1>暂时无法进入管理面板</h1>
          <p>{loadError}</p>
          <button className="btn btn-secondary" type="button" onClick={retrySession}>
            重新连接
          </button>
        </div>
      </main>
    )
  }
  if (state === 'anonymous' || !session) return <LoginScreen onAuthenticated={handleAuthenticated} />
  return <Dashboard session={session} onSessionExpired={handleSessionExpired} />
}

export default function App() {
  return (
    <MotionConfig reducedMotion="user">
      <LazyMotion features={domMax} strict>
        <UnsavedChangesProvider>
          <AuthenticatedApp />
        </UnsavedChangesProvider>
      </LazyMotion>
    </MotionConfig>
  )
}
