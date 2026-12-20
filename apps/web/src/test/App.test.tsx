import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from '../App'
import { PageHeader } from '../components/PageHeader'
import { ResourceEmpty, ResourceError, ResourceLoading } from '../components/ResourceState'
import { StatusBadge } from '../components/StatusBadge'
import type { AuthSession } from '../lib/api'

const session: AuthSession = {
  user: {
    id: 'user-1',
    telegram_id: 900000001,
    first_name: '本地',
    last_name: '用户',
    username: 'relaydesk_demo',
    photo_url: null,
    is_platform_admin: false,
  },
  workspaces: [{ id: 'workspace-1', name: '本地用户的工作空间', role: 'owner' }],
  current_workspace: { id: 'workspace-1', name: '本地用户的工作空间', role: 'owner' },
}

function jsonResponse(body: unknown, status = 200) {
  return new Response(status === 204 ? null : JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

const channel = {
  id: 'channel-1', telegram_chat_id: -10010001, username: 'product_watch', title: '产品观察站', timezone: 'Asia/Shanghai',
  bot_can_post: true, status: 'active', last_permission_checked_at: '2026-08-26T09:00:00Z', permission_lost_at: null,
  created_at: '2026-08-26T08:00:00Z', updated_at: '2026-08-26T09:00:00Z',
}
const source = {
  id: 'source-1', x_user_id: '44196397', username: 'openai', display_name: 'OpenAI', source_status: 'active',
  workspace_status: 'enabled', created_at: '2026-08-26T08:00:00Z', updated_at: '2026-08-26T09:00:00Z',
}
const pausedRule = {
  id: 'rule-1', channel_id: channel.id, channel_title: channel.title, x_source_id: source.id, x_source_username: source.username,
  include_originals: true, include_quotes: true, include_replies: false, include_reposts: false, include_images: true,
  status: 'paused', created_at: '2026-08-26T08:30:00Z', updated_at: '2026-08-26T09:00:00Z',
}
const delivery = {
  id: 'delivery-1', status: 'sent', channel_id: channel.id, channel_title: channel.title, channel_username: channel.username,
  x_source_id: source.id, x_source_username: source.username, x_source_display_name: source.display_name,
  x_post_id: '123456', post_text: '这是一条真实投递记录正文', x_created_at: '2026-08-26T09:30:00Z', received_at: '2026-08-26T09:30:02Z',
  is_reply: false, is_quote: false, is_repost: false, media_count: 2, include_images: true, attempt_count: 1,
  next_attempt_at: null, last_error_code: null, error_message: null, telegram_message_id: 77, previous_telegram_message_id: null,
  x_post_url: 'https://x.com/openai/status/123456', telegram_message_url: 'https://t.me/product_watch/77',
  enqueued_at: '2026-08-26T09:30:03Z', created_at: '2026-08-26T09:30:02Z', updated_at: '2026-08-26T09:30:05Z',
  review_action: null, reviewed_by_user_id: null, reviewed_at: null, can_confirm_sent: false, can_retry: false,
}

function resourceResponse(path: string) {
  if (path.endsWith('/api/v1/workspaces/workspace-1/overview')) return jsonResponse({ timezone: 'UTC', day: '2026-10-16', sent_today: 0, sent_without_time: 1, delivery_counts: { queued: 0, failed: 0, uncertain: 0 }, recent_deliveries: [delivery], attention_deliveries: [], services: { scope: 'shared_platform_processes', observed_at: '2026-10-16T00:00:00Z', collector: 'never_observed', worker: 'never_observed' } })
  if (path.endsWith('/api/v1/workspaces/workspace-1/channels')) return jsonResponse([channel])
  if (path.endsWith('/api/v1/workspaces/workspace-1/channel-connection')) return jsonResponse({ bot_url: null })
  if (path.endsWith('/api/v1/workspaces/workspace-1/x-sources')) return jsonResponse([source])
  if (path.endsWith('/api/v1/workspaces/workspace-1/subscriptions')) return jsonResponse([pausedRule])
  if (path.endsWith('/api/v1/workspaces/workspace-1/deliveries')) return jsonResponse([delivery])
  if (path.endsWith('/api/v1/workspaces/workspace-1/deliveries/page')) return jsonResponse({ items: [delivery], next_cursor: null })
  if (path.endsWith('/api/v1/workspaces/workspace-1/settings')) return jsonResponse({ name: '本地用户的工作空间', timezone: 'Asia/Shanghai' })
  if (path.endsWith('/api/v1/workspaces/workspace-1/template')) return jsonResponse({ layout: 'auto' })
  if (path.endsWith('/api/v1/workspaces/workspace-1/x-credential')) return jsonResponse({ configured: false, updated_at: null, required: false, mode: 'no_api_public', provider: 'fxtwitter' })
  return null
}

function installAuthenticatedFetch() {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input)
    if (path.endsWith('/api/v1/auth/me')) return jsonResponse(session)
    if (path.endsWith('/api/v1/auth/logout') && init?.method === 'POST') return jsonResponse(null, 204)
    if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available', mode: 'authenticated_dashboard', external_delivery: 'available' })
    const resource = resourceResponse(path)
    if (resource) return resource
    throw new Error(`Unexpected request: ${path}`)
  }))
}

