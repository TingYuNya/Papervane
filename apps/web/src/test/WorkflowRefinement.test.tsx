import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { PlatformTelemetryPanel } from '../components/PlatformTelemetryPanel'
import { WorkspaceXCredentialPanel } from '../components/WorkspaceXCredentialPanel'
import type { PlatformTelemetry, WorkspaceOverview, WorkspaceXCredentialStatus } from '../lib/api'
import { ChannelsPage } from '../pages/ChannelsPage'
import { DeliveriesPage } from '../pages/DeliveriesPage'
import { RulesPage } from '../pages/RulesPage'
import { SettingsPage } from '../pages/SettingsPage'
import { SourcesPage } from '../pages/SourcesPage'

const respond = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })

const activeChannel = {
  id: 'c1',
  telegram_chat_id: -1001,
  username: 'chan1',
  title: '核心频道',
  timezone: 'Asia/Shanghai',
  bot_can_post: true,
  status: 'active',
  last_permission_checked_at: '2026-10-16T00:00:00Z',
  permission_lost_at: null,
  created_at: '2026-10-16T00:00:00Z',
  updated_at: '2026-10-16T00:00:00Z',
}

const activeSource = {
  id: 's1',
  x_user_id: '12345',
  username: 'openai',
  display_name: 'OpenAI',
  source_status: 'active',
  workspace_status: 'enabled',
  created_at: '2026-10-16T00:00:00Z',
  updated_at: '2026-10-16T00:00:00Z',
}

const activeRule = {
  id: 'r1',
  channel_id: 'c1',
  channel_title: '核心频道',
  x_source_id: 's1',
  x_source_username: 'openai',
  include_originals: true,
  include_quotes: true,
  include_replies: false,
  include_reposts: false,
  include_images: true,
  require_image: false,
  status: 'active',
  created_at: '2026-10-16T00:00:00Z',
  updated_at: '2026-10-16T00:00:00Z',
}

const overviewSummary: WorkspaceOverview = {
  timezone: 'Asia/Shanghai',
  day: '2026-10-16',
  day_start: '2026-10-15T16:00:00Z',
  day_end: '2026-10-16T16:00:00Z',
  sent_today: 3,
  sent_without_time: 0,
  delivery_counts: { queued: 0, processing: 0, sent: 3, failed: 0, skipped: 0, uncertain: 0 },
  recent_deliveries: [],
  attention_deliveries: [],
  services: {
    scope: 'shared_platform_processes',
    observed_at: '2026-10-16T00:15:00Z',
    collector: 'polling',
    worker: 'fresh',
  },
}

