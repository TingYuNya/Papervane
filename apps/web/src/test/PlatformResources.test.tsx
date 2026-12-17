import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { PlatformResourcesPanel } from '../components/PlatformResourcesPanel'
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
function install(pause?: () => Promise<Response>) {
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://test.local')
    if (url.pathname.endsWith('/pause-subscriptions')) return pause ? pause() : response({ target_type: 'workspace', target_id: 'w1', paused_count: 3 })
    const kind = url.pathname.split('/').at(-1)
    const items = kind === 'users' ? [{ id: 'u1', name: '明', telegram_id: '88', owned_workspaces: 1 }] : kind === 'workspaces' ? [{ id: 'w1', name: '团队空间', personal: false, owner_user_ids: ['u1'], active_channels: 2, active_subscriptions: 3, today_sent: null }] : []
    if (init?.method) throw new Error('unexpected mutation')
    return response({ kind, items, day_utc: '2026-10-16', owner_user_id: url.searchParams.get('owner_user_id'), workspace_id: url.searchParams.get('workspace_id'), next_cursor: null })
  })
  vi.stubGlobal('fetch', fetch)
  return fetch
}
async function ownerSpaces() { fireEvent.click(await screen.findByRole('button', { name: '查看 明 拥有的空间' })); await screen.findByRole('button', { name: '暂停空间 团队空间' }) }
afterEach(() => vi.unstubAllGlobals())
describe('platform resource lookup', () => {
  it('locates owned spaces and confirms exact owner and workspace before pause', async () => {
    const fetch = install(); render(<PlatformResourcesPanel />); await ownerSpaces()
    expect(screen.getByText(/今日发送 未知/)).toBeVisible()
    expect(screen.getByText('仅显示「明」拥有的空间')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '暂停空间 团队空间' }))
    expect(screen.getByRole('button', { name: '确认暂停此空间' })).toBeDisabled()
    fireEvent.click(screen.getByRole('checkbox', { name: '我已核对空间和影响范围' }))
    fireEvent.click(screen.getByRole('button', { name: '确认暂停此空间' }))
    expect(await screen.findByRole('status')).toHaveTextContent('已暂停「团队空间」的 3 条规则')
    expect(fetch).toHaveBeenCalledWith('/api/v1/admin/pause-subscriptions', expect.objectContaining({ body: JSON.stringify({ target_type: 'workspace', target_id: 'w1', confirmed: true, expected_owner_user_id: 'u1' }) }))
    expect(screen.getByRole('button', { name: '暂停空间 团队空间' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '刷新资源' }))
    await waitFor(() => expect(screen.getByRole('button', { name: '暂停空间 团队空间' })).toBeEnabled())
  })
  it('requires a new read after an unknown mutation result', async () => {
    install(async () => { throw new TypeError('network') }); render(<PlatformResourcesPanel />); await ownerSpaces()
    fireEvent.click(screen.getByRole('button', { name: '暂停空间 团队空间' })); fireEvent.click(screen.getByRole('checkbox')); fireEvent.click(screen.getByRole('button', { name: '确认暂停此空间' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('暂停结果未确定')
    expect(screen.getByRole('button', { name: '暂停空间 团队空间' })).toBeDisabled()
    expect(screen.queryByRole('region', { name: '确认暂停 团队空间' })).not.toBeInTheDocument()
  })
  it('drills into scoped resources and resets owner range', async () => {
    const fetch = install(); render(<PlatformResourcesPanel />); await ownerSpaces()
    fireEvent.click(screen.getByRole('button', { name: '查看频道' }))
    expect(await screen.findByText('没有匹配的资源')).toBeVisible()
    expect(fetch.mock.calls.some(call => String(call[0]).includes('channels?query=&limit=25&workspace_id=w1'))).toBe(true)
    expect(screen.queryByText('仅显示「明」拥有的空间')).not.toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('资源类型'), { target: { value: 'users' } })
    expect(await screen.findByRole('button', { name: '查看 明 拥有的空间' })).toBeVisible()
  })
  it('hides stale rows when authorization refresh fails', async () => {
    const fetch = install(); render(<PlatformResourcesPanel />); await ownerSpaces()
    fetch.mockImplementation(async () => response({ detail: '平台权限已撤销' }, 403))
    fireEvent.click(screen.getByRole('button', { name: '刷新资源' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('平台权限已撤销')
    expect(screen.queryByRole('button', { name: '暂停空间 团队空间' })).not.toBeInTheDocument()
  })
  it.each([{ owned_workspaces: -1 }, { username: { unsafe: true } }, { status: { unsafe: true } }])('rejects malformed resource fields %j', async malformed => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ kind: 'users', items: [{ id: 'u1', name: 'Bad', telegram_id: '1', owned_workspaces: 1, ...malformed }], day_utc: '2026-10-16', owner_user_id: null, workspace_id: null, next_cursor: null })))
    render(<PlatformResourcesPanel />)
    expect(await screen.findByRole('alert')).toHaveTextContent('平台资源格式异常')
  })
})
