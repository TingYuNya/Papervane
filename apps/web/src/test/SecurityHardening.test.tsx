import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { createMemoryRouter, MemoryRouter, RouterProvider } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import App from '../App'
import { TestSendPanel } from '../components/TestSendPanel'
import { WorkspaceXCredentialPanel } from '../components/WorkspaceXCredentialPanel'
import type { TestDeliveryResponse } from '../lib/api'
import { safeExternalLinkUrl, safeTwimgMediaUrl } from '../lib/safeUrl'
import { DeliveriesPage } from '../pages/DeliveriesPage'
import { RulesPage } from '../pages/RulesPage'
import { SettingsPage } from '../pages/SettingsPage'

const respond = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })

const quietOverview = {
  timezone: 'UTC',
  day: '2026-10-16',
  sent_today: 0,
  sent_without_time: 0,
  delivery_counts: { queued: 0, processing: 0, sent: 0, failed: 0, skipped: 0, uncertain: 0 },
  recent_deliveries: [],
  attention_deliveries: [],
  services: { observed_at: '2026-10-16T00:00:00Z', collector: 'polling', worker: 'fresh' },
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
  vi.restoreAllMocks()
})

describe('前端安全纵深防线 (#26 M4/L2 与第 2 波安全红线)', () => {
  it('safeExternalLinkUrl 与 safeTwimgMediaUrl 严格校验 https、域名白名单、无凭据/端口与非空路径', () => {
    expect(safeExternalLinkUrl('https://x.com/sample/status/123', ['x.com'])).toBe('https://x.com/sample/status/123')
    expect(safeExternalLinkUrl('https://t.me/channel/42', ['t.me'])).toBe('https://t.me/channel/42')
    expect(safeTwimgMediaUrl('https://pbs.twimg.com/media/abc.jpg')).toBe('https://pbs.twimg.com/media/abc.jpg')
    expect(safeTwimgMediaUrl('https://video.twimg.com/ext_tw_video/1.mp4')).toBe('https://video.twimg.com/ext_tw_video/1.mp4')

    for (const malicious of [
      'javascript:alert(1)',
      'data:text/html,<script>alert(1)</script>',
      'http://x.com/sample/status/123',
      'https://evil.example.com/phish',
      'https://x.com.evil.example/sample/status/123',
      'https://user:pass@x.com/sample/status/123',
      'https://x.com:8443/sample/status/123',
      'https://x.com/',
      'https://t.me/',
      '',
    ]) {
      expect(safeExternalLinkUrl(malicious, ['x.com', 't.me'])).toBeNull()
    }

    for (const unsafeMedia of [
      'javascript:alert(1)',
      'http://pbs.twimg.com/media/insecure.jpg',
      'https://evil.example.com/tracker.png',
      'https://user:pass@pbs.twimg.com/media/a.jpg',
      'https://pbs.twimg.com:8443/media/a.jpg',
      'https://pbs.twimg.com/',
    ]) {
      expect(safeTwimgMediaUrl(unsafeMedia)).toBeNull()
    }
  })

  it('DeliveriesPage 拦截恶意外部链接与非白名单媒体，转义 XSS 正文，并对合法外链与图片强制 noopener/no-referrer', async () => {
    const xssPayload = '<img src=x onerror=alert(1)><script>alert(1)</script>'
    const maliciousDelivery = {
      id: 'd-sec',
      status: 'sent',
      channel_id: 'c1',
      channel_title: `频道 ${xssPayload}`,
      channel_username: null,
      x_source_id: 's1',
      x_source_username: 'sample',
      x_source_display_name: '样本',
      x_post_id: '123',
      post_text: `安全测试正文 ${xssPayload}`,
      x_created_at: '2026-10-16T00:00:00Z',
      received_at: '2026-10-16T00:00:01Z',
      created_at: '2026-10-16T00:00:02Z',
      updated_at: '2026-10-16T00:00:03Z',
      enqueued_at: '2026-10-16T00:00:02Z',
      sent_at: '2026-10-16T00:00:05Z',
      is_reply: false,
      is_quote: false,
      is_repost: false,
      media_count: 1,
      media: [{ type: 'photo', url: 'https://evil.example.com/tracker.png', alt_text: '恶意图片' }],
      include_images: true,
      attempt_count: 1,
      next_attempt_at: null,
      last_error_code: null,
      error_message: `错误 ${xssPayload}`,
      telegram_message_id: 1,
      previous_telegram_message_id: null,
      x_post_url: 'javascript:alert(1)',
      telegram_message_url: 'https://evil.example.com/phish',
      review_action: null,
      reviewed_by_user_id: null,
      reviewed_at: null,
      can_confirm_sent: false,
      can_retry: false,
    }
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.includes('/deliveries/page')) return respond({ items: [maliciousDelivery], next_cursor: null })
        if (url.endsWith('/overview')) return respond(quietOverview)
        return respond([])
      }),
    )

    const maliciousView = render(
      <MemoryRouter>
        <DeliveriesPage workspaceId="w" role="viewer" timezone="UTC" notify={vi.fn()} />
      </MemoryRouter>,
    )

    expect(await screen.findByText(`安全测试正文 ${xssPayload}`, { selector: 'p.post-preview' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /查看 X 原帖/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /查看 Telegram 消息/ })).not.toBeInTheDocument()
    expect(maliciousView.container.querySelector('script')).toBeNull()
    expect(maliciousView.container.querySelector('[onerror]')).toBeNull()
    expect(maliciousView.container.querySelector('img[src*="evil.example.com"]')).toBeNull()
    expect(screen.getByText('暂无缩略图')).toBeInTheDocument()
    maliciousView.unmount()

    const safeDelivery = {
      ...maliciousDelivery,
      id: 'd-safe',
      post_text: '合法链接正文',
      error_message: null,
      media: [{ type: 'photo', url: 'https://pbs.twimg.com/media/safe.jpg', alt_text: '合法图片' }],
      x_post_url: 'https://x.com/sample/status/123',
      telegram_message_url: 'https://t.me/channel/42',
    }
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.includes('/deliveries/page')) return respond({ items: [safeDelivery], next_cursor: null })
        if (url.endsWith('/overview')) return respond(quietOverview)
        return respond([])
      }),
    )

    render(
      <MemoryRouter>
        <DeliveriesPage workspaceId="w" role="viewer" timezone="UTC" notify={vi.fn()} />
      </MemoryRouter>,
    )

    const xLink = await screen.findByRole('link', { name: /查看 X 原帖/ })
    expect(xLink).toHaveAttribute('href', 'https://x.com/sample/status/123')
    expect(xLink).toHaveAttribute('target', '_blank')
    expect(xLink).toHaveAttribute('rel', 'noopener noreferrer')

    const tgLink = screen.getByRole('link', { name: /查看 Telegram 消息/ })
    expect(tgLink).toHaveAttribute('href', 'https://t.me/channel/42')
    expect(tgLink).toHaveAttribute('target', '_blank')
    expect(tgLink).toHaveAttribute('rel', 'noopener noreferrer')

    const safeImg = screen.getByRole('img', { name: '合法图片' })
    expect(safeImg).toHaveAttribute('src', 'https://pbs.twimg.com/media/safe.jpg')
    expect(safeImg).toHaveAttribute('referrerpolicy', 'no-referrer')
  })

  it('DeliveriesPage 对顶部告警条中的 channel ID 进行 URL 编码防止查询参数注入', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.includes('/deliveries/page')) return respond({ items: [], next_cursor: null })
        if (url.endsWith('/overview')) return respond(quietOverview)
        if (url.endsWith('/channels')) {
          return respond([
            {
              id: 'c1&status=active#evil',
              title: '权限异常频道',
              status: 'permission_lost',
              bot_can_post: false,
            },
          ])
        }
        return respond([])
      }),
    )

    render(
      <MemoryRouter>
        <DeliveriesPage workspaceId="w" role="owner" timezone="UTC" notify={vi.fn()} />
      </MemoryRouter>,
    )

    expect(await screen.findByRole('link', { name: /权限异常频道 发布权限异常/ })).toHaveAttribute(
      'href',
      '/channels?channel=c1%26status%3Dactive%23evil',
    )
  })

  it('RulesPage 对异常频道链接进行 URL 编码、拦截非法头像并强制 no-referrer，且安全转义 XSS 文案', async () => {
    const xssTitle = '<img src=x onerror=alert(1)>'
    const xssSource = '<script>alert(1)</script>'
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/overview')) return respond(quietOverview)
        if (url.endsWith('/channels')) {
          return respond([
            {
              id: 'c1&status=active#inject',
              title: xssTitle,
              status: 'permission_lost',
              bot_can_post: false,
              avatar_url: 'https://evil.example.com/avatar.png',
            },
          ])
        }
        if (url.endsWith('/x-sources')) {
          return respond([
            {
              id: 's1',
              username: 'sample',
              display_name: xssSource,
              source_status: 'active',
              workspace_status: 'enabled',
              avatar_url: '/api/v1/workspaces/w/x-sources/s1/avatar',
            },
          ])
        }
        if (url.endsWith('/subscriptions')) {
          return respond([
            {
              id: 'r1',
              status: 'active',
              channel_id: 'c1&status=active#inject',
              channel_title: xssTitle,
              x_source_id: 's1',
              x_source_username: 'sample',
              include_originals: true,
              include_quotes: false,
              include_replies: false,
              include_reposts: false,
              include_images: true,
            },
          ])
        }
        if (url.endsWith('/x-credential')) {
          return respond({ configured: false, updated_at: null, required: false, mode: 'no_api_public' })
        }
        return respond([])
      }),
    )

    const { container } = render(
      <MemoryRouter>
        <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
      </MemoryRouter>,
    )

    const statusRegion = await screen.findByRole('region', { name: '运行状态' })
    expect(within(statusRegion).getByRole('link', { name: /1 项待处理/ })).toHaveAttribute(
      'href',
      '/channels?channel=c1%26status%3Dactive%23inject',
    )

    expect(container.querySelector('script')).toBeNull()
    expect(container.querySelector('[onerror]')).toBeNull()
    expect(container.querySelector('img[src*="evil.example.com"]')).toBeNull()

    const safeAvatar = container.querySelector('img[src="/api/v1/workspaces/w/x-sources/s1/avatar"]')
    expect(safeAvatar).not.toBeNull()
    expect(safeAvatar).toHaveAttribute('referrerpolicy', 'no-referrer')
    const rulesList = screen.getByRole('list', { name: '转发规则列表' })
    expect(within(rulesList).getByText(xssSource)).toBeInTheDocument()
    expect(within(rulesList).getByText(xssTitle)).toBeInTheDocument()
  })

  it('RulesPage 忽略不属于当前工作空间或不可用的 URL 预选 source/channel ID', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/channels')) {
          return respond([{ id: 'c1', title: '频道', status: 'active', bot_can_post: true }])
        }
        if (url.endsWith('/x-sources')) {
          return respond([{ id: 's1', username: 'valid', display_name: '有效', source_status: 'active', workspace_status: 'enabled' }])
        }
        return respond([])
      }),
    )

    render(
      <MemoryRouter initialEntries={['/rules?new=1&source=other-workspace-src&channel=other-workspace-chan']}>
        <RulesPage workspaceId="w" role="owner" notify={vi.fn()} />
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getByRole('option', { name: '@valid · 已验证' })).toBeInTheDocument())
    expect(screen.getByRole('combobox', { name: 'X 账号' })).toHaveValue('')
    expect(screen.getByRole('combobox', { name: '目标频道' })).toHaveValue('')
  })

  it('TestSendPanel 拦截恶意 post_url 与 telegram_message_url', async () => {
    const maliciousTest: TestDeliveryResponse = {
      id: 't-sec',
      status: 'sent',
      channel_id: 'c1',
      channel_title: '频道',
      source_delivery_id: 'd1',
      post_text: '测试正文',
      post_url: 'javascript:alert(2)',
      template_layout: 'auto',
      include_images: false,
      media_types: [],
      messages: [{ kind: 'text', text: '测试正文', media_types: [], original_link: true }],
      created_at: '2026-10-15T00:00:00Z',
      expires_at: '2099-10-15T00:05:00Z',
      started_at: '2026-10-15T00:00:01Z',
      finished_at: '2026-10-15T00:00:02Z',
      error_code: null,
      error_message: null,
      telegram_message_url: 'http://t.me/insecure/1',
      can_send: false,
    }
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/test-deliveries')) return respond([maliciousTest])
        if (url.endsWith('/channels')) return respond([])
        if (url.includes('/deliveries/page')) return respond({ items: [], next_cursor: null })
        return respond(maliciousTest)
      }),
    )

    render(<TestSendPanel workspaceId="w" role="owner" timezone="UTC" unsavedTemplate={false} />)
    const viewBtn = await screen.findByRole('button', { name: /查看测试/ })
    viewBtn.click()
    await screen.findByRole('group', { name: '真实测试预览' })
    expect(screen.queryByRole('link', { name: /在 X 查看原帖/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /在 Telegram 查看消息/ })).not.toBeInTheDocument()
  })

  it('WorkspaceXCredentialPanel 对未知 mode 提供安全中文兜底文案，令牌默认掩码且关闭自动填充', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        respond({
          configured: false,
          updated_at: null,
          required: false,
          mode: 'future_unknown_mode',
        }),
      ),
    )

    render(
      <MemoryRouter>
        <WorkspaceXCredentialPanel workspaceId="w" role="owner" notify={vi.fn()} />
      </MemoryRouter>,
    )

    expect(await screen.findByText('采集模式未确认，请联系管理员核对配置。')).toBeInTheDocument()
    fireEvent.click(screen.getByText('官方 X API 凭证'))
    const tokenInput = screen.getByLabelText('Bearer Token（可选）')
    expect(tokenInput).toHaveAttribute('type', 'password')
    expect(tokenInput).toHaveAttribute('autocomplete', 'new-password')
  })

  it('SettingsPage 安全转义空间名称 XSS，并通过 #x-credential 保留凭证安全兜底', async () => {
    const xssName = '<script>alert("xss")</script>'
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/settings')) return respond({ id: 'w', name: xssName, timezone: 'Asia/Shanghai' })
        if (url.endsWith('/template')) return respond({ layout: 'auto' })
        if (url.endsWith('/x-credential')) {
          return respond({ configured: false, updated_at: null, required: false, mode: 'future_unknown_mode' })
        }
        return respond([])
      }),
    )

    const { container } = render(
      <MemoryRouter initialEntries={['/settings#x-credential']}>
        <SettingsPage workspaceId="w" role="owner" notify={vi.fn()} onSaved={vi.fn()} onDeleted={vi.fn()} />
      </MemoryRouter>,
    )

    expect(await screen.findByText(`空间「${xssName}」`)).toBeInTheDocument()
    expect(await screen.findByText('采集模式未确认，请联系管理员核对配置。')).toBeInTheDocument()
    expect(container.querySelector('script')).toBeNull()
  })

  it('App 浏览器登录拦截伪造或带凭据的 Telegram OAuth 重定向地址（防开放重定向）', async () => {
    vi.stubEnv('VITE_DEMO_AUTH', 'false')
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/auth/me')) return respond({ detail: '未登录' }, 401)
        if (url.endsWith('/auth/methods')) return respond({ telegram_browser: true })
        if (url.endsWith('/browser/start')) {
          return respond({ authorization_url: 'https://user:pass@oauth.telegram.org/auth?bot_id=1' })
        }
        return respond({}, 404)
      }),
    )

    render(<RouterProvider router={createMemoryRouter([{ path: '*', element: <App /> }])} />)

    fireEvent.click(await screen.findByRole('button', { name: '使用 Telegram 登录' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('登录地址无效，请重试')
  })
})