function renderApp(path: string) {
  const router = createMemoryRouter([{ path: '*', element: <App /> }], { initialEntries: [path] })
  return {
    ...render(<RouterProvider router={router} />),
    router,
  }
}

beforeEach(() => {
  installAuthenticatedFetch()
  vi.stubEnv('VITE_DEMO_AUTH', 'true')
})

afterEach(() => {
  delete window.Telegram
  vi.useRealTimers()
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
})

describe('身份门禁', () => {
  it('启动时先检查会话，未登录时不显示管理数据', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith('/api/v1/auth/me')) return jsonResponse({ detail: '未登录或会话已过期' }, 401)
      throw new Error('Unexpected request')
    }))
    renderApp('/')

    expect(screen.getByText('正在检查登录状态…')).toBeInTheDocument()
    expect(await screen.findByRole('heading', { name: /把 X 上的新帖，\s*自动送到 Telegram 频道/ })).toBeInTheDocument()
    expect(screen.getByText('Papervane')).toBeInTheDocument()
    expect(screen.queryByText(/RelayDesk/i)).not.toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: '转发' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '进入本地演示工作空间' })).toBeInTheDocument()
  })

  it('Telegram Mini App initData 会调用服务端校验登录', async () => {
    window.Telegram = { WebApp: { initData: 'signed-init-data', ready: vi.fn(), expand: vi.fn() } }
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) return jsonResponse({ detail: '未登录' }, 401)
      if (path.endsWith('/api/v1/auth/telegram/mini-app') && init?.method === 'POST') return jsonResponse(session)
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available', mode: 'authenticated_dashboard', external_delivery: 'available' })
      const resource = resourceResponse(path)
      if (resource) return resource
      throw new Error(`Unexpected request: ${path}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()
    renderApp('/')

    await user.click(await screen.findByRole('button', { name: '使用 Telegram 身份进入' }))

    expect(await screen.findByRole('heading', { name: '转发' })).toBeInTheDocument()
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/auth/telegram/mini-app', expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ init_data: 'signed-init-data' }),
      credentials: 'include',
    }))
    delete window.Telegram
  })

  it('开发演示登录调用后端并进入真实会话工作空间', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) return jsonResponse({ detail: '未登录' }, 401)
      if (path.endsWith('/api/v1/auth/demo') && init?.method === 'POST') return jsonResponse(session)
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available', mode: 'authenticated_dashboard', external_delivery: 'available' })
      const resource = resourceResponse(path)
      if (resource) return resource
      throw new Error(`Unexpected request: ${path}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()
    renderApp('/')

    await user.click(await screen.findByRole('button', { name: '进入本地演示工作空间' }))

    expect(await screen.findByRole('heading', { name: '转发' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Papervane' })).toHaveAttribute('href', '/')
    expect(screen.queryByText(/RelayDesk/i)).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '账户与工作空间' }))
    const accountDialog = screen.getByRole('dialog', { name: '账户与工作空间' })
    expect(within(accountDialog).getByText('本地用户的工作空间', { selector: 'strong' })).toBeInTheDocument()
    expect(within(accountDialog).getByText('空间所有者')).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: '平台管理' })).not.toBeInTheDocument()
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/auth/demo', expect.objectContaining({ method: 'POST', credentials: 'include' }))
  })

  it('退出登录后回到登录门禁', async () => {
    const user = userEvent.setup()
    renderApp('/')

    await user.click(await screen.findByRole('button', { name: '账户与工作空间' }))
    await user.click(screen.getByRole('button', { name: '退出登录' }))

    expect(await screen.findByRole('heading', { name: /把 X 上的新帖，\s*自动送到 Telegram 频道/ })).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: '转发' })).not.toBeInTheDocument()
  })

  it('页面重新可见时发现会话过期会隐藏管理数据并返回登录页', async () => {
    let meRequests = 0
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) {
        meRequests += 1
        return meRequests === 1 ? jsonResponse(session) : jsonResponse({ detail: '会话已过期' }, 401)
      }
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available', mode: 'authenticated_dashboard', external_delivery: 'available' })
      const resource = resourceResponse(path)
      if (resource) return resource
      throw new Error(`Unexpected request: ${path}`)
    }))
    renderApp('/')
    expect(await screen.findByRole('heading', { name: '转发' })).toBeInTheDocument()

    fireEvent(document, new Event('visibilitychange'))
    expect(meRequests).toBe(2)

    expect(await screen.findByRole('heading', { name: /把 X 上的新帖，\s*自动送到 Telegram 频道/ })).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: '转发' })).not.toBeInTheDocument()
  })
})

