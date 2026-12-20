import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from '../App'
import { AdminPage } from '../pages/AdminPage'
import type { AuthSession, WorkspaceMember, WorkspaceRole } from '../lib/api'

const workspace = { id: 'one', name: '第一空间', role: 'owner' as WorkspaceRole, timezone: 'Asia/Shanghai' }
const session: AuthSession = {
  user: { id: 'u1', telegram_id: 101, first_name: '所有者', last_name: null, username: null, photo_url: null, is_platform_admin: false },
  current_workspace: workspace, workspaces: [workspace],
}
const owner: WorkspaceMember = { id: 'm1', user_id: 'u1', telegram_id: 101, first_name: '所有者', last_name: null, username: null, role: 'owner', created_at: '2026-10-15T00:00:00Z' }
const collaborator: WorkspaceMember = { ...owner, id: 'm2', user_id: 'u2', telegram_id: 202, first_name: '小林', role: 'viewer' }
const metricCounters = Object.fromEntries(['received', 'deduped', 'filtered', 'worker_publish_started', 'worker_publish_success', 'worker_publish_rejected', 'worker_publish_unknown', 'worker_publish_403', 'worker_publish_429', 'media_failure', 'login_success', 'login_rejected', 'login_unavailable', 'frontend_runtime', 'frontend_unhandled_rejection'].map(name => [name, null]))
const emptyHistogram = { samples: null, approximate: true, p50_upper_ms: null, p95_upper_ms: null, p50_overflow: false, p95_overflow: false }
const emptyMetrics = { days: 7, window_start: '2026-10-10', window_end: '2026-10-16T00:00:00Z', completeness: 'best_effort', status: 'never', first_observed_at: null, last_observed_at: null, counters: metricCounters, daily: Array.from({ length: 7 }, (_, i) => ({ day: `2026-10-${10 + i}`, counters: metricCounters })), latencies: { api_latency: emptyHistogram, delivery_latency: emptyHistogram }, login_failure: { scope: 'completed_authentication_attempts', completed: null, rate_percent: null, success: null, rejected: null, unavailable: null }, worker_publish_success: { scope: 'formal_worker_requests', completed: null, rate_percent: null, success: null, rejected: null, unknown: null } }
function response(body: unknown, status = 200) {
  return new Response(status === 204 ? null : JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}
function installFetch(handler: (path: string, init?: RequestInit) => Response | undefined, auth = session) {
  const mock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input)
    if (path === '/api/v1/auth/me') return response(auth)
    if (path.startsWith('/api/v1/admin/access?')) return response({ current_user_id: auth.user.id, owner_count: 1, items: [], next_cursor: null })
    if (path === '/api/v1/system/status') return response({ service: 'api', status: 'available', mode: 'authenticated_dashboard', external_delivery: 'available' })
    const result = handler(path, init)
    if (result) return result
    if (path.endsWith('/channels') || path.endsWith('/test-deliveries')) return response([])
    if (path.endsWith('/deliveries/page')) return response({ items: [], next_cursor: null })
    throw new Error(`Unexpected request: ${path}`)
  })
  vi.stubGlobal('fetch', mock)
  return mock
}
function renderApp(path: string) { return render(<RouterProvider router={createMemoryRouter([{ path: '*', element: <App /> }], { initialEntries: [path] })} />) }
function asRole(role: WorkspaceRole) { return { ...session, current_workspace: { ...workspace, role }, workspaces: [{ ...workspace, role }] } }
beforeEach(() => window.sessionStorage.clear())
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

const defaultCred = { configured: false, updated_at: null, required: false, mode: 'no_api_public' }

