import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { DeliveriesPage } from '../pages/DeliveriesPage'
import { RulesPage } from '../pages/RulesPage'

const record = {
  id: 'd',
  status: 'failed',
  x_source_id: 's',
  x_source_username: 'sample',
  x_source_display_name: '示例来源',
  x_post_id: '123',
  channel_id: 'c',
  channel_title: '合成频道',
  channel_username: null,
  post_text: '不应复制的正文',
  received_at: '2026-10-16T00:00:01',
  x_created_at: '2026-10-16T00:00:00Z',
  created_at: '2026-10-16T00:00:02Z',
  updated_at: '2026-10-16T00:10:00Z',
  enqueued_at: '2026-10-16T00:00:03Z',
  sent_at: '2026-10-16T00:00:06Z',
  is_reply: false,
  is_quote: false,
  is_repost: false,
  include_images: true,
  attempt_count: 2,
  next_attempt_at: null,
  media_count: 1,
  media: [{ type: 'photo', url: 'https://pbs.twimg.com/example.jpg', alt_text: '示例图片' }],
  error_message: 'Telegram 拒绝了消息内容',
  last_error_code: 'sensitive-raw-value',
  telegram_message_id: null,
  previous_telegram_message_id: null,
  x_post_url: 'https://x.com/sample/status/123',
  telegram_message_url: null,
  review_action: null,
  reviewed_by_user_id: null,
  reviewed_at: null,
  can_confirm_sent: false,
  can_retry: false,
}

const baseOverview = {
  timezone: 'Asia/Shanghai',
  day: '2026-10-16',
  sent_today: 7,
  sent_without_time: 2,
  delivery_counts: { queued: 0, processing: 0, sent: 7, failed: 0, skipped: 0, uncertain: 0 },
  recent_deliveries: [],
  attention_deliveries: [],
  services: { observed_at: '2026-10-16T00:15:00Z', collector: 'polling', worker: 'fresh' },
}

const respond = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it('首页在官方 API 模式未配置凭证和频道时展示开始配置清单，并直达凭证与频道入口', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/overview')) return respond(baseOverview)
      if (url.endsWith('/x-credential')) return respond({ configured: false, updated_at: null, required: true, mode: 'official_api' })
      return respond([])
    }),
  )

  render(
    <MemoryRouter>
      <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
    </MemoryRouter>,
  )

  expect(await screen.findByRole('heading', { name: '转发' })).toBeInTheDocument()
  const setupHeading = screen.getByRole('heading', { name: '开始配置' })
  const setupSection = setupHeading.closest('section')!
  expect(within(setupSection).getByRole('link', { name: /配置 X 凭证/ })).toHaveAttribute('href', '/settings#x-credential')
  expect(within(setupSection).getByRole('link', { name: /绑定 Telegram 频道/ })).toHaveAttribute('href', '/channels?connect=1')
  expect(within(setupSection).getByRole('button', { name: /新建第一条转发规则/ })).toBeInTheDocument()

  const statusRegion = screen.getByRole('region', { name: '运行状态' })
  expect(within(statusRegion).getByRole('link', { name: /1 项待处理.*需配置 X 凭证/ })).toHaveAttribute(
    'href',
    '/settings#x-credential',
  )
})