describe('管理面板关键行为', () => {
  it('运行中的空间在首页新建规则可直接打开抽屉，Escape 恢复焦点', async () => {
    const originalFetch = globalThis.fetch
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => String(input).endsWith('/subscriptions') ? jsonResponse([{ ...pausedRule, status: 'active' }]) : originalFetch(input, init)))
    const user = userEvent.setup()
    renderApp('/')

    await screen.findByRole('region', { name: '运行状态' })
    expect(screen.getByRole('heading', { name: '转发' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '新建规则' }))

    expect(screen.getByRole('dialog', { name: '新建转发规则' })).toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: 'X 账号' })).toHaveFocus()
    await user.tab({ shift: true })
    expect(screen.getByRole('button', { name: '关闭抽屉' })).toHaveFocus()
    await user.tab({ shift: true })
    expect(screen.getByRole('button', { name: '取消' })).toHaveFocus()

    await user.keyboard('{Escape}')

    expect(screen.queryByRole('dialog', { name: '新建转发规则' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '新建规则' })).toHaveFocus()
  })

  it('规则状态筛选会只保留对应规则', async () => {
    const user = userEvent.setup()
    renderApp('/rules')

    await user.click(await screen.findByRole('button', { name: '筛选条件' }))
    await user.selectOptions(screen.getByRole('combobox', { name: '按状态筛选' }), '已暂停')

    expect(screen.getByText('@openai', { selector: '.rule-sub-handle' })).toBeInTheDocument()
    expect(screen.getAllByText('已暂停').length).toBeGreaterThan(0)
  })

  it('频道连接 Modal 支持 Escape 关闭并把焦点还给触发按钮', async () => {
    const user = userEvent.setup()
    const { container } = renderApp('/channels')
    const trigger = await screen.findByRole('button', { name: '连接频道' })

    await user.click(trigger)
    const dialog = screen.getByRole('dialog', { name: '在 Telegram Bot 中完成绑定' })
    expect(dialog).toHaveAttribute('aria-modal', 'true')
    expect(container).toHaveAttribute('data-base-ui-inert')
    const closeButton = within(dialog).getByRole('button', { name: '关闭' })
    const refreshButton = within(dialog).getByRole('button', { name: '我已完成，刷新状态' })
    await waitFor(() => expect(closeButton).toHaveFocus())
    expect(dialog.contains(document.activeElement)).toBe(true)
    await user.tab()
    expect(refreshButton).toHaveFocus()

    await user.keyboard('{Escape}')

    expect(screen.queryByRole('dialog', { name: '在 Telegram Bot 中完成绑定' })).not.toBeInTheDocument()
    expect(container).not.toHaveAttribute('data-base-ui-inert')
    await waitFor(() => expect(trigger).toHaveFocus())
  })

  it('桌面侧边栏展示 3 个主入口并在资源子路由精准高亮，头像菜单锁定焦点且支持 Escape 与遮罩关闭', async () => {
    const ownerSession: AuthSession = {
      ...session,
      user: { ...session.user, is_platform_admin: true, is_platform_owner: true },
    }
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) return jsonResponse(ownerSession)
      if (path.endsWith('/api/v1/auth/logout') && init?.method === 'POST') return jsonResponse(null, 204)
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available', mode: 'authenticated_dashboard', external_delivery: 'available' })
      const resource = resourceResponse(path)
      if (resource) return resource
      throw new Error(`Unexpected request: ${path}`)
    }))
    const user = userEvent.setup()
    const { container } = renderApp('/sources')
    const nav = await screen.findByRole('navigation', { name: '主要导航' })
    const sidebar = container.querySelector<HTMLElement>('aside.macos-sidebar')
    expect(sidebar).not.toBeNull()
    expect(container.querySelector('header.topbar')).toBeNull()
    const navLinks = Array.from(nav.querySelectorAll('a')).map((link) => link.textContent)
    expect(navLinks).toEqual(['转发', '记录', '设置'])
    expect(within(nav).getByRole('link', { name: '设置' })).not.toHaveAttribute('aria-current', 'page')
    expect(within(sidebar!).getByRole('link', { name: 'X 账号' })).toHaveAttribute('aria-current', 'page')
    expect(screen.queryByRole('link', { name: '新建规则' })).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Papervane' })).toHaveAttribute('href', '/')
    expect(screen.queryByText(/RelayDesk/i)).not.toBeInTheDocument()

    const trigger = screen.getByRole('button', { name: '账户与工作空间' })
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByRole('dialog', { name: '账户与工作空间' })).not.toBeInTheDocument()

    await user.click(trigger)
    expect(trigger).toHaveAttribute('aria-expanded', 'true')
    expect(container.querySelector('.main-shell')).toHaveAttribute('inert')
    expect(document.body.style.overflow).toBe('hidden')
    expect(screen.getByRole('button', { name: '关闭账户菜单' })).toHaveFocus()
    expect(screen.getByRole('link', { name: '平台管理' })).toHaveAttribute('href', '/admin')

    await user.tab({ shift: true })
    expect(screen.getByRole('button', { name: '退出登录' })).toHaveFocus()

    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog', { name: '账户与工作空间' })).not.toBeInTheDocument()
    expect(container.querySelector('.main-shell')).not.toHaveAttribute('inert')
    expect(document.body.style.overflow).toBe('')
    expect(trigger).toHaveFocus()

    for (let index = 0; index < 2; index += 1) {
      fireEvent.click(trigger)
      expect(screen.getByRole('button', { name: '关闭账户菜单' })).toHaveFocus()
      fireEvent.click(container.querySelector<HTMLButtonElement>('.account-menu-backdrop')!)
      expect(screen.queryByRole('dialog', { name: '账户与工作空间' })).not.toBeInTheDocument()
      expect(container.querySelector('.main-shell')).not.toHaveAttribute('inert')
      expect(trigger).toHaveFocus()
    }
    expect(document.body.style.overflow).toBe('')
  })

  it('移动端使用底部 3 项毛玻璃 Tab 栏，头像菜单打开时隔离主内容与底栏并支持 Escape 恢复', async () => {
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      value: (query: string) => ({
        matches: query === '(max-width: 760px)',
        media: query,
        onchange: null,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
      }),
    })
    const user = userEvent.setup()
    const { container } = renderApp('/channels')
    const tabbar = await screen.findByRole('navigation', { name: '主要导航' })
    expect(tabbar).toHaveClass('mobile-tabbar')
    expect(container.querySelector('header.topbar')).toBeNull()
    expect(Array.from(tabbar.querySelectorAll('a')).map((link) => link.textContent)).toEqual(['转发', '记录', '设置'])
    expect(screen.getByRole('link', { name: '设置' })).toHaveAttribute('aria-current', 'page')
    expect(screen.getByRole('link', { name: '新建规则' })).toHaveAttribute('href', '/?new=1')
    const mobileHeader = container.querySelector<HTMLElement>('header.mobile-header')!
    expect(within(mobileHeader).getByRole('link', { name: '返回设置' })).toHaveAttribute('href', '/settings')

    const trigger = screen.getByRole('button', { name: '账户与工作空间' })
    await user.click(trigger)
    expect(container.querySelector('.main-shell')).toHaveAttribute('inert')
    expect(tabbar).toHaveAttribute('inert')
    expect(screen.getByRole('button', { name: '关闭账户菜单' })).toHaveFocus()

    await user.keyboard('{Escape}')
    expect(container.querySelector('.main-shell')).not.toHaveAttribute('inert')
    expect(tabbar).not.toHaveAttribute('inert')
    expect(trigger).toHaveFocus()
    expect(document.body.style.overflow).toBe('')
  })
})