describe('管理页真实请求契约与权限', () => {
  it('访问 /templates 重定向到设置页转发格式，切换正文优先立即保存且不重复提交', async () => {
    const mock = installFetch((path, init) => {
      if (path.endsWith('/settings')) return response({ name: workspace.name, timezone: workspace.timezone })
      if (path.endsWith('/x-credential')) return response(defaultCred)
      if (path.endsWith('/template')) return response(init?.method === 'PATCH' ? { layout: 'text_first' } : { layout: 'auto' })
      return undefined
    })
    const user = userEvent.setup()
    renderApp('/templates')
    const formatGroup = await screen.findByRole('group', { name: '转发格式' })
    expect(screen.getByRole('heading', { name: '设置' })).toBeInTheDocument()
    expect(document.getElementById('format')).not.toBeNull()
    const autoBtn = within(formatGroup).getByRole('button', { name: '自动合并' })
    const textFirstBtn = within(formatGroup).getByRole('button', { name: '正文优先' })
    await waitFor(() => expect(mock).toHaveBeenCalledWith('/api/v1/workspaces/one/template', expect.anything()))
    expect(autoBtn).toHaveAttribute('aria-pressed', 'true')
    expect(textFirstBtn).toHaveAttribute('aria-pressed', 'false')

    await user.click(textFirstBtn)
    expect(await screen.findByText('转发格式已更新')).toBeInTheDocument()
    expect(textFirstBtn).toHaveAttribute('aria-pressed', 'true')
    expect(autoBtn).toHaveAttribute('aria-pressed', 'false')
    expect(mock).toHaveBeenCalledWith(
      '/api/v1/workspaces/one/template',
      expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ layout: 'text_first' }), credentials: 'include' }),
    )

    await user.click(textFirstBtn)
    expect(mock.mock.calls.filter(([path, init]) => String(path).endsWith('/template') && init?.method === 'PATCH')).toHaveLength(1)
  })

  it('转发格式保存失败时回滚选项并允许重试', async () => {
    let shouldFail = true
    installFetch((path, init) => {
      if (path.endsWith('/settings')) return response({ name: workspace.name, timezone: workspace.timezone })
      if (path.endsWith('/x-credential')) return response(defaultCred)
      if (path.endsWith('/template')) {
        if (init?.method === 'PATCH') {
          return shouldFail ? response({ detail: '暂时无法保存' }, 503) : response({ layout: 'text_first' })
        }
        return response({ layout: 'auto' })
      }
      return undefined
    })
    const user = userEvent.setup()
    renderApp('/templates')
    const formatGroup = await screen.findByRole('group', { name: '转发格式' })
    await user.click(within(formatGroup).getByRole('button', { name: '正文优先' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('暂时无法保存')
    expect(within(formatGroup).getByRole('button', { name: '自动合并' })).toHaveAttribute('aria-pressed', 'true')
    expect(within(formatGroup).getByRole('button', { name: '正文优先' })).toHaveAttribute('aria-pressed', 'false')
    expect(within(formatGroup).getByRole('button', { name: '正文优先' })).toBeEnabled()

    shouldFail = false
    await user.click(within(formatGroup).getByRole('button', { name: '正文优先' }))
    expect(await screen.findByText('转发格式已更新')).toBeInTheDocument()
    expect(within(formatGroup).getByRole('button', { name: '正文优先' })).toHaveAttribute('aria-pressed', 'true')
  })

  it('viewer 能预览转发格式但不能写入', async () => {
    const mock = installFetch((path) => {
      if (path.endsWith('/settings')) return response({ name: workspace.name, timezone: workspace.timezone })
      if (path.endsWith('/x-credential')) return response(defaultCred)
      if (path.endsWith('/template')) return response({ layout: 'auto' })
      return undefined
    }, asRole('viewer'))
    const user = userEvent.setup()
    renderApp('/templates')
    const formatGroup = await screen.findByRole('group', { name: '转发格式' })
    expect(screen.getByLabelText('转发格式预览')).toBeInTheDocument()
    const autoBtn = within(formatGroup).getByRole('button', { name: '自动合并' })
    const textFirstBtn = within(formatGroup).getByRole('button', { name: '正文优先' })
    expect(autoBtn).toBeDisabled()
    expect(textFirstBtn).toBeDisabled()
    await user.click(textFirstBtn)
    expect(mock.mock.calls.some(([, init]) => init?.method === 'PATCH')).toBe(false)
  })

  it('owner 明确保存已有成员角色，移除单次确认且不能编辑 owner', async () => {
    const mock = installFetch((path, init) => {
      if (path.endsWith('/members/m2?expected_role=admin') && init?.method === 'DELETE') return response(null, 204)
      if (path.endsWith('/members/m2') && init?.method === 'PATCH') return response({ ...collaborator, role: 'admin' })
      if (path.endsWith('/members')) return response([owner, collaborator])
    })
    const user = userEvent.setup()
    renderApp('/members')
    await user.click(await screen.findByRole('button', { name: '管理 小林' }))
    const role = await screen.findByRole('combobox', { name: '小林的角色' })
    expect(screen.queryByRole('combobox', { name: '所有者的角色' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '移除 所有者' })).not.toBeInTheDocument()
    expect(screen.queryByRole('textbox', { name: 'Telegram 用户 ID' })).not.toBeInTheDocument()
    await user.selectOptions(role, 'admin')
    expect(mock.mock.calls.some(([, init]) => init?.method === 'PATCH')).toBe(false)
    await user.click(screen.getByRole('button', { name: '保存 小林 的角色' }))
    await waitFor(() => expect(screen.getByRole('button', { name: '保存 小林 的角色' })).toBeDisabled())
    expect(mock).toHaveBeenCalledWith('/api/v1/workspaces/one/members/m2', expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ role: 'admin', expected_role: 'viewer' }) }))
    await user.click(screen.getByRole('button', { name: '移除 小林' }))
    expect(mock.mock.calls.some(([, init]) => init?.method === 'DELETE')).toBe(false)
    const dialog = screen.getByRole('dialog', { name: '移除 小林？' })
    await user.click(within(dialog).getByRole('button', { name: '取消' }))
    expect(screen.getByRole('combobox', { name: '小林的角色' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '移除 小林' }))
    await user.click(screen.getByRole('button', { name: '确认移除成员' }))
    await waitFor(() => expect(screen.queryByText('小林')).not.toBeInTheDocument())
    expect(mock).toHaveBeenCalledWith('/api/v1/workspaces/one/members/m2?expected_role=admin', expect.objectContaining({ method: 'DELETE' }))
  })

  it('移除时按已保存的角色核对，角色冲突后须刷新并重新确认', async () => {
    let changed = false
    const mock = installFetch((path, init) => {
      if (path.endsWith('/members')) return response([owner, { ...collaborator, role: changed ? 'operator' : 'viewer' }])
      if (path.endsWith('/members/m2?expected_role=viewer') && init?.method === 'DELETE') {
        changed = true
        return response({ detail: '成员角色已变化，请刷新核对后重试' }, 409)
      }
      if (path.endsWith('/members/m2?expected_role=operator') && init?.method === 'DELETE') return response(null, 204)
    })
    const user = userEvent.setup()
    renderApp('/members')
    await user.click(await screen.findByRole('button', { name: '管理 小林' }))
    await user.selectOptions(screen.getByRole('combobox', { name: '小林的角色' }), 'admin')
    await user.click(screen.getByRole('button', { name: '移除 小林' }))
    expect(screen.getByRole('dialog', { name: '移除 小林？' })).toHaveAccessibleDescription(/当前为只读成员/)
    await user.click(screen.getByRole('button', { name: '确认移除成员' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('刷新成员')
    expect(screen.getByRole('button', { name: '确认移除成员' })).toBeDisabled()
    await user.click(screen.getByRole('button', { name: '刷新成员与权限' }))
    expect(await screen.findByRole('combobox', { name: '小林的角色' })).toHaveValue('operator')
    expect(mock.mock.calls.filter(([, init]) => init?.method === 'DELETE')).toHaveLength(1)
    await user.click(screen.getByRole('button', { name: '移除 小林' }))
    await user.click(screen.getByRole('button', { name: '确认移除成员' }))
    await waitFor(() => expect(screen.queryByText('小林')).not.toBeInTheDocument())
    expect(mock).toHaveBeenCalledWith('/api/v1/workspaces/one/members/m2?expected_role=operator', expect.objectContaining({ method: 'DELETE' }))
  })

  it('空间所有者可以使用邀请码，但不能管理有旧空间角色的平台所有者', async () => {
    installFetch((path) => path.endsWith('/members') ? response([owner, { ...collaborator, is_platform_admin: true }]) : undefined)
    renderApp('/members')
    const row = (await screen.findByText('小林')).closest('li')
    expect(row).toHaveTextContent('平台所有者')
    expect(screen.queryByRole('button', { name: '管理 小林' })).not.toBeInTheDocument()
    expect(screen.getByText('通过邀请码加入其他空间')).toBeInTheDocument()
  })

  it('平台所有者不能用邀请码加入空间，仍可邀请并管理普通成员', async () => {
    const auth = { ...session, user: { ...session.user, is_platform_owner: true, is_platform_admin: true } }
    installFetch((path) => path.endsWith('/members') ? response([{ ...owner, role: 'admin' }, collaborator]) : undefined, auth)
    renderApp('/members')
    expect(await screen.findByRole('button', { name: '管理 小林' })).toBeEnabled()
    expect(screen.queryByRole('button', { name: '管理 所有者' })).not.toBeInTheDocument()
    expect(screen.queryByText('通过邀请码加入其他空间')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '邀请成员' })).toBeEnabled()
    fireEvent.click(screen.getByRole('button', { name: '管理 小林' }))
    fireEvent.click(screen.getByRole('button', { name: '转移所有权给 小林' }))
    expect(screen.getByRole('dialog', { name: '交接所有权给 小林？' })).toHaveAccessibleDescription(/你仍保留平台管理权限/)
  })

  it('admin 成员页只读且不能修改空间设置', async () => {
    const mock = installFetch((path) => {
      if (path.endsWith('/members')) return response([owner, collaborator])
      if (path.endsWith('/settings')) return response({ name: '第一空间', timezone: 'Asia/Shanghai' })
      if (path.endsWith('/template')) return response({ layout: 'auto' })
      if (path.endsWith('/x-credential')) return response(defaultCred)
      return undefined
    }, asRole('admin'))
    const user = userEvent.setup()
    renderApp('/members')
    await screen.findByText('小林')
    expect(screen.queryByRole('button', { name: '添加成员' })).not.toBeInTheDocument()
    expect(screen.queryByRole('combobox', { name: '小林的角色' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '移除 小林' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('link', { name: '设置' }))
    expect(await screen.findByRole('textbox', { name: '工作空间名称' })).toBeDisabled()
    expect(screen.queryByRole('button', { name: '保存' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /时区/ }))
    const tzDialog = await screen.findByRole('dialog', { name: '选择时区' })
    expect(within(tzDialog).getByLabelText('搜索或输入 IANA 时区')).toBeDisabled()
    expect(within(tzDialog).getByRole('button', { name: /东京时间/ })).toBeDisabled()
    const tzSave = within(tzDialog).getByRole('button', { name: '保存' })
    expect(tzSave).toBeDisabled()
    await user.click(tzSave)
    expect(mock.mock.calls.some(([, init]) => init?.method === 'PATCH')).toBe(false)
  })

  it('角色写入结果未知时停用修改，读取最新角色与会话后才能继续', async () => {
    let changed = false
    const mock = installFetch((path, init) => {
      if (path.endsWith('/members/m2') && init?.method === 'PATCH') { changed = true; return response({ detail: '响应丢失' }, 503) }
      if (path.endsWith('/members')) return response([owner, { ...collaborator, role: changed ? 'admin' : 'viewer' }])
    })
    const user = userEvent.setup()
    renderApp('/members')
    await user.click(await screen.findByRole('button', { name: '管理 小林' }))
    await user.selectOptions(screen.getByRole('combobox', { name: '小林的角色' }), 'admin')
    await user.click(screen.getByRole('button', { name: '保存 小林 的角色' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('操作结果需要核对')
    expect(screen.getByRole('button', { name: '移除 小林' })).toBeDisabled()
    await user.click(screen.getByRole('button', { name: '刷新成员与权限' }))
    await screen.findByText('已重新读取成员与当前权限，请按最新状态操作。')
    expect(screen.getByRole('combobox', { name: '小林的角色' })).toHaveValue('admin')
    expect(screen.getByRole('button', { name: '保存 小林 的角色' })).toBeDisabled()
    expect(screen.getByRole('button', { name: '移除 小林' })).toBeEnabled()
    expect(mock.mock.calls.filter(([, init]) => init?.method === 'PATCH')).toHaveLength(1)
  })

  it('交接已成功但响应丢失时回读新角色，撤去旧所有者操作', async () => {
    const auth = { ...session, current_workspace: { ...workspace }, workspaces: [{ ...workspace }] }
    let moved = false
    const mock = installFetch((path, init) => {
      if (path.endsWith('/ownership?expected_role=viewer') && init?.method === 'POST') {
        moved = true; auth.current_workspace.role = 'admin'; auth.workspaces = [{ ...workspace, role: 'admin' }]
        return response({ detail: '响应丢失' }, 503)
      }
      if (path.endsWith('/members')) return response(moved ? [{ ...owner, role: 'admin' }, { ...collaborator, role: 'owner' }] : [owner, collaborator])
    }, auth)
    const user = userEvent.setup()
    renderApp('/members')
    await user.click(await screen.findByRole('button', { name: '管理 小林' }))
    await user.click(screen.getByRole('button', { name: '转移所有权给 小林' }))
    await user.click(screen.getByRole('button', { name: '确认交接所有权' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('操作结果需要核对')
    expect(screen.getByRole('button', { name: '确认交接所有权' })).toBeDisabled()
    await user.click(screen.getByRole('button', { name: '刷新成员与权限' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(screen.queryByRole('button', { name: '管理 小林' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '添加成员' })).not.toBeInTheDocument()
    expect(mock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
  })

  it('成员权限403后清除旧名单并停用所有者操作', async () => {
    installFetch((path, init) => {
      if (path.endsWith('/members/m2') && init?.method === 'PATCH') return response({ detail: '权限已撤销' }, 403)
      if (path.endsWith('/members')) return response([owner, collaborator])
    })
    const user = userEvent.setup()
    renderApp('/members')
    await user.click(await screen.findByRole('button', { name: '管理 小林' }))
    await user.selectOptions(screen.getByRole('combobox', { name: '小林的角色' }), 'admin')
    await user.click(screen.getByRole('button', { name: '保存 小林 的角色' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('权限已撤销')
    expect(screen.queryByRole('button', { name: '添加成员' })).not.toBeInTheDocument()
    expect(screen.queryByText('小林')).not.toBeInTheDocument()
  })

  it('邀请读取失权后，晚到的成员响应不能恢复旧名单', async () => {
    let finish!: (value: Response) => void
    vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL) => {
      if (String(url) === '/api/v1/auth/me') return response(session)
      if (String(url).endsWith('/members')) return new Promise<Response>(resolve => { finish = resolve })
      if (String(url).endsWith('/invitations')) return response({ detail: '权限已撤销' }, 403)
      return response({ status: 'available' })
    }))
    const user = userEvent.setup()
    renderApp('/members')
    await user.click(await screen.findByRole('button', { name: '邀请成员' }))
    await screen.findByText('当前权限已变化，请刷新成员与权限。')
    await act(async () => finish(response([owner, collaborator])))
    expect(screen.queryByText('小林')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '邀请成员' })).not.toBeInTheDocument()
  })

  it('保存设置更新名称与时区，并同步侧栏空间名称', async () => {
    let currentSettings = { name: '第一空间', timezone: 'Asia/Shanghai' }
    const mock = installFetch((path, init) => {
      if (path.endsWith('/settings')) {
        if (init?.method === 'PATCH') {
          currentSettings = JSON.parse(String(init.body)) as { name: string; timezone: string }
        }
        return response(currentSettings)
      }
      if (path.endsWith('/template')) return response({ layout: 'auto' })
      if (path.endsWith('/x-credential')) return response(defaultCred)
      return undefined
    })
    const user = userEvent.setup()
    renderApp('/settings')
    const name = await screen.findByRole('textbox', { name: '工作空间名称' })
    await user.clear(name)
    await user.type(name, ' 编辑部 ')
    await user.click(screen.getByRole('button', { name: '保存' }))
    expect(await screen.findByText('空间名称已保存。')).toBeInTheDocument()
    expect(name).toHaveValue('编辑部')
    expect(mock).toHaveBeenCalledWith(
      '/api/v1/workspaces/one/settings',
      expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ name: '编辑部', timezone: 'Asia/Shanghai' }) }),
    )

    await user.click(screen.getByRole('button', { name: /时区/ }))
    const tzDialog = await screen.findByRole('dialog', { name: '选择时区' })
    await user.click(within(tzDialog).getByRole('button', { name: /^UTC/ }))
    await user.click(within(tzDialog).getByRole('button', { name: '保存' }))
    expect(await screen.findByText('时区已更新。')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /时区/ })).toHaveTextContent('UTC')
    expect(mock).toHaveBeenCalledWith(
      '/api/v1/workspaces/one/settings',
      expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ name: '编辑部', timezone: 'UTC' }) }),
    )

    await user.click(screen.getByRole('button', { name: '账户与工作空间' }))
    expect(screen.getByText('编辑部', { selector: 'strong' })).toBeInTheDocument()
  })

  it('平台权限撤销后的 403 显示可读错误，不显示旧计数', async () => {
    installFetch(() => response({ detail: '当前账号没有平台运营权限' }, 403))
    render(<AdminPage actorId="u1" timezone="UTC" />)
    fireEvent.click(screen.getByRole('button', { name: '运行状态' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('当前账号没有平台运营权限')
    expect(screen.queryByText('数据库任务总量')).not.toBeInTheDocument()
  })

  it('平台页展示服务端计数，监控读取失败不隐藏已有统计', async () => {
    installFetch((path) => path.startsWith('/api/v1/admin/resources/users?') ? response({ kind: 'users', items: [], next_cursor: null, day_utc: '2026-10-16', owner_user_id: null, workspace_id: null }) : path.startsWith('/api/v1/admin/metrics?') ? response(emptyMetrics) : path.endsWith('/credential-health') ? response({ observation: 'passive', stale_after_seconds: 900, items: ['x', 'telegram'].map(provider => ({ provider, status: 'not_configured', last_result: null, http_status: null, observed_at: null, last_success_at: null, rejected_at: null, observation_status: 'never' })) }) : path.endsWith('/policy') ? response({ version: 1, active_subscription_limit: 0, x_daily_request_limit: 0, active_subscriptions: 15, x_requests: { date: '2026-10-16', attempts: 0, remaining: null, status: 'ok' }, updated_at: null }) : path.endsWith('/x-usage') ? response({ enabled: false, configuration_status: 'disabled', refreshing: false, cache_seconds: 300, items: { tweets: { status: 'never', data: null, fetched_at: null, last_attempt_at: null, next_attempt_at: null, error_code: null, refreshing: false }, credits: { status: 'never', data: null, fetched_at: null, last_attempt_at: null, next_attempt_at: null, error_code: null, refreshing: false } }, alerts: [], thresholds: { tweet_usage_percent: null, credit_balance_usd: null } }) : path.endsWith('/alert-notifications') ? response({ enabled: false, configuration_status: 'disabled', configured_recipient_count: 0, eligible_recipient_count: 0, last_scan_at: null, last_scan_status: 'never', active_count: 0, items: [], truncated: false }) : path.endsWith('/telemetry') ? response({ detail: '监控读取失败' }, 503) : response({ counts: { users: 37, workspaces: 12, channels: 8, subscriptions: 15, x_sources: 9 }, deliveries: { queued: 3, processing: 2, sent: 101, failed: 4, skipped: 5, uncertain: 1 }, oldest_queued_at: null, recent_errors: [], audit_logs: [], telemetry: { stream: 'not_instrumented', api_usage: 'not_instrumented' } }))
    render(<AdminPage actorId="u1" timezone="UTC" />)
    fireEvent.click(screen.getByRole('button', { name: '运行状态' }))
    await screen.findByText('37')
    expect(screen.getByText('用户', { selector: 'dt' }).parentElement).toHaveTextContent('37')
    expect(screen.getByText('已发送').parentElement).toHaveTextContent('101')
    fireEvent.click(screen.getByText('监控与诊断', { selector: 'summary' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('监控读取失败')
  })

  it('新加入空间可切换，清除旧草稿并以新空间发请求，刷新会话保留选择', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
    const second = { ...workspace, id: 'two', name: '第二空间' }
    const auth = { ...session, workspaces: [workspace] }
    const mock = installFetch((path, init) => {
      if (path === '/api/v1/workspaces/one/settings') return response({ name: workspace.name, timezone: workspace.timezone })
      if (path === '/api/v1/workspaces/two/settings') return response({ name: second.name, timezone: second.timezone })
      if (path.endsWith('/x-credential')) return response(defaultCred)
      if (path.endsWith('/template')) return response(init?.method === 'PATCH' ? { layout: 'text_first' } : { layout: 'auto' })
      return undefined
    }, auth)
    const user = userEvent.setup()
    renderApp('/templates')
    const nameInput = await screen.findByRole('textbox', { name: '工作空间名称' })
    await user.clear(nameInput)
    await user.type(nameInput, '草稿空间')
    await user.click(screen.getByRole('button', { name: '账户与工作空间' }))
    expect(screen.queryByRole('combobox', { name: '切换工作空间' })).not.toBeInTheDocument()
    auth.workspaces.push(second)
    fireEvent(document, new Event('visibilitychange'))
    await user.selectOptions(await screen.findByRole('combobox', { name: '切换工作空间' }), 'two')
    expect(screen.getByRole('combobox', { name: '切换工作空间' })).toHaveValue('one')
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('尚未保存'))
    await user.click(screen.getByRole('button', { name: '关闭账户菜单' }))
    expect(screen.getByRole('textbox', { name: '工作空间名称' })).toHaveValue('草稿空间')

    await user.click(screen.getByRole('button', { name: '账户与工作空间' }))
    await user.selectOptions(screen.getByRole('combobox', { name: '切换工作空间' }), 'two')
    expect(await screen.findByRole('textbox', { name: '工作空间名称' })).toHaveValue('第二空间')
    expect(within(screen.getByRole('group', { name: '转发格式' })).getByRole('button', { name: '自动合并' })).toHaveAttribute('aria-pressed', 'true')
    fireEvent(document, new Event('visibilitychange'))
    await waitFor(() => expect(mock.mock.calls.filter(([path]) => path === '/api/v1/auth/me')).toHaveLength(3))
    await user.click(screen.getByRole('button', { name: '账户与工作空间' }))
    expect(screen.getByRole('combobox', { name: '切换工作空间' })).toHaveValue('two')
    await user.click(screen.getByRole('button', { name: '关闭账户菜单' }))
    await user.click(within(screen.getByRole('group', { name: '转发格式' })).getByRole('button', { name: '正文优先' }))
    await screen.findByText('转发格式已更新')
    expect(mock).toHaveBeenCalledWith('/api/v1/workspaces/two/template', expect.objectContaining({ method: 'PATCH' }))
    expect(mock.mock.calls.some(([path, init]) => String(path).startsWith('/api/v1/workspaces/one/') && init?.method === 'PATCH')).toBe(false)
  })

  it('A 空间保存响应晚于切换到 B 时，只更新 A 的名称时区', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const second = { ...workspace, id: 'two', name: '第二空间', timezone: 'Europe/London' }
    let resolveSave!: (value: Response) => void
    const pendingSave = new Promise<Response>((resolve) => { resolveSave = resolve })
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input)
      if (path === '/api/v1/auth/me') return response({ ...session, workspaces: [workspace, second] })
      if (path === '/api/v1/system/status') return response({ status: 'available', external_delivery: 'available' })
      if (path === '/api/v1/workspaces/one/settings' && init?.method === 'PATCH') return pendingSave
      if (path === '/api/v1/workspaces/one/settings') return response({ name: workspace.name, timezone: workspace.timezone })
      if (path === '/api/v1/workspaces/two/settings') return response({ name: second.name, timezone: second.timezone })
      if (path.endsWith('/template')) return response({ layout: 'auto' })
      if (path.endsWith('/x-credential')) return response(defaultCred)
      throw new Error(`Unexpected request: ${path}`)
    }))
    const user = userEvent.setup()
    renderApp('/settings')
    const name = await screen.findByRole('textbox', { name: '工作空间名称' })
    await user.clear(name)
    await user.type(name, '编辑部')
    await user.click(screen.getByRole('button', { name: '保存' }))
    await user.click(screen.getByRole('button', { name: '账户与工作空间' }))
    await user.selectOptions(screen.getByRole('combobox', { name: '切换工作空间' }), 'two')
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('离开不会取消请求'))
    expect(await screen.findByRole('textbox', { name: '工作空间名称' })).toHaveValue('第二空间')
    await act(async () => { resolveSave(response({ name: '编辑部', timezone: 'UTC' })) })
    await user.click(screen.getByRole('button', { name: '账户与工作空间' }))
    expect(screen.getByRole('combobox', { name: '切换工作空间' })).toHaveValue('two')
    expect(screen.getByRole('option', { name: '第二空间' })).toBeInTheDocument()
    expect(screen.getByRole('option', { name: '编辑部' })).toHaveValue('one')
    await user.click(screen.getByRole('button', { name: '关闭账户菜单' }))
    expect(screen.getByRole('textbox', { name: '工作空间名称' })).toHaveValue('第二空间')
    expect(screen.getByRole('button', { name: /时区/ })).toHaveTextContent('伦敦')
  })

})