it('首页展示真实今日发送数与待排查入口，记录页顶部告警条联动服务诊断与失败筛选', async () => {
  const degradedOverview = {
    ...baseOverview,
    delivery_counts: { queued: 1, processing: 0, sent: 7, failed: 1, skipped: 0, uncertain: 0 },
    recent_deliveries: [record],
    attention_deliveries: [record],
    services: { observed_at: '2026-10-16T00:15:00Z', collector: 'unavailable', worker: 'never_observed' },
  }
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/overview')) return respond(degradedOverview)
      if (url.endsWith('/channels')) return respond([{ id: 'c', title: '合成频道', status: 'active', bot_can_post: true }])
      if (url.endsWith('/x-sources')) return respond([{ id: 's', username: 'sample', display_name: '示例来源', source_status: 'active', workspace_status: 'enabled' }])
      if (url.endsWith('/subscriptions')) {
        return respond([{ id: 'r', status: 'active', channel_id: 'c', channel_title: '合成频道', x_source_id: 's', x_source_username: 'sample', include_originals: true, include_quotes: false, include_replies: false, include_reposts: false, include_images: true }])
      }
      if (url.endsWith('/x-credential')) return respond({ configured: true, updated_at: '2026-10-16T00:00:00Z', required: false, mode: 'no_api_public' })
      return respond([])
    }),
  )

  const homeView = render(
    <MemoryRouter>
      <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
    </MemoryRouter>,
  )

  const statusRegion = await screen.findByRole('region', { name: '运行状态' })
  expect(within(statusRegion).getByRole('link', { name: /今日投递\s*7/ })).toHaveAttribute('href', '/deliveries')
  expect(within(statusRegion).getByRole('link', { name: /2 项待处理.*1 条发送失败/ })).toHaveAttribute(
    'href',
    '/deliveries?status=failed',
  )
  homeView.unmount()

  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/deliveries/page')) return respond({ items: [record], next_cursor: null })
      if (url.endsWith('/overview')) return respond(degradedOverview)
      if (url.endsWith('/channels')) return respond([{ id: 'c', title: '合成频道', status: 'active', bot_can_post: true }])
      return respond([])
    }),
  )

  const deliveriesView = render(
    <MemoryRouter>
      <DeliveriesPage workspaceId="w" role="owner" timezone="UTC" notify={vi.fn()} />
    </MemoryRouter>,
  )
  expect(await screen.findByRole('link', { name: /X 采集服务状态异常.*查看诊断/ })).toHaveAttribute(
    'href',
    '/settings#x-credential',
  )
  deliveriesView.unmount()

  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/deliveries/page')) return respond({ items: [record], next_cursor: null })
      if (url.endsWith('/overview')) {
        return respond({
          ...baseOverview,
          delivery_counts: { queued: 0, processing: 0, sent: 7, failed: 1, skipped: 0, uncertain: 0 },
        })
      }
      if (url.endsWith('/channels')) return respond([{ id: 'c', title: '合成频道', status: 'active', bot_can_post: true }])
      return respond([])
    }),
  )

  render(
    <MemoryRouter>
      <DeliveriesPage workspaceId="w" role="owner" timezone="UTC" notify={vi.fn()} />
    </MemoryRouter>,
  )
  expect(await screen.findByRole('link', { name: /1 条投递失败.*去排查/ })).toHaveAttribute(
    'href',
    '/deliveries?status=failed',
  )
})

it('详情展示实际发送完成与5秒耗时、折叠技术详情展示接收与入队时间，复制仅安全排查字段', async () => {
  const pageUrls: string[] = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/deliveries/page')) {
        pageUrls.push(url)
        return respond({ items: [record], next_cursor: null })
      }
      if (url.endsWith('/overview')) return respond(baseOverview)
      if (url.endsWith('/channels')) return respond([])
      return respond([])
    }),
  )
  const notify = vi.fn()
  const user = userEvent.setup()
  const write = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue()

  render(
    <MemoryRouter initialEntries={['/deliveries?delivery=d&channel=c']}>
      <DeliveriesPage workspaceId="w" role="viewer" timezone="UTC" notify={notify} />
    </MemoryRouter>,
  )

  expect(await screen.findByText('5 秒')).toBeInTheDocument()
  expect(screen.getByText('实际发送完成').parentElement).toHaveTextContent('00:00:06')
  const previewImg = screen.getByRole('img', { name: '示例图片' })
  expect(previewImg).toHaveAttribute('src', 'https://pbs.twimg.com/example.jpg')
  expect(previewImg).toHaveAttribute('referrerpolicy', 'no-referrer')
  expect(pageUrls[0]).toBe('/api/v1/workspaces/w/deliveries/page?channel_id=c&delivery_id=d')

  const techSummary = screen.getByText('技术详情')
  const techDetails = techSummary.closest('details')
  expect(techDetails).not.toBeNull()
  expect(techDetails).not.toHaveAttribute('open')
  await user.click(techSummary)
  expect(screen.getByText('首次接收入库').parentElement).toHaveTextContent('00:00:01')
  expect(screen.getByText('最近入队').parentElement).toHaveTextContent('00:00:03')

  await user.click(screen.getByRole('button', { name: '复制排查信息' }))
  expect(write).toHaveBeenCalledWith(expect.stringContaining('Telegram 拒绝了消息内容'))
  expect(write.mock.calls[0]?.[0]).not.toMatch(/不应复制|合成频道|sensitive/)
  expect(notify).toHaveBeenCalledWith(expect.stringContaining('已复制'))
})