describe('真实资源 API 页面', () => {
  it('频道页面展示服务端权限状态而不是 Mock 数据', async () => {
    const fetchMock = vi.mocked(fetch)
    renderApp('/channels')

    expect(await screen.findByRole('heading', { name: '产品观察站' })).toBeInTheDocument()
    expect(screen.getByText('权限正常')).toBeInTheDocument()
    expect(screen.getByText('1 个可发布')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '查看 产品观察站 详情' })).toBeInTheDocument()
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/workspaces/workspace-1/channels', expect.objectContaining({ credentials: 'include' }))
  })

  it('频道页面重新获得焦点时自动读取新绑定频道', async () => {
    const addedChannel = {
      ...channel,
      id: 'channel-2',
      telegram_chat_id: -10010002,
      username: 'new_channel',
      title: '新绑定频道',
    }
    let channelRequests = 0
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) return jsonResponse(session)
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available', mode: 'authenticated_dashboard', external_delivery: 'available' })
      if (path.endsWith('/api/v1/workspaces/workspace-1/channels')) {
        channelRequests += 1
        return jsonResponse(channelRequests === 1 ? [channel] : [channel, addedChannel])
      }
      throw new Error(`Unexpected request: ${path}`)
    }))
    renderApp('/channels')
    expect(await screen.findByRole('heading', { name: '产品观察站' })).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: '新绑定频道' })).not.toBeInTheDocument()

    fireEvent(window, new Event('focus'))

    expect(await screen.findByRole('heading', { name: '新绑定频道' })).toBeInTheDocument()
    expect(screen.getByText('2 个频道')).toBeInTheDocument()
  })


  it('添加 X 账号时自动验证，不再提供单独验证入口', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) return jsonResponse(session)
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available' })
      if (path.endsWith('/x-sources') && init?.method === 'POST') return jsonResponse(source, 201)
      if (path.endsWith('/x-sources')) return jsonResponse([])
      throw new Error(`Unexpected request: ${path}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()
    renderApp('/sources')
    await user.click(await screen.findByRole('button', { name: '添加 X 账号' }))
    await user.type(screen.getByRole('textbox', { name: 'X 用户名' }), '@openai')
    await user.click(screen.getByRole('button', { name: '验证并添加账号' }))
    expect(await screen.findByText('X 账号已验证并添加，可以直接创建转发规则。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /验证账号|重新验证/ })).not.toBeInTheDocument()
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/workspaces/workspace-1/x-sources', expect.objectContaining({ method: 'POST', body: JSON.stringify({ username: '@openai' }) }))
  })

  it('创建规则会提交真实频道、来源和内容范围', async () => {
    const createdRule = { ...pausedRule, id: 'rule-created', status: 'active' }
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) return jsonResponse(session)
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available', mode: 'authenticated_dashboard', external_delivery: 'available' })
      if (path.endsWith('/api/v1/workspaces/workspace-1/channels')) return jsonResponse([channel])
      if (path.endsWith('/api/v1/workspaces/workspace-1/x-sources')) return jsonResponse([source])
      if (path.endsWith('/api/v1/workspaces/workspace-1/subscriptions') && init?.method === 'POST') return jsonResponse(createdRule, 201)
      if (path.endsWith('/api/v1/workspaces/workspace-1/subscriptions')) return jsonResponse([])
      throw new Error(`Unexpected request: ${path}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()
    renderApp('/rules')

    await user.click(await screen.findByRole('button', { name: '新建规则' }))
    await user.selectOptions(screen.getByRole('combobox', { name: 'X 账号' }), source.id)
    await user.selectOptions(screen.getByRole('combobox', { name: '目标频道' }), channel.id)
    await user.click(screen.getByRole('button', { name: '创建并运行' }))

    expect(await screen.findByText('转发规则已创建并运行，将自动转发后续符合条件的新帖。')).toBeInTheDocument()
    const createCall = fetchMock.mock.calls.find(([input, init]) => String(input).endsWith('/subscriptions') && init?.method === 'POST')
    expect(createCall?.[1]?.body).toBe(JSON.stringify({
      channel_id: channel.id,
      x_source_id: source.id,
      include_originals: true,
      include_quotes: true,
      include_replies: false,
      include_reposts: false,
      include_images: true,
      require_image: false,
      require_video: false,
    }))
  })

  it('只读成员看得到真实数据但不能创建来源或规则', async () => {
    const viewerSession = {
      ...session,
      workspaces: [{ ...session.workspaces[0], role: 'viewer' as const }],
      current_workspace: { ...session.current_workspace, role: 'viewer' as const },
    }
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) return jsonResponse(viewerSession)
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available', mode: 'authenticated_dashboard', external_delivery: 'available' })
      const resource = resourceResponse(path)
      if (resource) return resource
      throw new Error(`Unexpected request: ${path}`)
    }))
    renderApp('/sources')

    expect(await screen.findByRole('heading', { name: 'OpenAI' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '添加 X 账号' })).toBeDisabled()
    expect(screen.queryByRole('button', { name: '重新验证' })).not.toBeInTheDocument()
  })
})

