import { useCallback, useEffect, useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { AppContext, type AppValue } from './app/context'
import { clearData } from './app/data'
import { NavigationGuard } from './app/navigation'
import { Shell } from './app/Shell'
import { inMiniApp, prepareMiniApp } from './app/telegram'
import { textOf } from './app/useTask'
import { ApiError, auth, workspaceApi, type Session } from './lib/api'
import { Entrance, Splash } from './screens/Entrance'
import { forgetPlaces } from './ui/Screen'
import { ToastHost } from './ui/toast'

type Phase = { at: 'loading' } | { at: 'out'; error: string } | { at: 'in'; session: Session }

const remembered = (user: string) => `papervane.workspace.${user}`

async function signIn(): Promise<Phase> {
  if (inMiniApp()) {
    await prepareMiniApp()
    const data = window.Telegram?.WebApp?.initData
    // 小程序每次都重新登录，换了 Telegram 账号也不会串。
    if (data) return { at: 'in', session: await auth.login(data) }
  }
  try {
    return { at: 'in', session: await auth.me() }
  } catch (reason) {
    if (reason instanceof ApiError && reason.status === 401) return { at: 'out', error: '' }
    throw reason
  }
}

export function App() {
  return (
    <ToastHost>
      <NavigationGuard>
        <Gate />
      </NavigationGuard>
    </ToastHost>
  )
}

function Gate() {
  const navigate = useNavigate()
  const [phase, setPhase] = useState<Phase>({ at: 'loading' })
  const [botUrl, setBotUrl] = useState('')
  const [chosen, setChosen] = useState<string | null>(null)

  const start = useCallback(async () => {
    const next = await signIn().catch((reason: unknown): Phase => ({ at: 'out', error: textOf(reason) }))
    setPhase(next)
    // 登录数据用完就从地址栏抹掉。
    if (window.location.hash) void navigate(window.location.pathname + window.location.search, { replace: true })
  }, [navigate])
  useEffect(() => {
    // 首次打开时登录一次。
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void start()
    auth.status().then((status) => setBotUrl(status.bot_url), () => {})
  }, [start])

  const session = phase.at === 'in' ? phase.session : null
  const reloadSession = useCallback(async () => {
    try {
      const next = await auth.me()
      setPhase({ at: 'in', session: next })
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) {
        clearData()
        setPhase({ at: 'out', error: inMiniApp() ? '登录已过期' : '' })
      }
    }
  }, [])
  useEffect(() => {
    if (!session) return
    const check = () => {
      if (document.visibilityState === 'visible') void reloadSession()
    }
    const timer = window.setInterval(check, 60_000)
    document.addEventListener('visibilitychange', check)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', check)
    }
  }, [reloadSession, session])

  const value = useMemo((): AppValue | null => {
    if (!session) return null
    const wanted = chosen ?? window.sessionStorage.getItem(remembered(session.user.id))
    const workspace = session.workspaces.find((item) => item.id === wanted) ?? session.current_workspace
    if (!workspace) return null
    return {
      session,
      workspace,
      botUrl,
      api: workspaceApi(workspace.id),
      canManage: workspace.role === 'owner' || workspace.role === 'admin',
      canOperate: workspace.role !== 'viewer',
      reloadSession,
      openWorkspace: (id) => {
        window.sessionStorage.setItem(remembered(session.user.id), id)
        forgetPlaces()
        setChosen(id)
      },
      signOut: async () => {
        await auth.logout()
        clearData()
        forgetPlaces()
        setPhase({ at: 'out', error: '' })
      },
    }
  }, [botUrl, chosen, reloadSession, session])

  if (phase.at === 'loading') return <Splash />
  if (value) {
    return (
      <AppContext value={value}>
        <Shell key={value.workspace.id} />
      </AppContext>
    )
  }
  return (
    <Entrance
      member={session !== null}
      botUrl={botUrl}
      error={phase.at === 'out' ? phase.error : ''}
      onRetry={() => {
        setPhase({ at: 'loading' })
        void start()
      }}
    />
  )
}