it('旧记录不把更新时间当发送时间，剪贴板拒绝可读提示', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/deliveries/page')) return respond({ items: [{ ...record, sent_at: null }], next_cursor: null })
      if (url.endsWith('/overview')) return respond(baseOverview)
      return respond([])
    }),
  )
  const notify = vi.fn()
  const user = userEvent.setup()
  vi.spyOn(navigator.clipboard, 'writeText').mockRejectedValue(new Error('denied'))

  render(
    <MemoryRouter>
      <DeliveriesPage workspaceId="w" role="viewer" notify={notify} />
    </MemoryRouter>,
  )

  expect(await screen.findByText('暂无可确认时长')).toBeInTheDocument()
  expect(screen.getByText('实际发送完成').parentElement).toHaveTextContent('暂无可确认时间')
  await user.click(screen.getByRole('button', { name: '复制排查信息' }))
  expect(notify).toHaveBeenCalledWith('无法访问剪贴板，请手动选择并复制错误说明。')
})

it('首页配置清单基于真实凭证与频道完成状态逐步收敛', async () => {
  let hasChannel = false
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/overview')) return respond(baseOverview)
      if (url.endsWith('/x-credential')) return respond({ configured: true, updated_at: '2026-10-18T00:00:00Z', required: true, mode: 'official_api' })
      if (url.endsWith('/channels')) {
        return respond(hasChannel ? [{ id: 'c', title: '合成频道', status: 'active', bot_can_post: true }] : [])
      }
      return respond([])
    }),
  )

  const firstView = render(
    <MemoryRouter>
      <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
    </MemoryRouter>,
  )
  await screen.findByRole('heading', { name: '开始配置' })
  expect(screen.queryByRole('link', { name: /配置 X 凭证/ })).not.toBeInTheDocument()
  expect(screen.getByRole('link', { name: /绑定 Telegram 频道/ })).toHaveAttribute('href', '/channels?connect=1')
  expect(screen.getByRole('button', { name: /新建第一条转发规则/ })).toBeInTheDocument()
  firstView.unmount()

  hasChannel = true
  render(
    <MemoryRouter>
      <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
    </MemoryRouter>,
  )
  await screen.findByRole('heading', { name: '开始配置' })
  expect(screen.queryByRole('link', { name: /配置 X 凭证/ })).not.toBeInTheDocument()
  expect(screen.queryByRole('link', { name: /绑定 Telegram 频道/ })).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: /新建第一条转发规则/ })).toBeInTheDocument()
})