describe('真实投递记录', () => {
  it('窄屏选择投递后聚焦详情，返回列表后恢复原行焦点', async () => {
    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: query === '(max-width: 1039px)',
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }))
    const scrollIntoView = vi.fn()
    Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: scrollIntoView })
    const user = userEvent.setup()
    const { container } = renderApp('/deliveries')
    const row = await screen.findByRole('button', { name: /@openai 已发送/ })

    await user.click(row)
    expect(screen.getByRole('complementary', { name: '投递详情' })).toHaveFocus()
    expect(container.querySelector('.delivery-layout')).toHaveClass('detail-is-open')
    expect(scrollIntoView).toHaveBeenCalledWith({ block: 'start', behavior: 'instant' })

    await user.click(screen.getByRole('button', { name: '返回投递列表' }))
    expect(container.querySelector('.delivery-layout')).not.toHaveClass('detail-is-open')
    await vi.waitFor(() => expect(row).toHaveFocus())
    Reflect.deleteProperty(HTMLElement.prototype, 'scrollIntoView')
  })

  it('展示服务端投递状态、正文和外部消息链接', async () => {
    const fetchMock = vi.mocked(fetch)
    renderApp('/deliveries')

    expect((await screen.findAllByText('这是一条真实投递记录正文')).length).toBeGreaterThan(0)
    expect(screen.getAllByText('已发送').length).toBeGreaterThan(0)
    expect(screen.getByRole('link', { name: '查看 X 原帖' })).toHaveAttribute('href', delivery.x_post_url)
    expect(screen.getByRole('link', { name: '查看 Telegram 消息' })).toHaveAttribute('href', delivery.telegram_message_url)
    fetchMock.mockResolvedValueOnce(jsonResponse({ items: [], next_cursor: null }))
    await userEvent.setup().type(screen.getByRole('searchbox', { name: '搜索投递记录' }), '不存在的正文{Enter}')
    expect(await screen.findByText('没有匹配的投递记录')).toBeInTheDocument()
    expect(screen.queryByRole('complementary', { name: '投递详情' })).not.toBeInTheDocument()
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/workspaces/workspace-1/deliveries/page', expect.objectContaining({ credentials: 'include' }))
  })

  it('不确定投递需要人工确认后才能标记已发送', async () => {
    const uncertain = {
      ...delivery,
      status: 'uncertain',
      telegram_message_id: null,
      telegram_message_url: null,
      last_error_code: 'telegram_network_uncertain',
      error_message: '网络中断，无法确认 Telegram 是否已收到消息',
      can_confirm_sent: true,
      can_retry: true,
    }
    const resolved = { ...uncertain, status: 'sent', can_confirm_sent: false, can_retry: false, review_action: 'confirm_sent' }
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) return jsonResponse(session)
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available', mode: 'authenticated_dashboard', external_delivery: 'available' })
      if (path.endsWith('/api/v1/workspaces/workspace-1/deliveries/delivery-1/review') && init?.method === 'POST') return jsonResponse(resolved)
      if (path.endsWith('/api/v1/workspaces/workspace-1/deliveries/page')) return jsonResponse({ items: [uncertain], next_cursor: null })
      throw new Error(`Unexpected request: ${path}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()
    renderApp('/deliveries')

    await user.click(await screen.findByRole('button', { name: '确认已发送' }))
    expect(screen.getByRole('dialog', { name: '确认消息已经发送？' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '标记为已发送' }))

    expect(await screen.findByText('投递已标记为发送成功。')).toBeInTheDocument()
    const reviewCall = fetchMock.mock.calls.find(([input, init]) => String(input).endsWith('/deliveries/delivery-1/review') && init?.method === 'POST')
    expect(reviewCall?.[1]?.body).toBe(JSON.stringify({ action: 'confirm_sent' }))
  })

  it('重新排队前必须勾选确认原消息未发送', async () => {
    const failed = {
      ...delivery,
      status: 'failed',
      telegram_message_id: null,
      telegram_message_url: null,
      last_error_code: 'telegram_400',
      error_message: 'Telegram 拒绝了消息内容',
      can_confirm_sent: false,
      can_retry: true,
    }
    const queued = { ...failed, status: 'queued', can_retry: false, review_action: 'retry' }
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) return jsonResponse(session)
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available', mode: 'authenticated_dashboard', external_delivery: 'available' })
      if (path.endsWith('/api/v1/workspaces/workspace-1/deliveries/delivery-1/review') && init?.method === 'POST') return jsonResponse(queued)
      if (path.endsWith('/api/v1/workspaces/workspace-1/deliveries/page')) return jsonResponse({ items: [failed], next_cursor: null })
      throw new Error(`Unexpected request: ${path}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()
    renderApp('/deliveries')

    await user.click(await screen.findByRole('button', { name: '确认未发送并重试' }))
    const submit = screen.getByRole('button', { name: '重新排队' })
    expect(submit).toBeDisabled()
    await user.click(screen.getByRole('checkbox', { name: '我已确认原消息没有发送' }))
    await user.click(submit)

    expect(await screen.findByText('投递已重新排队。')).toBeInTheDocument()
    const reviewCall = fetchMock.mock.calls.find(([input, init]) => String(input).endsWith('/deliveries/delivery-1/review') && init?.method === 'POST')
    expect(reviewCall?.[1]?.body).toBe(JSON.stringify({ action: 'retry', confirm_original_not_sent: true }))
  })
})


