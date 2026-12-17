import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { createMemoryRouter, RouterProvider, MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from '../App'
import { AlertsPage } from '../pages/AlertsPage'
import { consumeAlertLogin, parseAlertLink, rememberAlertLogin } from '../lib/alertLink'
const target = '/alerts?workspace=w2&channel=c1&event=e1'
const sample = { id: 'e1', code: 'queue_overdue', episode: 1, active: true, resolution: null, workspace_id: 'w2', channel_id: 'c1', channel_title: '目标频道', first_observed_at: '2026-10-16T00:00:00Z', last_observed_at: '2026-10-16T01:00:00Z', resolved_at: null, detail: { count: 3, since: null } }
const workspaces = [{ id: 'w1', name: '第一空间', role: 'owner' }, { id: 'w2', name: '目标空间', role: 'admin' }]
const auth = { user: { id: 'u1', telegram_id: 101, first_name: '合成', is_platform_admin: false }, workspaces, current_workspace: workspaces[0] }
function response(value: unknown, status = 200) { return new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } }) }
beforeEach(() => { window.sessionStorage.clear();window.history.replaceState(null, '', '/') })
afterEach(() => { vi.unstubAllGlobals();vi.unstubAllEnvs() })
function install() {
  const fetch = vi.fn(async (url: RequestInfo | URL) => {
    const path = String(url)
    if (path.endsWith('/auth/me')) return response(auth)
    if (path.endsWith('/system/status')) return response({})
    if (path.endsWith('/alerts/e1')) return response(sample)
    if (path.endsWith('/channels') || path.endsWith('/test-deliveries')) return response([])
    throw new Error(path)
  });vi.stubGlobal('fetch', fetch);return fetch
}
function mount(path = target) { render(<RouterProvider router={createMemoryRouter([{ path: '*', element: <App /> }], { initialEntries: [path] })} />) }
describe('restricted alert return', () => {
  it('round trips only fixed relative scoped alerts and consumes once', () => {
    rememberAlertLogin(target);expect(consumeAlertLogin()).toBe(target);expect(consumeAlertLogin()).toBeNull()
  })
  it.each(['https://evil.example/alerts?workspace=w2&channel=c1&event=e1', '//evil.example', '/alerts?workspace=w2&channel=c1&event=e1&event=e2', '/alerts?workspace=w2&channel=c1&event=e1&next=https://evil.example', '/alerts?workspace=w2&channel=%2F%2Fevil&event=e1', target+'#evil', '/alerts?workspace=w2&channel=c1', '/alerts?workspace=w2&channel=c1&event='+ 'a'.repeat(37)])('rejects unsafe or ambiguous return %s', path => expect(parseAlertLink(path)).toBeNull())
  it('rejects tampered and expired session storage', () => {
    window.sessionStorage.setItem('relaydesk.alert-login-return', JSON.stringify({ path: '//evil.example', expires: Date.now()+10000 }));expect(consumeAlertLogin()).toBeNull()
    window.sessionStorage.setItem('relaydesk.alert-login-return', JSON.stringify({ path: target, expires: 1 }));expect(consumeAlertLogin()).toBeNull()
  })
})
describe('scoped channel alert', () => {
  it('opens non-platform-admin target space over remembered space, then clears scope when switching', async () => {
    const fetch = install();window.sessionStorage.setItem('relaydesk.workspace.u1', 'w1');mount()
    await screen.findByText('目标频道')
    fireEvent.click(screen.getByRole('button', { name: '账户与工作空间' }))
    expect(screen.getByRole('combobox', { name: '切换工作空间' })).toHaveValue('w2')
    expect(fetch).toHaveBeenCalledWith('/api/v1/workspaces/w2/channels/c1/alerts/e1', expect.anything())
    fireEvent.change(screen.getByRole('combobox', { name: '切换工作空间' }), { target: { value: 'w1' } })
    await waitFor(() => expect(screen.queryByText('目标频道')).not.toBeInTheDocument())
    expect(fetch.mock.calls.some(([url]) => String(url).includes('/workspaces/w1/channels/c1/alerts'))).toBe(false)
  })
  it('restores a pending OIDC target after authenticated root callback', async () => {
    install();rememberAlertLogin(target);mount('/')
    expect(await screen.findByText('目标频道')).toBeVisible();expect(consumeAlertLogin()).toBeNull()
  })
  it('keeps anonymous Mini App alert scope through authentication', async () => {
    const fetch = install()
    const original = fetch.getMockImplementation()!
    fetch.mockImplementation(async url => String(url).endsWith('/auth/me') ? response({ detail: '未登录' }, 401) : String(url).endsWith('/auth/methods') ? response({ telegram_browser: false }) : String(url).endsWith('/auth/telegram/mini-app') ? response(auth) : original(url))
    vi.stubGlobal('Telegram', { WebApp: { initData: 'synthetic', ready: vi.fn(), expand: vi.fn() } })
    mount()
    fireEvent.click(await screen.findByRole('button', { name: '使用 Telegram 身份进入' }))
    expect(await screen.findByText('目标频道')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '账户与工作空间' }))
    expect(screen.getByRole('combobox', { name: '切换工作空间' })).toHaveValue('w2')
  })
  it('never falls back to the current space for missing or unauthorized scope', async () => {
    const fetch = install();mount('/alerts?workspace=unknown&channel=c1&event=e1')
    await screen.findByText('无法查看此频道告警')
    expect(fetch.mock.calls.some(([url]) => String(url).includes('/alerts/'))).toBe(false)
  })
  it('shows current observations and warns that resolved history is not delivery success', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...sample, active: false, resolution: 'condition_cleared' })))
    render(<MemoryRouter><AlertsPage workspaceId="w2" channelId="c1" eventId="e1" timezone="UTC" /></MemoryRouter>)
    expect(await screen.findByText('条件已解除')).toBeVisible()
    expect(screen.getByText(/条件解除不代表历史投递已经发送成功/)).toBeVisible()
  })
  it.each([['channel_permission_lost', '核对频道权限', '/channels'], ['source_invalid', '核对并验证来源', '/sources'], ['channel_failures', '核对频道投递记录', '/deliveries']] as const)('provides scoped actionable guidance for %s', async (code, label, href) => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...sample, code })))
    const onOpenWorkspace = vi.fn()
    render(<MemoryRouter><AlertsPage workspaceId="w2" channelId="c1" eventId="e1" timezone="UTC" onOpenWorkspace={onOpenWorkspace} /></MemoryRouter>)
    const link = await screen.findByRole('link', { name: label });expect(link).toHaveAttribute('href', href);fireEvent.click(link);expect(onOpenWorkspace).toHaveBeenCalledOnce()
  })
  it('hides old data after permission loss on refresh', async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response(sample)).mockResolvedValue(response({ detail: '告警不存在或无权查看' },404));vi.stubGlobal('fetch',fetch)
    render(<MemoryRouter><AlertsPage workspaceId="w2" channelId="c1" eventId="e1" timezone="UTC" /></MemoryRouter>)
    await screen.findByText('目标频道');fireEvent.click(screen.getByRole('button',{name:'刷新告警详情'}))
    expect(await screen.findByRole('alert')).toHaveTextContent('告警不存在或无权查看');expect(screen.queryByText('目标频道')).not.toBeInTheDocument()
  })
  it('rejects a response from another scope', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...sample, workspace_id: 'w1' })))
    render(<MemoryRouter><AlertsPage workspaceId="w2" channelId="c1" eventId="e1" timezone="UTC" /></MemoryRouter>)
    expect(await screen.findByRole('alert')).toHaveTextContent('告警详情格式异常');expect(screen.queryByText('目标频道')).not.toBeInTheDocument()
  })
})
