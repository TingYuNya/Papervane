import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { WorkspaceCodes } from '../components/WorkspaceCodes'
import { WorkspaceCodeEntry } from '../components/WorkspaceCodeEntry'
import { createWorkspaceCode, fetchWorkspaceCodes, redeemWorkspaceCode } from '../lib/api'

const record = { id: 'code-one', label: '新用户', max_uses: 5, used_count: 2, remaining_uses: 3, status: 'pending', expires_at: '2026-11-01T00:00:00Z', revoked_at: null, created_at: '2026-10-18T00:00:00Z', client_request_id: '12345678-1234-4234-8234-123456789012' }
const joined = { user: { id: 'user-one' }, workspaces: [{ id: 'new-space', role: 'owner' }], current_workspace: { id: 'new-space', role: 'owner' } }
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })
afterEach(() => { sessionStorage.clear(); vi.unstubAllGlobals(); vi.restoreAllMocks() })
async function create() { await waitFor(() => expect(screen.getByRole('button', { name: '生成空间开通码' })).toBeEnabled()); fireEvent.click(screen.getByRole('button', { name: '生成空间开通码' })) }
it('creates the chosen user allowance once and never persists plaintext code', async () => {
  const fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? response({ code_record: { ...record, max_uses: 12, used_count: 0, remaining_uses: 12, client_request_id: JSON.parse(String(init.body)).client_request_id }, code: 'secret-code' }) : response({ items: [record] }))
  vi.stubGlobal('fetch', fetch); render(<WorkspaceCodes actorId="owner" timezone="UTC" />)
  await waitFor(() => expect(screen.getByLabelText('可使用人数')).toBeEnabled())
  fireEvent.change(screen.getByLabelText('可使用人数'), { target: { value: '12' } }); await create()
  expect(await screen.findByLabelText('生成的空间开通码')).toHaveValue('secret-code')
  expect(screen.getByLabelText('生成的空间开通码')).toHaveFocus()
  expect(sessionStorage.length).toBe(0)
  expect(fetch.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
  expect(JSON.parse(String(fetch.mock.calls.find(([, init]) => init?.method === 'POST')?.[1]?.body))).toMatchObject({ max_uses: 12, expires_in_days: 7 })
})
it('recovers a lost creation response with an exact request lookup and revokes the unread code', async () => {
  let created: typeof record | null = null
  const fetch = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    if (String(url).endsWith('/revoke')) return response({ code_record: { ...created, status: 'revoked', revoked_at: record.created_at } })
    if (init?.method === 'POST') { created = { ...record, client_request_id: JSON.parse(String(init.body)).client_request_id }; throw new TypeError('offline') }
    return response({ items: created ? [created] : [] })
  })
  vi.stubGlobal('fetch', fetch); render(<WorkspaceCodes actorId="owner" timezone="UTC" />); await create()
  await screen.findByText(/开通码已生成，但未完整收到/)
  expect(screen.getByRole('button', { name: '生成空间开通码' })).toBeDisabled()
  expect(fetch.mock.calls.some(([url]) => String(url).includes('client_request_id='))).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: '撤销未收到的开通码' }))
  await screen.findByText('开通码已撤销，已创建的工作空间不受影响。')
  expect(sessionStorage.length).toBe(0)
})
it('retries the same create request after remount and isolates it from another actor', async () => {
  let posts = 0, requestId = ''
  vi.stubGlobal('fetch', vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method !== 'POST') return response({ items: [] })
    const id = JSON.parse(String(init.body)).client_request_id
    if (++posts === 1) { requestId = id; throw new TypeError('offline') }
    expect(id).toBe(requestId)
    return response({ code_record: { ...record, client_request_id: id }, code: 'retried-code' })
  }))
  const first = render(<WorkspaceCodes actorId="one" timezone="UTC" />); await create(); await screen.findByText(/尚未找到原请求/); first.unmount()
  const second = render(<WorkspaceCodes actorId="two" timezone="UTC" />)
  await waitFor(() => expect(screen.getByRole('button', { name: '生成空间开通码' })).toBeEnabled())
  expect(screen.queryByRole('button', { name: '重试生成同一开通码' })).not.toBeInTheDocument(); second.unmount()
  render(<WorkspaceCodes actorId="one" timezone="UTC" />); await screen.findByText(/尚未找到原请求/)
  fireEvent.click(screen.getByRole('button', { name: '重试生成同一开通码' }))
  expect(await screen.findByLabelText('生成的空间开通码')).toHaveValue('retried-code')
})
it.each([401, 403])('clears code data and prevents further actions after access loss %s', async status => {
  vi.stubGlobal('fetch', vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? response({ detail: 'denied' }, status) : response({ items: [record] })))
  render(<WorkspaceCodes actorId="owner" timezone="UTC" />); await create()
  await screen.findByText(/开通码资料已清空/)
  expect(screen.queryByText('新用户')).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: '生成空间开通码' })).toBeDisabled()
  expect(screen.queryByText('正在读取空间开通码…')).not.toBeInTheDocument()
})
it('ignores a former actor in-flight response after switching accounts', async () => {
  let resolve!: (value: Response) => void, pendingId = ''
  vi.stubGlobal('fetch', vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === 'POST') { pendingId = JSON.parse(String(init.body)).client_request_id; return new Promise<Response>(done => { resolve = done }) }
    return response({ items: [] })
  }))
  const view = render(<WorkspaceCodes actorId="one" timezone="UTC" />); await create()
  view.rerender(<WorkspaceCodes actorId="two" timezone="UTC" />)
  await act(async () => resolve(response({ code_record: { ...record, client_request_id: pendingId }, code: 'former-code' })))
  expect(screen.queryByDisplayValue('former-code')).not.toBeInTheDocument()
})
it('requires one revoke confirmation and keeps previously created spaces explicitly intact', async () => {
  const fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? response({ code_record: { ...record, status: 'revoked', revoked_at: record.created_at } }) : response({ items: [record] }))
  vi.stubGlobal('fetch', fetch); render(<WorkspaceCodes actorId="owner" timezone="UTC" />)
  fireEvent.click(await screen.findByRole('button', { name: '撤销开通码' }))
  expect(screen.getByText('仅阻止后续使用，已创建空间保留。')).toBeInTheDocument()
  expect(fetch.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(false)
  fireEvent.click(screen.getByRole('button', { name: '确认撤销开通码' }))
  await screen.findByText('开通码已撤销，已创建的工作空间不受影响。')
})
it('redeems a trimmed code and workspace name, retrying unchanged after a lost response', async () => {
  const done = vi.fn(); let calls = 0
  const fetch = vi.fn(async () => ++calls === 1 ? response({ detail: 'lost' }, 503) : response(joined)); vi.stubGlobal('fetch', fetch)
  render(<WorkspaceCodeEntry onCreated={done} onSessionExpired={vi.fn()} />)
  fireEvent.change(screen.getByLabelText('空间开通码'), { target: { value: '  my-code  ' } }); fireEvent.change(screen.getByLabelText('新工作空间名称'), { target: { value: '  我的空间  ' } })
  fireEvent.click(screen.getByRole('button', { name: '创建我的工作空间' }))
  await screen.findByText(/不会重复创建或扣除名额/)
  expect(screen.getByLabelText('空间开通码')).toBeDisabled(); expect(screen.getByLabelText('新工作空间名称')).toBeDisabled()
  fireEvent.click(screen.getByRole('button', { name: '核对并进入我的空间' }))
  await waitFor(() => expect(done).toHaveBeenCalledWith(joined))
  expect(fetch).toHaveBeenNthCalledWith(2, '/api/v1/workspace-codes/redeem', expect.objectContaining({ body: JSON.stringify({ code: 'my-code', name: '我的空间' }) }))
})
it('retains editable fields for exhausted codes and clears code on expired login', async () => {
  let status = 409; const expired = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async () => response({ detail: '开通码名额已用完' }, status)))
  render(<WorkspaceCodeEntry onCreated={vi.fn()} onSessionExpired={expired} />)
  fireEvent.change(screen.getByLabelText('空间开通码'), { target: { value: 'full-code' } }); fireEvent.click(screen.getByRole('button', { name: '创建我的工作空间' }))
  await screen.findByText('开通码名额已用完'); expect(screen.getByLabelText('空间开通码')).toBeEnabled()
  status = 401; fireEvent.click(screen.getByRole('button', { name: '创建我的工作空间' }))
  await waitFor(() => expect(expired).toHaveBeenCalledOnce()); expect(screen.getByLabelText('空间开通码')).toHaveValue('')
})
it('rejects inconsistent list counts, mismatched creation identities and inconsistent redemption memberships', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => response({ items: [{ ...record, remaining_uses: 99 }] })))
  await expect(fetchWorkspaceCodes()).rejects.toThrow('数据格式异常')
  vi.stubGlobal('fetch', vi.fn(async () => response({ code_record: record, code: 'secret' })))
  await expect(createWorkspaceCode({ label: '', max_uses: 5, expires_in_days: 7, client_request_id: '22345678-1234-4234-8234-123456789012' })).rejects.toThrow('未完整返回')
  vi.stubGlobal('fetch', vi.fn(async () => response({ ...joined, current_workspace: { id: 'new-space', role: 'viewer' } })))
  await expect(redeemWorkspaceCode('code', 'space')).rejects.toThrow('未完整返回')
  vi.stubGlobal('fetch', vi.fn(async () => response({ ...joined, workspaces: [{ id: 'new-space', role: 'viewer' }], current_workspace: { id: 'new-space', role: 'viewer' } })))
  expect((await redeemWorkspaceCode('code', 'space')).current_workspace?.role).toBe('viewer')
})
it('stops loading on a denied initial read', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => response({ detail: 'denied' }, 403)))
  render(<WorkspaceCodes actorId="owner" timezone="UTC" />)
  await screen.findByText(/开通码资料已清空/)
  expect(screen.queryByText('正在读取空间开通码…')).not.toBeInTheDocument()
})
it('continues with an in-memory request identity when session storage is unavailable', async () => {
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new DOMException('blocked', 'SecurityError') })
  vi.spyOn(Storage.prototype, 'removeItem').mockImplementation(() => { throw new DOMException('blocked', 'SecurityError') })
  vi.stubGlobal('fetch', vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? response({ code_record: { ...record, client_request_id: JSON.parse(String(init.body)).client_request_id }, code: 'memory-code' }) : response({ items: [] })))
  render(<WorkspaceCodes actorId="owner" timezone="UTC" />); await create()
  expect(await screen.findByLabelText('生成的空间开通码')).toHaveValue('memory-code')
  expect(screen.getByRole('button', { name: '生成空间开通码' })).toBeEnabled()
})
it('does not activate a returned session after the redemption component unmounts', async () => {
  let resolve!: (value: Response) => void
  vi.stubGlobal('fetch', vi.fn(async () => new Promise<Response>(done => { resolve = done })))
  const done = vi.fn(), view = render(<WorkspaceCodeEntry onCreated={done} onSessionExpired={vi.fn()} />)
  fireEvent.change(screen.getByLabelText('空间开通码'), { target: { value: 'code' } }); fireEvent.click(screen.getByRole('button', { name: '创建我的工作空间' }))
  view.unmount(); await act(async () => resolve(response(joined)))
  expect(done).not.toHaveBeenCalled()
})