it('等待邀请的新用户可阅读教程，仍无业务入口且不产生业务请求', async () => {
  const user = userEvent.setup()
  const pending: AuthSession = {
    ...session,
    user: { ...session.user, is_platform_owner: false, account_role: 'pending' },
    workspaces: [], current_workspace: null,
  }
  const fetch = vi.fn(async () => jsonResponse(pending))
  vi.stubGlobal('fetch', fetch)
  renderApp('/rules')
  await screen.findByRole('heading', { name: '欢迎，开始你的第一条转发' })
  expect(screen.getByText('Papervane')).toBeInTheDocument()
  expect(screen.queryByText(/RelayDesk/i)).not.toBeInTheDocument()
  const outerSummary = screen.getByText('接入准备与 X API 指南')
  await user.click(outerSummary)
  expect(outerSummary.closest('details')).toHaveAttribute('open')
  const innerGuide = screen.getByText('X API 新手图文教程').closest('details')
  expect(innerGuide).toHaveAttribute('open')
  expect(screen.getByRole('heading', { name: '创建应用' })).toBeInTheDocument()
  expect(screen.getByRole('heading', { name: '复制 Bearer Token' })).toBeInTheDocument()
  expect(screen.getByRole('heading', { name: '粘贴并保存' })).toBeInTheDocument()
  expect(screen.getByRole('textbox', { name: '空间开通码' })).toBeEnabled()
  expect(screen.queryByRole('navigation')).not.toBeInTheDocument()
  expect(screen.queryByRole('link', { name: '转发' })).not.toBeInTheDocument()
  expect(screen.queryByLabelText('Bearer Token')).not.toBeInTheDocument()
  expect(fetch).toHaveBeenCalledTimes(1)
  expect(fetch).toHaveBeenCalledWith('/api/v1/auth/me', expect.any(Object))
})


describe('操作提示的阅读时间', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) return jsonResponse(session)
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available' })
      if (path.endsWith('/x-sources/source-1') && init?.method === 'PATCH') return jsonResponse(source)
      if (path.endsWith('/x-sources')) return jsonResponse([source])
      throw new Error(`Unexpected request: ${path}`)
    }))
  })

  it('连续操作为最新提示保留完整阅读时间，离开页面后不残留定时任务', async () => {
    const view = renderApp('/sources')
    const verify = await screen.findByRole('button', { name: '停用 @openai' })
    vi.useFakeTimers()
    await act(async () => { fireEvent.click(verify) })
    expect(screen.getByRole('status')).toHaveTextContent('X 来源已启用。')
    await act(async () => { vi.advanceTimersByTime(2000) })
    await act(async () => { fireEvent.click(verify) })
    await act(async () => { vi.advanceTimersByTime(1201) })
    expect(screen.getByRole('status')).toHaveTextContent('X 来源已启用。')
    await act(async () => { vi.advanceTimersByTime(1998) })
    expect(screen.getByRole('status')).toBeInTheDocument()
    await act(async () => { vi.advanceTimersByTime(1) })
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    await act(async () => { fireEvent.click(verify) })
    expect(screen.getByRole('status')).toBeInTheDocument()
    view.unmount()
    await act(async () => { vi.advanceTimersToNextFrame() })
    expect(vi.getTimerCount()).toBe(0)
    await act(async () => { vi.advanceTimersByTime(10_000) })
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })

  it('鼠标停留和键盘聚焦时暂停，两个阅读状态都结束后才继续倒计时', async () => {
    renderApp('/sources')
    const verify = await screen.findByRole('button', { name: '停用 @openai' })
    vi.useFakeTimers()
    await act(async () => { fireEvent.click(verify) })
    const toast = screen.getByRole('status')
    await act(async () => { vi.advanceTimersByTime(1000) })
    fireEvent.mouseEnter(toast)
    const dismiss = screen.getByRole('button', { name: '关闭提示' })
    act(() => { dismiss.focus() })
    await act(async () => { vi.advanceTimersByTime(5000) })
    expect(toast).toBeVisible()
    fireEvent.mouseLeave(toast)
    await act(async () => { vi.advanceTimersByTime(5000) })
    expect(toast).toBeVisible()
    act(() => { verify.focus() })
    await act(async () => { vi.advanceTimersByTime(3199) })
    expect(toast).toBeVisible()
    await act(async () => { vi.advanceTimersByTime(1) })
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    await act(async () => { fireEvent.click(verify) })
    fireEvent.mouseEnter(screen.getByRole('status'))
    fireEvent.click(screen.getByRole('button', { name: '关闭提示' }))
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    await act(async () => { fireEvent.click(verify) })
    await act(async () => { vi.advanceTimersByTime(3200) })
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })
})