it('只读成员不请求凭证也不显示配置引导，成熟空间隐藏开始配置清单', async () => {
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.endsWith('/overview')) return respond(baseOverview)
    return respond([])
  })
  vi.stubGlobal('fetch', fetchMock)

  const viewerView = render(
    <MemoryRouter>
      <RulesPage workspaceId="w" role="viewer" notify={vi.fn()} />
    </MemoryRouter>,
  )
  expect(await screen.findByRole('heading', { name: '还没有转发规则' })).toBeInTheDocument()
  expect(screen.getByText('请联系空间所有者或管理员完成配置并创建第一条转发规则。')).toBeInTheDocument()
  expect(screen.queryByRole('heading', { name: '开始配置' })).not.toBeInTheDocument()
  expect(screen.queryByRole('link', { name: /配置 X 凭证/ })).not.toBeInTheDocument()
  expect(screen.queryByText(/需配置 X 凭证/)).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: '新建规则' })).toBeDisabled()
  expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('/x-credential'))).toBe(false)
  viewerView.unmount()

  fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.endsWith('/overview')) return respond(baseOverview)
    if (url.endsWith('/channels')) return respond([{ id: 'c', title: '合成频道', status: 'active', bot_can_post: true }])
    if (url.endsWith('/x-sources')) return respond([{ id: 's', username: 'source', display_name: '来源', source_status: 'active', workspace_status: 'enabled' }])
    if (url.endsWith('/subscriptions')) {
      return respond([{ id: 'r', status: 'active', channel_id: 'c', channel_title: '合成频道', x_source_id: 's', x_source_username: 'source', include_originals: true, include_quotes: false, include_replies: false, include_reposts: false, include_images: true }])
    }
    if (url.endsWith('/x-credential')) return respond({ configured: true, updated_at: '2026-10-18T00:00:00Z', required: true, mode: 'official_api' })
    return respond([])
  })

  render(
    <MemoryRouter>
      <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
    </MemoryRouter>,
  )
  const statusRegion = await screen.findByRole('region', { name: '运行状态' })
  expect(statusRegion.querySelector('.rules-metric-pill')).toHaveTextContent(/^运行中\s*1$/)
  expect(screen.queryByRole('heading', { name: '开始配置' })).not.toBeInTheDocument()
  expect(screen.queryByRole('heading', { name: '待完成配置' })).not.toBeInTheDocument()
})

it('首条规则暂停时首页显示已暂停状态，启用后刷新更新为运行中', async () => {
  let status: 'paused' | 'active' = 'paused'
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/overview')) return respond(baseOverview)
      if (url.endsWith('/channels')) return respond([{ id: 'c', title: '合成频道', status: 'active', bot_can_post: true }])
      if (url.endsWith('/x-sources')) return respond([{ id: 's', username: 'sample', display_name: '示例来源', source_status: 'active', workspace_status: 'enabled' }])
      if (url.endsWith('/subscriptions')) {
        return respond([{ id: 'r', status, channel_id: 'c', channel_title: '合成频道', x_source_id: 's', x_source_username: 'sample', include_originals: true, include_quotes: false, include_replies: false, include_reposts: false, include_images: true }])
      }
      if (url.endsWith('/x-credential')) return respond({ configured: true, updated_at: '2026-10-18T00:00:00Z', required: true, mode: 'official_api' })
      throw new Error(`unexpected ${url}`)
    }),
  )
  const user = userEvent.setup()

  render(
    <MemoryRouter>
      <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
    </MemoryRouter>,
  )

  const statusRegion = await screen.findByRole('region', { name: '运行状态' })
  expect(statusRegion.querySelector('.rules-metric-pill')).toHaveTextContent(/^运行中\s*0$/)
  expect(within(screen.getByRole('list', { name: '转发规则列表' })).getByText('已暂停')).toBeInTheDocument()

  status = 'active'
  await user.click(screen.getByRole('button', { name: '刷新转发状态' }))
  await waitFor(() =>
    expect(screen.getByRole('region', { name: '运行状态' }).querySelector('.rules-metric-pill')).toHaveTextContent(
      /^运行中\s*1$/,
    ),
  )
  expect(within(screen.getByRole('list', { name: '转发规则列表' })).getByText('运行中')).toBeInTheDocument()
})

