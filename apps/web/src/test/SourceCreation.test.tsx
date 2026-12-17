import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { SourcesPage } from '../pages/SourcesPage'
const source = { id: 's', username: 'sample', display_name: '样本', x_user_id: '123', source_status: 'active', workspace_status: 'enabled' }
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })
async function compose() {
  fireEvent.click(await screen.findByRole('button', { name: '添加 X 账号' }))
  fireEvent.change(screen.getByLabelText('X 用户名'), { target: { value: 'https://x.com/sample' } })
}
it('keeps the username and explains verification failure without claiming success', async () => {
  const notify = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? response({ detail: 'X 账号不存在' }, 422) : response([])))
  render(<MemoryRouter><SourcesPage workspaceId="w" role="owner" notify={notify} /></MemoryRouter>); await compose()
  fireEvent.click(screen.getByRole('button', { name: '验证并添加账号' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('X 账号不存在')
  expect(screen.getByLabelText('X 用户名')).toHaveValue('https://x.com/sample')
  expect(screen.getByRole('button', { name: '验证并添加账号' })).toBeEnabled()
  expect(notify).not.toHaveBeenCalled()
})
it('blocks duplicate submissions while verification runs and removes the separate verify action', async () => {
  let resolve!: (value: Response) => void
  const notify = vi.fn(), fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? new Promise<Response>(done => { resolve = done }) : response([]))
  vi.stubGlobal('fetch', fetch); render(<MemoryRouter><SourcesPage workspaceId="w" role="owner" notify={notify} /></MemoryRouter>); await compose()
  fireEvent.click(screen.getByRole('button', { name: '验证并添加账号' }))
  expect(screen.getByRole('button', { name: '正在验证账号…' })).toBeDisabled()
  expect(screen.getByLabelText('X 用户名')).toBeDisabled()
  fireEvent.submit(screen.getByLabelText('X 用户名').closest('form')!)
  expect(fetch.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
  await act(async () => resolve(response(source, 201)))
  expect(notify).toHaveBeenCalledWith('X 账号已验证并添加，可以直接创建转发规则。')
  expect(screen.queryByRole('button', { name: /验证账号|重新验证/ })).not.toBeInTheDocument()
})
it('reads the matching account after a lost response instead of posting twice', async () => {
  let written = false
  const notify = vi.fn(), fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === 'POST') { written = true; throw new TypeError('response lost') }
    return response(written ? [source] : [])
  })
  vi.stubGlobal('fetch', fetch); render(<MemoryRouter><SourcesPage workspaceId="w" role="owner" notify={notify} /></MemoryRouter>); await compose()
  fireEvent.click(screen.getByRole('button', { name: '验证并添加账号' }))
  fireEvent.click(await screen.findByRole('button', { name: '读取关注列表核对' }))
  await waitFor(() => expect(notify).toHaveBeenCalledWith('该账号已在关注列表中，本次验证结果仍需核对。'))
  expect(fetch.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
})
it('does not treat a pending verification response as added successfully', async () => {
  const notify = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? response({ ...source, source_status: 'pending_verification' }) : response([])))
  render(<MemoryRouter><SourcesPage workspaceId="w" role="owner" notify={notify} /></MemoryRouter>); await compose()
  fireEvent.click(screen.getByRole('button', { name: '验证并添加账号' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('账号验证结果未完整返回')
  expect(notify).not.toHaveBeenCalled()
})
it('allows a deliberate retry after API failure and an empty readback, preserving the username', async () => {
  let posts = 0
  const notify = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? ++posts === 1 ? response({ detail: 'X API 暂不可用' }, 503) : response(source) : response([])))
  render(<MemoryRouter><SourcesPage workspaceId="w" role="owner" notify={notify} /></MemoryRouter>); await compose()
  fireEvent.click(screen.getByRole('button', { name: '验证并添加账号' }))
  fireEvent.click(await screen.findByRole('button', { name: '读取关注列表核对' }))
  await screen.findByText('尚未找到验证通过的账号，可检查凭证、额度与用户名后重试。')
  expect(screen.getByLabelText('X 用户名')).toHaveValue('https://x.com/sample')
  fireEvent.click(screen.getByRole('button', { name: '验证并添加账号' }))
  await waitFor(() => expect(notify).toHaveBeenCalledOnce())
  expect(posts).toBe(2)
})
it('updates a formerly invalid account once without enabling a disabled workspace source', async () => {
  const notify = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? response({ ...source, workspace_status: 'disabled' }) : response([{ ...source, source_status: 'invalid', workspace_status: 'disabled' }])))
  render(<MemoryRouter><SourcesPage workspaceId="w" role="owner" notify={notify} /></MemoryRouter>)
  await screen.findByText(/可重试自动验证/); await compose()
  fireEvent.click(screen.getByRole('button', { name: '验证并添加账号' }))
  await waitFor(() => expect(notify).toHaveBeenCalledWith('X 账号已通过验证，当前空间仍保持停用。'))
  expect(screen.getAllByRole('heading', { name: '样本' })).toHaveLength(1)
  expect(screen.getByRole('button', { name: '启用 @sample' })).toBeEnabled()
  expect(screen.getByText('请先启用此账号')).toBeInTheDocument()
  expect(screen.queryByText('可选择此账号')).not.toBeInTheDocument()
})
it('does not claim the latest credential verification succeeded from an already active historical record', async () => {
  const notify = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? response({ detail: '当前凭证验证失败' }, 503) : response([source])))
  render(<MemoryRouter><SourcesPage workspaceId="w" role="owner" notify={notify} /></MemoryRouter>); await compose()
  fireEvent.click(screen.getByRole('button', { name: '验证并添加账号' }))
  fireEvent.click(await screen.findByRole('button', { name: '读取关注列表核对' }))
  await waitFor(() => expect(notify).toHaveBeenCalledWith('该账号已在关注列表中，本次验证结果仍需核对。'))
  expect(notify).not.toHaveBeenCalledWith(expect.stringContaining('已确认账号验证通过'))
})

function LocationSearch() { return <output aria-label="当前筛选地址">{useLocation().search}</output> }

it.each([false, true])('reveals the added account after old search and status filters, lost response: %s', async lostResponse => {
  let written = false
  const notify = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === 'POST') {
      written = true
      if (lostResponse) throw new TypeError('response lost')
      return response(source, 201)
    }
    return response(written ? [source] : [{ ...source, id: 'old', username: 'old', display_name: '旧账号', source_status: 'invalid' }])
  }))
  render(<MemoryRouter initialEntries={['/sources?status=attention&keep=value']}><SourcesPage workspaceId="w" role="owner" notify={notify} /><LocationSearch /></MemoryRouter>)
  await screen.findByRole('heading', { name: '旧账号' })
  fireEvent.change(screen.getByRole('searchbox', { name: '搜索 X 账号' }), { target: { value: 'old' } })
  await compose()
  fireEvent.click(screen.getByRole('button', { name: '验证并添加账号' }))
  if (lostResponse) fireEvent.click(await screen.findByRole('button', { name: '读取关注列表核对' }))
  expect(await screen.findByRole('heading', { name: '样本' })).toBeVisible()
  expect(screen.getByRole('searchbox', { name: '搜索 X 账号' })).toHaveValue('')
  const statusGroup = screen.getByRole('group', { name: '来源状态' })
  expect(within(statusGroup).getByRole('button', { name: '全部' })).toHaveAttribute('aria-pressed', 'true')
  expect(screen.getByLabelText('当前筛选地址')).toHaveTextContent('?keep=value')
  expect(notify).toHaveBeenCalledOnce()
})