it('保存设置后上下文保存按钮收起，关闭提示把焦点放回可用表单区域', async () => {
  const settings = { name: '原空间名称', timezone: 'Asia/Shanghai' }
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input)
    if (path.endsWith('/api/v1/auth/me')) return jsonResponse(session)
    if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available' })
    if (path.endsWith('/template')) return jsonResponse({ layout: 'auto' })
    if (path.endsWith('/x-credential')) return jsonResponse({ configured: false, updated_at: null })
    if (path.endsWith('/settings')) {
      const payload = init?.method === 'PATCH' && typeof init.body === 'string'
        ? (JSON.parse(init.body) as { name: string; timezone: string })
        : settings
      return jsonResponse(payload)
    }
    throw new Error(`Unexpected request: ${path}`)
  }))
  const user = userEvent.setup()
  renderApp('/settings')
  const name = await screen.findByRole('textbox', { name: '工作空间名称' })
  await user.clear(name)
  await user.type(name, '新空间名称')
  const save = screen.getByRole('button', { name: '保存' })
  await user.click(save)
  expect(await screen.findByRole('status')).toHaveTextContent('空间名称已保存。')
  expect(screen.queryByRole('button', { name: '保存' })).not.toBeInTheDocument()
  const dismiss = screen.getByRole('button', { name: '关闭提示' })
  act(() => { dismiss.focus() })
  await user.keyboard('{Enter}')
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
  expect(document.activeElement?.closest('[hidden], [inert], .toast')).toBeNull()
  expect(document.activeElement === name || document.activeElement === document.getElementById('main-content')).toBe(true)
  expect(screen.getByRole('textbox', { name: '工作空间名称' })).toHaveValue('新空间名称')
  vi.useFakeTimers()
  fireEvent.change(name, { target: { value: '下一次名称' } })
  const nextSave = screen.getByRole('button', { name: '保存' })
  await act(async () => { fireEvent.click(nextSave) })
  expect(screen.getByRole('status')).toBeVisible()
  const timezone = screen.getByRole('button', { name: /时区/ })
  act(() => { timezone.focus() })
  await act(async () => { vi.advanceTimersByTime(3200) })
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
  expect(timezone).toHaveFocus()
})

it('异步操作期间焦点回到 body，关闭提示仍聚焦主要内容', async () => {
  let resolveVerification!: (value: Response) => void
  const verification = new Promise<Response>(resolve => { resolveVerification = resolve })
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input)
    if (path.endsWith('/api/v1/auth/me')) return jsonResponse(session)
    if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available' })
    if (path.endsWith('/x-sources/source-1') && init?.method === 'PATCH') return verification
    if (path.endsWith('/x-sources')) return jsonResponse([source])
    throw new Error(`Unexpected request: ${path}`)
  }))
  renderApp('/sources')
  const verify = await screen.findByRole('button', { name: '停用 @openai' })
  expect(document.body).toHaveFocus()
  fireEvent.click(verify)
  expect(document.body).toHaveFocus()
  await act(async () => { resolveVerification(jsonResponse(source)) })
  const close = await screen.findByRole('button', { name: '关闭提示' })
  act(() => { close.focus(); close.blur() })
  expect(document.body).toHaveFocus()
  fireEvent.click(close)
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
  expect(document.getElementById('main-content')).toHaveFocus()
})