function LocationSearch() {
  return <output aria-label="当前地址查询">{useLocation().search}</output>
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('第 2 波交互提速、按钮层级与设置重构', () => {
  it('转发页首屏在无规则时展示开始配置引导，活跃空间提供精简运行状态条与一键刷新', async () => {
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
        if (url.endsWith('/overview')) return respond(overviewSummary)
        if (url.endsWith('/channels')) return respond([activeChannel])
        if (url.endsWith('/x-credential')) return respond(cred)
        return respond([])
      }),
    )

    const first = render(
      <MemoryRouter>
        <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
      </MemoryRouter>,
    )
    const initialStatus = await screen.findByRole('region', { name: '运行状态' })
    expect(within(initialStatus).getByText('待配置')).toBeInTheDocument()
    expect(within(initialStatus).getByRole('link', { name: /今日投递\s*3/ })).toHaveAttribute('href', '/deliveries')
    expect(screen.getByRole('heading', { name: '开始配置' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /新建第一条转发规则/ })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /配置 X 凭证/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /绑定 Telegram 频道/ })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /新建第一条转发规则/ }))
    expect(await screen.findByRole('dialog', { name: '新建转发规则' })).toBeVisible()
    first.unmount()

    let sentToday = 3
    const activeFetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/overview')) return respond({ ...overviewSummary, sent_today: sentToday })
      if (url.endsWith('/channels')) return respond([activeChannel])
      if (url.endsWith('/x-sources')) return respond([activeSource])
      if (url.endsWith('/subscriptions')) return respond([activeRule])
      if (url.endsWith('/x-credential')) return respond(cred)
      throw new Error(`unexpected ${url}`)
    })
    vi.stubGlobal('fetch', activeFetch)

    render(
      <MemoryRouter>
        <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
      </MemoryRouter>,
    )
    const activeStatus = await screen.findByRole('region', { name: '运行状态' })
    expect(activeStatus.querySelector('.rules-metric-pill')).toHaveTextContent(/^运行中\s*1$/)
    expect(within(activeStatus).getByRole('link', { name: /今日投递\s*3/ })).toHaveAttribute('href', '/deliveries')
    expect(screen.queryByRole('heading', { name: '开始配置' })).not.toBeInTheDocument()

    sentToday = 5
    fireEvent.click(screen.getByRole('button', { name: '刷新转发状态' }))
    expect(await within(activeStatus).findByRole('link', { name: /今日投递\s*5/ })).toBeInTheDocument()
  })

  it('来源页支持 ?new=1 直开添加弹窗，添加后展示一键创建规则直达条，卡片带创建规则入口且取消关注确认为 danger', async () => {
    const notify = vi.fn()
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) =>
        init?.method === 'POST' ? respond(activeSource, 201) : respond([]),
      ),
    )

    render(
      <MemoryRouter initialEntries={['/sources?new=1&keep=1']}>
        <SourcesPage workspaceId="w" role="owner" notify={notify} />
        <LocationSearch />
      </MemoryRouter>,
    )

    const dialog = await screen.findByRole('dialog', { name: '输入公开用户名' })
    expect(dialog).toBeVisible()
    fireEvent.change(within(dialog).getByLabelText('X 用户名'), { target: { value: '@openai' } })
    fireEvent.click(within(dialog).getByRole('button', { name: '验证并添加账号' }))

    const nextLink = await screen.findByRole('link', { name: '为其创建转发规则' })
    expect(nextLink).toHaveAttribute('href', '/rules?new=1&source=s1')
    await waitFor(() => expect(screen.getByLabelText('当前地址查询')).toHaveTextContent('?keep=1'))
    expect(screen.getByRole('link', { name: '为 @openai 创建转发规则' })).toHaveAttribute(
      'href',
      '/rules?new=1&source=s1',
    )

    fireEvent.click(screen.getByRole('button', { name: '关闭下一步提示' }))
    expect(screen.queryByRole('link', { name: '为其创建转发规则' })).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '取消关注 @openai' }))
    expect(screen.getByRole('button', { name: '确认取消关注' })).toHaveClass('danger')
  })

  it('规则页支持 ?new=1&source=s1 预选来源与唯一可用频道、Escape 无误判未保存、单频道隐藏多余复选框并支持重置筛选', async () => {
    const confirm = vi.spyOn(window, 'confirm')
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/channels')) return respond([activeChannel])
        if (url.endsWith('/x-sources')) return respond([activeSource])
        if (url.endsWith('/subscriptions')) return respond([activeRule])
        if (url.endsWith('/overview')) return respond(overviewSummary)
        if (url.endsWith('/x-credential')) {
          return respond({ configured: false, updated_at: null, required: false, mode: 'no_api_public' })
        }
        if (url.includes('/deliveries/page')) return respond({ items: [], next_cursor: null })
        throw new Error(url)
      }),
    )

    const user = userEvent.setup()
    render(
      <MemoryRouter initialEntries={['/rules?new=1&source=s1']}>
        <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
        <LocationSearch />
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getByRole('combobox', { name: 'X 账号' })).toHaveValue('s1'))
    expect(screen.getByRole('combobox', { name: '目标频道' })).toHaveValue('c1')
    expect(screen.queryByText('同时创建到其他频道')).not.toBeInTheDocument()
    expect(screen.queryByText(/X 凭证须可用/)).not.toBeInTheDocument()

    await user.keyboard('{Escape}')
    expect(confirm).not.toHaveBeenCalled()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByLabelText('当前地址查询')).toHaveTextContent('')

    await user.type(screen.getByRole('searchbox', { name: '搜索规则' }), 'missing')
    const reset = screen.getByRole('button', { name: '重置筛选' })
    await user.click(reset)
    expect(screen.getByRole('searchbox', { name: '搜索规则' })).toHaveValue('')
    expect(screen.queryByRole('button', { name: '重置筛选' })).not.toBeInTheDocument()
  })

  it('频道页支持 ?connect=1 直开绑定引导，采用整行详情跳转并附带新建规则入口', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/channel-connection')) return respond({ bot_url: 'https://t.me/relaydesk_bot' })
        return respond([activeChannel])
      }),
    )

    render(
      <MemoryRouter initialEntries={['/channels?connect=1']}>
        <ChannelsPage workspaceId="w" role="owner" notify={vi.fn()} />
        <LocationSearch />
      </MemoryRouter>,
    )

    expect(await screen.findByRole('dialog', { name: '在 Telegram Bot 中完成绑定' })).toBeVisible()
    expect(await screen.findByRole('link', { name: '在 Telegram 中打开 Bot' }))
      .toHaveAttribute('href', 'https://t.me/relaydesk_bot?start=connect_w')
    expect(screen.getByText('空间编号 w')).toBeVisible()
    expect(screen.getByText(/核对空间编号后点「绑定频道」/)).toBeVisible()
    expect(screen.queryByText(/\/connect/)).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '关闭' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(screen.getByLabelText('当前地址查询')).toHaveTextContent('')

    const detailLink = screen.getByRole('link', { name: '查看 核心频道 详情' })
    expect(detailLink).toHaveAttribute('href', '/channels?channel=c1')
    expect(screen.queryByText('管理频道')).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: '为 核心频道 新建规则' })).toHaveAttribute(
      'href',
      '/rules?new=1&channel=c1',
    )
  })

  it('设置页采用 3 分组列表、内联转发格式、时区抽屉与诊断入口', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/settings')) return respond({ name: '测试空间', timezone: 'Asia/Shanghai' })
        if (url.endsWith('/template')) return respond({ layout: 'auto' })
        if (url.endsWith('/x-credential')) {
          return respond({
            configured: false,
            updated_at: null,
            provider: 'fxtwitter',
            required: false,
            mode: 'no_api_public',
          } satisfies WorkspaceXCredentialStatus)
        }
        throw new Error(`unexpected ${url}`)
      }),
    )

    render(
      <MemoryRouter>
        <SettingsPage workspaceId="w" role="owner" notify={vi.fn()} onSaved={vi.fn()} onDeleted={vi.fn()} />
      </MemoryRouter>,
    )

    expect(await screen.findByRole('heading', { name: '转发' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: '协作' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: '高级与账户' })).toBeInTheDocument()
    const diagnosticsRow = screen.getByRole('button', { name: /采集与系统诊断/ })
    expect(diagnosticsRow).toHaveAttribute('id', 'x-credential')
    await waitFor(() => expect(diagnosticsRow).toHaveTextContent('免 API 采集'))

    const formatGroup = screen.getByRole('group', { name: '转发格式' })
    expect(within(formatGroup).getByRole('button', { name: '自动合并' })).toHaveAttribute('aria-pressed', 'true')
    expect(within(formatGroup).getByRole('button', { name: '正文优先' })).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByLabelText('转发格式预览')).toHaveTextContent('正文与附图合并发送')

    const nameInput = screen.getByLabelText('工作空间名称')
    expect(screen.queryByText('未保存更改')).not.toBeInTheDocument()
    fireEvent.change(nameInput, { target: { value: '新名称' } })
    expect(screen.getByText('未保存更改')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '撤销' }))
    expect(nameInput).toHaveValue('测试空间')
    expect(screen.queryByText('未保存更改')).not.toBeInTheDocument()

    const tzRow = screen.getByRole('button', { name: /时区/ })
    expect(tzRow).toHaveTextContent('北京时间')
    fireEvent.click(tzRow)
    const tzDialog = await screen.findByRole('dialog', { name: '选择时区' })
    const beijing = within(tzDialog).getByRole('button', { name: /北京时间/ })
    const utc = within(tzDialog).getByRole('button', { name: /^UTC/ })
    expect(beijing).toHaveAttribute('aria-pressed', 'true')
    expect(utc).toHaveAttribute('aria-pressed', 'false')
    expect(within(tzDialog).getByRole('button', { name: '保存' })).toBeDisabled()

    fireEvent.click(utc)
    expect(utc).toHaveAttribute('aria-pressed', 'true')
    expect(within(tzDialog).getByRole('button', { name: '保存' })).toBeEnabled()
  })

  it('凭证面板在免 API 模式下紧凑整合状态提示，清空使用 ghost、移除使用 danger', async () => {
    const cred: WorkspaceXCredentialStatus = {
      configured: true,
      updated_at: '2026-10-16T04:00:00Z',
      provider: 'auto',
      required: false,
      mode: 'hybrid',
    }
    vi.stubGlobal('fetch', vi.fn(async () => respond(cred)))

    const { container } = render(
      <MemoryRouter>
        <WorkspaceXCredentialPanel workspaceId="w" role="owner" notify={vi.fn()} />
      </MemoryRouter>,
    )

    await screen.findByText('已配置凭证')
    expect(container.querySelector('.credential-configured-row .status-badge')).toHaveTextContent('已配置凭证')
    expect(screen.getByRole('button', { name: '清空输入' })).toHaveClass('ghost')
    expect(screen.getByRole('button', { name: '移除凭证…' })).toHaveClass('danger')
  })

  it('投递记录定位筛选采用独立横幅，复制排查信息归入链接操作行；监控 idle 展示等待下次轮询', async () => {
    const record = {
      id: 'd1',
      status: 'failed',
      channel_id: 'c1',
      channel_title: '核心频道',
      channel_username: null,
      x_source_id: 's1',
      x_source_username: 'openai',
      x_source_display_name: 'OpenAI',
      x_post_id: '999',
      post_text: '示例正文',
      x_created_at: '2026-10-16T00:00:00Z',
      received_at: '2026-10-16T00:00:01Z',
      created_at: '2026-10-16T00:00:02Z',
      updated_at: '2026-10-16T00:00:03Z',
      enqueued_at: '2026-10-16T00:00:02Z',
      sent_at: null,
      is_reply: false,
      is_quote: false,
      is_repost: false,
      media_count: 0,
      include_images: true,
      attempt_count: 1,
      next_attempt_at: null,
      last_error_code: 'err',
      error_message: '投递失败示例',
      telegram_message_id: null,
      previous_telegram_message_id: null,
      x_post_url: 'https://x.com/openai/status/999',
      telegram_message_url: null,
      review_action: null,
      reviewed_by_user_id: null,
      reviewed_at: null,
      can_confirm_sent: false,
      can_retry: false,
    }
    vi.stubGlobal('fetch', vi.fn(async () => respond({ items: [record], next_cursor: null })))

    const { container, unmount } = render(
      <MemoryRouter initialEntries={['/deliveries?channel=c1']}>
        <DeliveriesPage workspaceId="w" role="viewer" timezone="UTC" notify={vi.fn()} />
      </MemoryRouter>,
    )

    const clearButton = await screen.findByRole('button', { name: '清除定位筛选' })
    expect(clearButton.closest('.filter-banner')).not.toBeNull()
    expect(clearButton).toHaveClass('ghost')
    const copyButton = screen.getByRole('button', { name: '复制排查信息' })
    expect(copyButton.closest('.delivery-links')).not.toBeNull()
    expect(container.querySelector('.delivery-links')).not.toBeNull()
    unmount()

    const telemetry: PlatformTelemetry = {
      observed_at: '2026-10-15T11:00:00Z',
      collector: {
        availability: 'fresh',
        instances_truncated: false,
        instances: [
          {
            instance_id: 'poll-idle',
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
        observed_attempts: 1,
        http_errors: 0,
        network_errors: 0,
        scope: 'instrumented_api_and_collector',
        completeness: 'best_effort',
        billing_usage: null,
      },
      queue: { status: 'ok', unread: 0, pending: 0, retained: 0, observed_at: '2026-10-15T11:00:00Z' },
    }
    vi.stubGlobal('fetch', vi.fn(async () => respond(telemetry)))
    render(<PlatformTelemetryPanel timezone="UTC" />)
    expect(await screen.findByText('等待下次轮询')).toBeInTheDocument()
  })
})
