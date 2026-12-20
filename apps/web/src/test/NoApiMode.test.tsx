import { fireEvent, render, screen, within } from '@testing-library/react'
import { createMemoryRouter, MemoryRouter, RouterProvider } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import App from '../App'
import { PlatformTelemetryPanel } from '../components/PlatformTelemetryPanel'
import { StatusBadge } from '../components/StatusBadge'
import { WorkspaceXCredentialPanel } from '../components/WorkspaceXCredentialPanel'
import type {
  AuthSession,
  PlatformTelemetry,
  SystemStatus,
  WorkspaceOverview,
  WorkspaceXCredentialStatus,
} from '../lib/api'
import { RulesPage } from '../pages/RulesPage'
import { SettingsPage } from '../pages/SettingsPage'
import { SourcesPage } from '../pages/SourcesPage'

const respond = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })

const baseOverview: WorkspaceOverview = {
  timezone: 'Asia/Shanghai',
  day: '2026-10-16',
  day_start: '2026-10-15T16:00:00Z',
  day_end: '2026-10-16T16:00:00Z',
  sent_today: 0,
  sent_without_time: 0,
  delivery_counts: { queued: 0, processing: 0, sent: 0, failed: 0, skipped: 0, uncertain: 0 },
  recent_deliveries: [],
  attention_deliveries: [],
  services: {
    scope: 'shared_platform_processes',
    observed_at: '2026-10-16T00:15:00Z',
    collector: 'polling',
    worker: 'fresh',
  },
}