describe('Daylight 共享基础组件', () => {
  it('StatusBadge 支持柔底胶囊与点加文字两种克制变体', () => {
    const { container, rerender } = render(<StatusBadge tone="success">运行正常</StatusBadge>)
    const badge = screen.getByText('运行正常').closest('.status-badge')
    expect(badge).toHaveClass('status-success')
    expect(container.querySelector('svg[data-icon="check"]')).not.toBeNull()

    rerender(<StatusBadge tone="warning" variant="dot">限流中</StatusBadge>)
    const dotBadge = screen.getByText('限流中').closest('.status-badge')
    expect(dotBadge).toHaveClass('status-warning', 'status-badge-dot')
    expect(container.querySelector('.status-dot')).not.toBeNull()
  })

  it('ResourceState 加载、错误重试与空状态提供毛玻璃容器与可访问反馈', () => {
    const retry = vi.fn()
    const { rerender } = render(<ResourceLoading label="正在读取…" />)
    expect(screen.getByText('正在读取…').closest('.glass-panel')).not.toBeNull()

    rerender(<ResourceError message="网络异常" retry={retry} />)
    expect(screen.getByRole('alert')).toHaveTextContent('网络异常')
    fireEvent.click(screen.getByRole('button', { name: '重新加载' }))
    expect(retry).toHaveBeenCalledOnce()

    rerender(<ResourceEmpty title="还没有记录" description="稍后再来看看。" action={<button type="button">去创建</button>} />)
    expect(screen.getByRole('heading', { name: '还没有记录' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '去创建' })).toBeInTheDocument()
  })

  it('PageHeader 支持大标题、可选描述与操作区，且无需眉标也能渲染', () => {
    render(<PageHeader title="转发规则" description="管理来源到频道的规则" actions={<button type="button">新建</button>} />)
    expect(screen.getByRole('heading', { level: 1, name: '转发规则' })).toBeInTheDocument()
    expect(screen.getByText('管理来源到频道的规则')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '新建' })).toBeInTheDocument()
  })

  it.each(['viewer', 'operator'] as const)('%s 角色隐藏移动端新建规则浮球入口，/templates 重定向至设置格式区并高亮设置', async (role) => {
    const restrictedWorkspace = { id: 'workspace-1', name: '本地用户的工作空间', role }
    const restrictedSession: AuthSession = {
      ...session,
      workspaces: [restrictedWorkspace],
      current_workspace: restrictedWorkspace,
    }
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) return jsonResponse(restrictedSession)
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available' })
      const resource = resourceResponse(path)
      if (resource) return resource
      throw new Error(`Unexpected request: ${path}`)
    }))
    const desktopView = renderApp('/templates')
    await waitFor(() => expect(desktopView.router.state.location.pathname + desktopView.router.state.location.hash).toBe('/settings#format'))
    expect(await screen.findByRole('heading', { name: '设置' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '设置' })).toHaveAttribute('aria-current', 'page')
    expect(screen.queryByRole('link', { name: '新建规则' })).not.toBeInTheDocument()
    desktopView.unmount()

    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: query === '(max-width: 760px)',
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }))
    renderApp('/settings')
    expect(await screen.findByRole('heading', { name: '设置' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: '新建规则' })).not.toBeInTheDocument()
  })

  it('admin 角色桌面端使用侧边栏与规则页新建按钮，移动端展示独立液态玻璃新建浮球', async () => {
    const adminWorkspace = { id: 'workspace-1', name: '本地用户的工作空间', role: 'admin' as const }
    const adminSession: AuthSession = {
      ...session,
      workspaces: [adminWorkspace],
      current_workspace: adminWorkspace,
    }
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) return jsonResponse(adminSession)
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available' })
      const resource = resourceResponse(path)
      if (resource) return resource
      throw new Error(`Unexpected request: ${path}`)
    }))
    const desktopSettings = renderApp('/templates')
    await waitFor(() => expect(desktopSettings.router.state.location.pathname + desktopSettings.router.state.location.hash).toBe('/settings#format'))
    expect(await screen.findByRole('heading', { name: '设置' })).toBeInTheDocument()
    expect(desktopSettings.container.querySelector('aside.macos-sidebar')).not.toBeNull()
    expect(desktopSettings.container.querySelector('header.topbar')).toBeNull()
    expect(screen.queryByRole('link', { name: '新建规则' })).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: '设置' })).toHaveAttribute('aria-current', 'page')
    desktopSettings.unmount()

    const desktopRules = renderApp('/rules')
    await screen.findByRole('heading', { name: '转发' })
    expect(screen.getByRole('link', { name: '转发' })).toHaveAttribute('aria-current', 'page')
    expect(screen.getByRole('button', { name: '新建规则' })).toBeEnabled()
    expect(screen.queryByRole('link', { name: '新建规则' })).not.toBeInTheDocument()
    desktopRules.unmount()

    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: query === '(max-width: 760px)',
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }))
    const mobileView = renderApp('/settings')
    expect(await screen.findByRole('heading', { name: '设置' })).toBeInTheDocument()
    const fabOrb = screen.getByRole('link', { name: '新建规则' })
    expect(fabOrb).toHaveAttribute('href', '/?new=1')
    expect(fabOrb).toHaveClass('mobile-fab-orb')
    expect(mobileView.container.querySelector('aside.macos-sidebar')).toBeNull()
  })

  it('App 将平台所有者身份、空间名称与开通码回调透传给设置页', async () => {
    const ownerSession: AuthSession = {
      ...session,
      user: { ...session.user, is_platform_admin: true, is_platform_owner: true },
    }
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      if (path.endsWith('/api/v1/auth/me')) return jsonResponse(ownerSession)
      if (path.endsWith('/api/v1/system/status')) return jsonResponse({ service: 'api', status: 'available', x_credentials_required: false })
      if (path.endsWith('/settings')) return jsonResponse({ name: '本地用户的工作空间', timezone: 'Asia/Shanghai' })
      if (path.endsWith('/template')) return jsonResponse({ layout: 'auto' })
      if (path.endsWith('/x-credential')) return jsonResponse({ configured: false, updated_at: null, required: false, mode: 'no_api_public', provider: 'fxtwitter' })
      throw new Error(`Unexpected request: ${path}`)
    }))
    renderApp('/settings')
    await screen.findByRole('heading', { name: '设置' })
    const main = document.getElementById('main-content')!
    expect(await within(main).findByRole('link', { name: /平台管理/ })).toHaveAttribute('href', '/admin')
    expect(screen.getByText('空间「本地用户的工作空间」')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /使用空间开通码/ })).toBeInTheDocument()
  })
})