it('首页与记录页展示真实今日条数与规则描述，不展示虚构互动指标并拦截不安全外链', async () => {
  const sentDelivery = {
    ...record,
    id: 'sent-1',
    status: 'sent',
    channel_id: 'c1',
    channel_title: '科技动态播报',
    channel_username: 'tech_watch',
    x_source_id: 's1',
    x_source_username: 'openai',
    x_source_display_name: 'OpenAI',
    post_text: '全新语音能力开始推送',
    x_created_at: '2026-10-16T00:00:00Z',
    received_at: '2026-10-16T00:00:00Z',
    sent_at: '2026-10-16T00:00:04Z',
    include_images: true,
    error_message: null,
    last_error_code: null,
    x_post_url: 'javascript:alert(1)',
  }
  const richSummary = {
    ...baseOverview,
    sent_today: 12,
    delivery_counts: { queued: 0, processing: 0, sent: 12, failed: 0, skipped: 0, uncertain: 0 },
    recent_deliveries: [sentDelivery],
  }

  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/overview')) return respond(richSummary)
      if (url.endsWith('/channels')) {
        return respond([
          { id: 'c1', title: '科技动态播报', username: 'tech_watch', status: 'active', bot_can_post: true, last_sent_at: '2026-10-16T00:00:04Z' },
        ])
      }
      if (url.endsWith('/x-sources')) {
        return respond([{ id: 's1', username: 'openai', display_name: 'OpenAI', source_status: 'active', workspace_status: 'enabled' }])
      }
      if (url.endsWith('/subscriptions')) {
        return respond([
          { id: 'r1', status: 'active', channel_id: 'c1', channel_title: '科技动态播报', x_source_id: 's1', x_source_username: 'openai', include_originals: true, include_quotes: false, include_replies: false, include_reposts: false, include_images: true },
        ])
      }
      if (url.endsWith('/x-credential')) return respond({ configured: false, updated_at: null, required: false, mode: 'no_api_public' })
      if (url.includes('/deliveries/page')) return respond({ items: [sentDelivery], next_cursor: null })
      return respond([])
    }),
  )

  const homeView = render(
    <MemoryRouter>
      <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
    </MemoryRouter>,
  )
  expect(await screen.findByRole('link', { name: /今日投递\s*12/ })).toHaveAttribute('href', '/deliveries')
  expect(screen.getByText('只转原帖 · 带图片和视频')).toBeInTheDocument()
  expect(screen.queryByText(/位订阅者/)).not.toBeInTheDocument()
  homeView.unmount()

  render(
    <MemoryRouter initialEntries={['/deliveries?delivery=sent-1']}>
      <DeliveriesPage workspaceId="w" role="owner" timezone="UTC" notify={vi.fn()} />
    </MemoryRouter>,
  )
  expect(await screen.findByText('4 秒')).toBeInTheDocument()
  expect(screen.getByText('全新语音能力开始推送', { selector: 'p.post-preview' })).toBeInTheDocument()
  expect(screen.queryByRole('link', { name: /查看 X 原帖/ })).not.toBeInTheDocument()
})

it('没有已发送记录时首页与记录页展示真实零值与空态而非虚假数据', async () => {
  const emptySentSummary = {
    ...baseOverview,
    sent_today: 0,
    delivery_counts: { queued: 0, processing: 0, sent: 0, failed: 0, skipped: 0, uncertain: 0 },
    recent_deliveries: [],
    attention_deliveries: [],
  }
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/overview')) return respond(emptySentSummary)
      if (url.endsWith('/channels')) return respond([{ id: 'c1', title: '科技动态播报', status: 'active', bot_can_post: true }])
      if (url.endsWith('/x-sources')) return respond([{ id: 's1', username: 'openai', display_name: 'OpenAI', source_status: 'active', workspace_status: 'enabled' }])
      if (url.endsWith('/subscriptions')) {
        return respond([{ id: 'r1', status: 'active', channel_id: 'c1', channel_title: '科技动态播报', x_source_id: 's1', x_source_username: 'openai', include_originals: true, include_quotes: false, include_replies: false, include_reposts: false, include_images: true }])
      }
      if (url.endsWith('/x-credential')) return respond({ configured: false, updated_at: null, required: false, mode: 'no_api_public' })
      if (url.includes('/deliveries/page')) return respond({ items: [], next_cursor: null })
      return respond([])
    }),
  )

  const homeView = render(
    <MemoryRouter>
      <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
    </MemoryRouter>,
  )
  expect(await screen.findByRole('link', { name: /今日投递\s*0/ })).toHaveAttribute('href', '/deliveries')
  expect(screen.queryByText(/秒送达/)).not.toBeInTheDocument()
  homeView.unmount()

  render(
    <MemoryRouter>
      <DeliveriesPage workspaceId="w" role="owner" notify={vi.fn()} />
    </MemoryRouter>,
  )
  expect(await screen.findByRole('heading', { name: '还没有投递记录' })).toBeInTheDocument()
})