const baseTelemetry: PlatformTelemetry = {
  observed_at: '2026-10-15T11:00:00Z',
  collector: { availability: 'fresh', instances_truncated: false, instances: [] },
  worker: { availability: 'fresh', instances_truncated: false, instances: [] },
  alerts: {
    status: 'ok',
    checks: {
      stream: 'ok',
      worker: 'ok',
      queue: 'ok',
      channel_failures: 'ok',
      source_invalid: 'ok',
      channel_permission_lost: 'ok',
      x_credentials: 'not_required',
      telegram_credentials: 'ok',
    },
    items: [],
    truncated: false,
  },
  x_requests: {
    status: 'ok',
    window_start: '2026-10-15T00:00:00Z',
    window_end: '2026-10-16T00:00:00Z',
    observed_attempts: 5,
    http_errors: 0,
    network_errors: 0,
    scope: 'instrumented_api_and_collector',
    completeness: 'best_effort',
    billing_usage: null,
  },
  queue: {
    status: 'ok',
    unread: 0,
    pending: 0,
    retained: 2,
    observed_at: '2026-10-15T11:00:00Z',
  },
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('免推特 API 模式与官方 API 兼容体验', () => {
  it('API 类型支持 system/status 与 x-credential 新增可选字段', () => {
    const status: SystemStatus = {
      service: 'api',
      status: 'available',
      mode: 'authenticated_dashboard',
      external_delivery: 'available',
      x_collector_provider: 'fxtwitter',
      x_credentials_required: false,
    }
    const cred: WorkspaceXCredentialStatus = {
      configured: false,
      updated_at: null,
      provider: 'fxtwitter',
      required: false,
      mode: 'no_api_public',
    }
    expect(status.x_collector_provider).toBe('fxtwitter')
    expect(status.x_credentials_required).toBe(false)
    expect(cred.required).toBe(false)
    expect(cred.mode).toBe('no_api_public')
  })

  it('首页在免 API 模式下跳过必填 X 凭证步骤，不触发缺凭证待处理告警', async () => {
    const cred: WorkspaceXCredentialStatus = {
      configured: false,
      updated_at: null,
      provider: 'fxtwitter',
      required: false,
      mode: 'no_api_public',
    }
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/overview')) return respond(baseOverview)
        if (url.endsWith('/x-credential')) return respond(cred)
        return respond([])
      }),
    )

    render(
      <MemoryRouter>
        <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
      </MemoryRouter>,
    )

    expect(await screen.findByRole('heading', { name: '开始配置' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /配置 X 凭证/ })).not.toBeInTheDocument()
    expect(screen.queryByText(/需配置 X 凭证/)).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: /绑定 Telegram 频道/ })).toHaveAttribute('href', '/channels?connect=1')
    expect(screen.getByRole('button', { name: /新建第一条转发规则/ })).toBeInTheDocument()

    const statusRegion = screen.getByRole('region', { name: '运行状态' })
    expect(within(statusRegion).getByText('待配置')).toBeInTheDocument()
    expect(within(statusRegion).queryByText('需检查')).not.toBeInTheDocument()
  })

  it('首页在免 API 模式下绑定频道后可直接新建规则并内联添加 X 账号，无需官方 API 凭证', async () => {
    const cred: WorkspaceXCredentialStatus = {
      configured: false,
      updated_at: null,
      provider: 'rss',
      required: false,
      mode: 'no_api_rss',
    }
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/overview')) return respond(baseOverview)
        if (url.endsWith('/channels')) {
          return respond([{ id: 'c1', title: '测试频道', status: 'active', bot_can_post: true }])
        }
        if (url.endsWith('/x-credential')) return respond(cred)
        return respond([])
      }),
    )

    render(
      <MemoryRouter>
        <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
      </MemoryRouter>,
    )

    expect(await screen.findByRole('heading', { name: '开始配置' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /配置 X 凭证/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /绑定 Telegram 频道/ })).not.toBeInTheDocument()
    expect(screen.queryByText(/完成官方 API 验证/)).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /新建第一条转发规则/ }))
    const dialog = screen.getByRole('dialog', { name: '新建转发规则' })
    expect(within(dialog).getByLabelText('添加 X 账号用户名')).toBeInTheDocument()
  })

  it.each([true, undefined])(
    '首页在 required=%s 时保持官方 API 凭证引导与待处理告警向后兼容',
    async (required) => {
      const cred: WorkspaceXCredentialStatus =
        required === undefined
          ? { configured: false, updated_at: null }
          : { configured: false, updated_at: null, provider: 'x_api', required: true, mode: 'official_api' }
      vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL) => {
          const url = String(input)
          if (url.endsWith('/overview')) {
            return respond({
              ...baseOverview,
              services: { ...baseOverview.services, collector: 'connected' },
            })
          }
          if (url.endsWith('/x-credential')) return respond(cred)
          return respond([])
        }),
      )

      render(
        <MemoryRouter>
          <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
        </MemoryRouter>,
      )

      const setupHeading = await screen.findByRole('heading', { name: '开始配置' })
      expect(within(setupHeading.closest('section')!).getByRole('link', { name: /配置 X 凭证/ })).toHaveAttribute(
        'href',
        '/settings#x-credential',
      )
      const statusRegion = screen.getByRole('region', { name: '运行状态' })
      expect(within(statusRegion).getByRole('link', { name: /1 项待处理.*需配置 X 凭证/ })).toHaveAttribute(
        'href',
        '/settings#x-credential',
      )
    },
  )

  it('设置页在免 API 模式下展示「免 API 采集」状态，并通过 #x-credential 打开可选凭证诊断抽屉', async () => {
    const cred: WorkspaceXCredentialStatus = {
      configured: false,
      updated_at: null,
      provider: 'fxtwitter',
      required: false,
      mode: 'no_api_public',
    }
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/settings')) return respond({ id: 'w', name: '免 API 空间', timezone: 'Asia/Shanghai' })
        if (url.endsWith('/template')) return respond({ layout: 'auto' })
        if (url.endsWith('/x-credential')) return respond(cred)
        return respond([])
      }),
    )

    const baseView = render(
      <MemoryRouter initialEntries={['/settings']}>
        <SettingsPage workspaceId="w" role="owner" notify={vi.fn()} onSaved={vi.fn()} onDeleted={vi.fn()} />
      </MemoryRouter>,
    )

    const diagRow = await screen.findByRole('button', { name: /采集与系统诊断/ })
    expect(diagRow).toHaveTextContent('免 API 采集')
    baseView.unmount()

    render(
      <MemoryRouter initialEntries={['/settings#x-credential']}>
        <SettingsPage workspaceId="w" role="owner" notify={vi.fn()} onSaved={vi.fn()} onDeleted={vi.fn()} />
      </MemoryRouter>,
    )

    const dialog = await screen.findByRole('dialog')
    expect(await within(dialog).findByText('免推特 API 采集')).toBeInTheDocument()
    expect(within(dialog).getByText('已启用')).toBeInTheDocument()
    expect(within(dialog).getByText('官方 X API 凭证').closest('details')).not.toHaveAttribute('open')
  })

  it('来源页与空状态使用中性准确描述，不再误导必须使用官方 API 或空间凭证', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => respond([])))
    render(
      <MemoryRouter>
        <SourcesPage workspaceId="w" role="owner" notify={vi.fn()} />
      </MemoryRouter>,
    )

    expect(await screen.findByText('添加公开 X 用户名后，系统会自动验证账号并准备采集。')).toBeInTheDocument()
    expect(screen.queryByText(/使用当前空间的 X 凭证验证/)).not.toBeInTheDocument()
    expect(screen.queryByText(/系统会使用官方 API 验证账号/)).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '添加 X 账号' }))
    const dialog = screen.getByRole('dialog')
    expect(dialog).not.toHaveTextContent('提交后会调用 X 官方 API 验证')
    expect(dialog).toHaveTextContent('自动验证该公开账号是否有效')
  })

  it('凭证面板在免 API 模式下标明可选配置，并将开发者教程收纳为可选参考', async () => {
    const cred: WorkspaceXCredentialStatus = {
      configured: false,
      updated_at: null,
      provider: 'fxtwitter',
      required: false,
      mode: 'no_api_public',
    }
    vi.stubGlobal('fetch', vi.fn(async () => respond(cred)))

    render(
      <MemoryRouter>
        <WorkspaceXCredentialPanel workspaceId="w" role="owner" notify={vi.fn()} />
      </MemoryRouter>,
    )

    expect(await screen.findByText(/无需填写凭证。当前固定使用公开来源，保存凭证不会切换到官方 X API/)).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: '采集方式' })).toBeInTheDocument()
    expect(screen.getByText('免推特 API 采集')).toBeInTheDocument()
    expect(screen.getByText('已启用')).toBeInTheDocument()
    expect(screen.getByText('尚未配置凭证')).toBeInTheDocument()
    expect(screen.queryByText(/未配置时不能采集新内容/)).not.toBeInTheDocument()
    const optionalSummary = screen.getByText('官方 X API 凭证')
    const optionalDetails = optionalSummary.closest('details')
    expect(optionalDetails).not.toBeNull()
    expect(optionalDetails).not.toHaveAttribute('open')
    const optionalGuideSummary = screen.getByText(/可选参考/)
    const guideDetails = optionalGuideSummary.closest('details')
    expect(guideDetails).not.toBeNull()
    expect(guideDetails).not.toHaveAttribute('open')
    fireEvent.click(optionalSummary)
    expect(screen.getByLabelText('Bearer Token（可选）')).toBeInTheDocument()
  })

  it('凭证面板在免 API 模式移除官方凭证时说明将回退免 API 模式', async () => {
    const cred: WorkspaceXCredentialStatus = {
      configured: true,
      updated_at: '2026-10-16T04:00:00Z',
      provider: 'auto',
      required: false,
      mode: 'hybrid',
    }
    vi.stubGlobal('fetch', vi.fn(async () => respond(cred)))

    render(
      <MemoryRouter>
        <WorkspaceXCredentialPanel workspaceId="w" role="owner" notify={vi.fn()} />
      </MemoryRouter>,
    )

    expect(await screen.findByText(/保存有效凭证后会优先使用官方 X API，可能产生费用/)).toBeVisible()
    fireEvent.click(await screen.findByRole('button', { name: '移除凭证…' }))
    const dialog = screen.getByRole('dialog')
    expect(dialog).toHaveTextContent(/回退.*免推特 API 采集模式/)
    expect(dialog).not.toHaveTextContent('无法使用该凭证采集新内容')
  })

  it('凭证面板在 required=true 时保持原有必填文案与教程展示', async () => {
    const cred: WorkspaceXCredentialStatus = {
      configured: false,
      updated_at: null,
      provider: 'x_api',
      required: true,
      mode: 'official_api',
    }
    vi.stubGlobal('fetch', vi.fn(async () => respond(cred)))

    render(
      <MemoryRouter>
        <WorkspaceXCredentialPanel workspaceId="w" role="owner" notify={vi.fn()} />
      </MemoryRouter>,
    )

    expect(await screen.findByText('尚未配置凭证')).toBeInTheDocument()
    expect(screen.getByText(/未配置时不能采集新内容/)).toBeInTheDocument()
    expect(screen.getByText('X API 新手图文教程')).toBeInTheDocument()
  })

  it('平台监控对 polling 模式采集实例展示免 API 轮询状态与最近轮询完成时间，不误报流未连接', async () => {
    const value: PlatformTelemetry = {
      ...baseTelemetry,
      collector: {
        availability: 'fresh',
        instances_truncated: false,
        instances: [
          {
            instance_id: 'poll-collector-1',
            started_at: '2026-10-15T10:00:00Z',
            last_heartbeat_at: '2026-10-15T10:59:50Z',
            phase: 'polling',
            stream_status: 'disconnected',
            stream_connected_at: null,
            last_stream_activity_at: null,
            last_keepalive_at: null,
            last_error: null,
            collector_mode: 'polling',
            last_poll_completed_at: '2026-10-15T10:59:30Z',
          },
        ],
      },
    }
    vi.stubGlobal('fetch', vi.fn(async () => respond(value)))

    render(<PlatformTelemetryPanel timezone="UTC" />)

    expect(await screen.findByText('免 API 轮询模式')).toBeInTheDocument()
    expect(screen.getByText('免 API 轮询模式').closest('.status-badge')).toHaveClass('status-info')
    expect(screen.getByText('最近轮询完成').parentElement).toHaveTextContent('10:59:30')
    expect(screen.getByText('启动时间').parentElement).toHaveTextContent('10:00:00')
    expect(screen.queryByText('当前未连接')).not.toBeInTheDocument()
    expect(screen.queryByText('最近流心跳')).not.toBeInTheDocument()
    expect(document.querySelector('ul.operational-alerts')).toBeNull()
  })

  it('平台监控对尚未完成首次轮询的 polling 实例展示“尚未完成”，混合模式兼容并存', async () => {
    const value: PlatformTelemetry = {
      ...baseTelemetry,
      collector: {
        availability: 'fresh',
        instances_truncated: false,
        instances: [
          {
            instance_id: 'poll-collector-new',
            started_at: '2026-10-15T10:59:00Z',
            last_heartbeat_at: '2026-10-15T10:59:50Z',
            phase: 'starting',
            stream_status: 'disconnected',
            stream_connected_at: null,
            last_stream_activity_at: null,
            last_keepalive_at: null,
            last_error: null,
            collector_mode: 'polling',
            last_poll_completed_at: null,
          },
          {
            instance_id: 'stream-collector-1',
            started_at: '2026-10-15T10:00:00Z',
            last_heartbeat_at: '2026-10-15T10:59:55Z',
            phase: 'streaming',
            stream_status: 'connected',
            stream_connected_at: '2026-10-15T10:00:05Z',
            last_stream_activity_at: '2026-10-15T10:59:45Z',
            last_keepalive_at: '2026-10-15T10:59:40Z',
            last_error: null,
            collector_mode: 'stream',
          },
        ],
      },
    }
    vi.stubGlobal('fetch', vi.fn(async () => respond(value)))

    render(<PlatformTelemetryPanel timezone="UTC" />)

    expect(await screen.findByText('免 API 轮询模式')).toBeInTheDocument()
    expect(screen.getByText('最近轮询完成').parentElement).toHaveTextContent('尚未完成')
    expect(screen.getByText('连接有活动')).toBeInTheDocument()
    expect(screen.getByText('最近流心跳').parentElement).toHaveTextContent('10:59:40')
  })

  it('平台监控对 polling 实例完成轮询后的 idle 阶段展示中文文案而非英文原词', async () => {
    const value: PlatformTelemetry = {
      ...baseTelemetry,
      collector: {
        availability: 'fresh',
        instances_truncated: false,
        instances: [
          {
            instance_id: 'poll-collector-idle',
            started_at: '2026-10-15T10:00:00Z',
            last_heartbeat_at: '2026-10-15T10:59:50Z',
            phase: 'idle',
            stream_status: 'disconnected',
            stream_connected_at: null,
            last_stream_activity_at: null,
            last_keepalive_at: null,
            last_error: null,
            collector_mode: 'polling',
            last_poll_completed_at: '2026-10-15T10:59:30Z',
          },
        ],
      },
    }
    vi.stubGlobal('fetch', vi.fn(async () => respond(value)))

    render(<PlatformTelemetryPanel timezone="UTC" />)

    expect(await screen.findByText('等待下次轮询')).toBeInTheDocument()
    expect(screen.getByText('免 API 轮询模式').closest('.status-badge')).toHaveClass('status-info')
    expect(screen.queryByText('idle')).not.toBeInTheDocument()
  })

  it('StatusBadge 支持 info 语义态并渲染 info 图标', () => {
    const { container } = render(<StatusBadge tone="info">免 API 采集</StatusBadge>)
    const badge = screen.getByText('免 API 采集').closest('.status-badge')
    expect(badge).toHaveClass('status-info')
    expect(container.querySelector('svg[data-icon="info"]')).not.toBeNull()
  })

  it('App 账户菜单在系统返回免 API 模式时展示轻提示标签，首页默认呈现无必填凭证的转发页', async () => {
    const session: AuthSession = {
      user: {
        id: 'u1',
        telegram_id: 1001,
        first_name: '测试',
        last_name: null,
        username: 'tester',
        photo_url: null,
        is_platform_admin: false,
      },
      workspaces: [{ id: 'w1', name: '测试空间', role: 'owner' }],
      current_workspace: { id: 'w1', name: '测试空间', role: 'owner' },
    }
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input)
        if (path.endsWith('/api/v1/auth/me')) return respond(session)
        if (path.endsWith('/api/v1/system/status')) {
          return respond({
            service: 'api',
            status: 'available',
            mode: 'authenticated_dashboard',
            external_delivery: 'available',
            x_collector_provider: 'fxtwitter',
            x_credentials_required: false,
          } satisfies SystemStatus)
        }
        if (path.endsWith('/overview')) return respond(baseOverview)
        if (path.endsWith('/x-credential')) {
          return respond({
            configured: false,
            updated_at: null,
            provider: 'fxtwitter',
            required: false,
            mode: 'no_api_public',
          } satisfies WorkspaceXCredentialStatus)
        }
        return respond([])
      }),
    )

    render(
      <RouterProvider
        router={createMemoryRouter([{ path: '*', element: <App /> }], { initialEntries: ['/'] })}
      />,
    )

    expect(await screen.findByRole('heading', { level: 1, name: '转发' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /配置 X 凭证/ })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '账户与工作空间' }))
    expect(await screen.findByText('免 API 采集')).toHaveClass('topbar-mode-tag')
  })

  it('App 无工作空间欢迎页在免 API 模式下展示可选官方 API 引导文案', async () => {
    const ownerWithoutWorkspace: AuthSession = {
      user: {
        id: 'owner-1',
        telegram_id: 2001,
        first_name: '平台',
        last_name: '所有者',
        username: 'owner',
        photo_url: null,
        is_platform_admin: true,
        is_platform_owner: true,
      },
      workspaces: [],
      current_workspace: null,
    }
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input)
        if (path.endsWith('/api/v1/auth/me')) return respond(ownerWithoutWorkspace)
        if (path.endsWith('/api/v1/system/status')) {
          return respond({
            service: 'api',
            status: 'available',
            mode: 'authenticated_dashboard',
            external_delivery: 'available',
            x_collector_provider: 'fxtwitter',
            x_credentials_required: false,
          } satisfies SystemStatus)
        }
        return respond({ detail: 'not mocked' }, 404)
      }),
    )

    render(
      <RouterProvider
        router={createMemoryRouter([{ path: '*', element: <App /> }], { initialEntries: ['/'] })}
      />,
    )

    expect(
      await screen.findByText('为自己或管理员开通空间，连接频道与 X 账号即可开始转发。'),
    ).toBeInTheDocument()
    expect(screen.getByText('官方 X API 接入指南（可选）')).toBeInTheDocument()
    expect(screen.queryByText(/再配置 X 凭证与转发规则/)).not.toBeInTheDocument()
  })
})
