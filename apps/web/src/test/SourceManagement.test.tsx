import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { SourcesPage } from '../pages/SourcesPage'

const source = { id: 's', username: 'sample', display_name: '合成来源', source_status: 'active', workspace_status: 'enabled', x_user_id: '123' }
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })
afterEach(() => vi.unstubAllGlobals())
function mount(role: 'owner' | 'viewer' = 'owner', path = '/') { render(<MemoryRouter initialEntries={[path]}><SourcesPage workspaceId="w" role={role} notify={vi.fn()} /></MemoryRouter>) }

it('取消关注先说明影响并确认，成功后移除当前空间卡片', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(response([source])).mockResolvedValueOnce(response({ source_id: 's', removed: true, paused_subscriptions: 2, skipped_deliveries: 3 }))
  vi.stubGlobal('fetch', fetch); mount()
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: '取消关注 @sample' }))
  const dialog = screen.getByRole('dialog')
  expect(dialog).toHaveTextContent('历史投递和规则会保留，其他工作空间不受影响')
  expect(fetch).toHaveBeenCalledTimes(1)
  await user.click(within(dialog).getByRole('button', { name: '确认取消关注' }))
  await waitFor(() => expect(screen.queryByText('@sample')).not.toBeInTheDocument())
  expect(fetch.mock.calls[1]).toEqual(['/api/v1/workspaces/w/x-sources/s/unfollow', expect.objectContaining({ method: 'POST', body: '{"confirmed":true}' })])
})

it('网络未知先重新读取，已移除不再发第二次取消请求', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(response([source])).mockRejectedValueOnce(new TypeError('network')).mockResolvedValueOnce(response([]))
  vi.stubGlobal('fetch', fetch); mount()
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: '取消关注 @sample' }))
  await user.click(screen.getByRole('button', { name: '确认取消关注' }))
  expect(await screen.findByText(/请求结果尚不明确/)).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: '确认取消关注' })).not.toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '读取最新结果' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  expect(fetch.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
})

it('明确403保留来源与错误，viewer无取消入口', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(response([source])).mockResolvedValueOnce(response({ detail: '没有管理权限' }, 403)))
  mount(); const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: '取消关注 @sample' }))
  await user.click(screen.getByRole('button', { name: '确认取消关注' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('没有管理权限')
  expect(screen.getByText('@sample')).toBeInTheDocument()
})

it('来源状态深链限定结果且只读成员不能取消', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response([source, { ...source, id: 's2', username: 'disabled', source_status: 'invalid' }])))
  mount('viewer', '/?status=active')
  await screen.findByText('@sample')
  expect(screen.queryByText('@disabled')).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /取消关注/ })).not.toBeInTheDocument()
})


it('关闭并重开未知取消结果，仍须先读取，不可绕过核对重试', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(response([source])).mockRejectedValueOnce(new TypeError('network')).mockResolvedValueOnce(response([source]))
  vi.stubGlobal('fetch', fetch); mount()
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: '取消关注 @sample' }))
  await user.click(screen.getByRole('button', { name: '确认取消关注' }))
  await screen.findByText(/请求结果尚不明确/)
  await user.click(screen.getByRole('button', { name: '取消' }))
  await user.click(screen.getByRole('button', { name: '取消关注 @sample' }))
  expect(screen.queryByRole('button', { name: '确认取消关注' })).not.toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '读取最新结果' }))
  expect(await screen.findByRole('button', { name: '确认取消关注' })).toBeEnabled()
  expect(fetch.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
})

it('X 账号页顶部展示返回设置入口与标题计数', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response([source])))
  mount('owner', '/sources')
  await screen.findByText('@sample')
  expect(screen.queryByRole('navigation', { name: '转发配置切换' })).not.toBeInTheDocument()
  expect(screen.getByRole('link', { name: '返回设置' })).toHaveAttribute('href', '/settings')
  expect(screen.getByRole('heading', { level: 1, name: 'X 账号' })).toBeVisible()
  expect(screen.getByText('1 个账号 · 1 个可用')).toBeVisible()
})
