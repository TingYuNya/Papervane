import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import App from '../App'
import { WorkspaceInvitations } from '../components/WorkspaceInvitations'
import { InvitationEntry } from '../components/InvitationEntry'
import type { AuthSession } from '../lib/api'

const invitation = { client_request_id: '12345678-1234-4234-8234-123456789abc', id: 'i1', workspace_id: 'w1', role: 'viewer', status: 'pending', created_at: '2026-10-17T00:00:00Z', expires_at: '2026-10-24T00:00:00Z', revoked_at: null, accepted_at: null }
const pending: AuthSession = { user: { id: 'u1', telegram_id: 12, first_name: '小林', last_name: null, username: 'lin', photo_url: null, is_platform_admin: false, is_platform_owner: false, account_role: 'pending' }, workspaces: [], current_workspace: null }
const workspace = { id: 'w1', name: '编辑部', role: 'viewer' as const, timezone: 'UTC' }
const joined = { ...pending, user: { ...pending.user, account_role: 'member' }, workspaces: [workspace], current_workspace: workspace }
const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } })
afterEach(() => { vi.unstubAllGlobals(); window.sessionStorage.clear() })

describe('workspace invitations', () => {
  it('creates once, keeps the code only on screen, and restricts invitations to ordinary members', async () => {
    const fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? response({ invitation: { ...invitation, client_request_id: JSON.parse(String(init.body)).client_request_id }, code: 'one-time-code' }, 201) : response({ items: [] }))
    vi.stubGlobal('fetch', fetch)
    render(<WorkspaceInvitations userId="u1" workspaceId="w1" timezone="UTC" onAccessLost={vi.fn()} />)
    await waitFor(() => expect(screen.getByRole('button', { name: '生成邀请码' })).toBeEnabled())
    expect(screen.queryByRole('option', { name: '管理员' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '生成邀请码' }))
    expect(await screen.findByLabelText('生成的邀请码')).toHaveValue('one-time-code')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
    expect(fetch).toHaveBeenCalledWith('/api/v1/workspaces/w1/invitations', expect.objectContaining({ method: 'POST', body: expect.stringContaining('client_request_id') }))
    expect(window.localStorage.length).toBe(0)
    expect(window.sessionStorage.length).toBe(0)
    expect(window.location.href).not.toContain('one-time-code')
  })
  it('precisely reconciles a lost response, blocks new creation, and permits revoking the inaccessible code', async () => {
    let created: typeof invitation | null = null
    const fetch = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      if (String(url).endsWith('/revoke')) return response({ ...created, status: 'revoked' })
      if (init?.method === 'POST') { created = { ...invitation, client_request_id: JSON.parse(String(init.body)).client_request_id }; throw new TypeError('offline') }
      return response({ items: created ? [created] : [] })
    })
    vi.stubGlobal('fetch', fetch)
    render(<WorkspaceInvitations userId="u1" workspaceId="w1" timezone="UTC" onAccessLost={vi.fn()} />)
    await waitFor(() => expect(screen.getByRole('button', { name: '生成邀请码' })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: '生成邀请码' }))
    await screen.findByText(/请撤销这条邀请后重新生成/)
    expect(fetch.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
    expect(screen.getByRole('button', { name: '生成邀请码' })).toBeDisabled()
    expect(screen.queryByLabelText('生成的邀请码')).not.toBeInTheDocument()
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining('?client_request_id='), expect.anything())
    expect(JSON.stringify(window.sessionStorage)).not.toContain('one-time-code')
    fireEvent.click(screen.getByRole('button', { name: '撤销未收到的邀请码' }))
    await waitFor(() => expect(screen.getByRole('button', { name: '生成邀请码' })).toBeEnabled())
  })
  it('retains the same creation id across unmount and safely retries only that intent', async () => {
    const ids: string[] = []
    const fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method !== 'POST') return response({ items: [] })
      const id = JSON.parse(String(init.body)).client_request_id; ids.push(id)
      if (ids.length === 1) throw new TypeError('offline')
      return response({ invitation: { ...invitation, client_request_id: id }, code: 'recovered-code' })
    })
    vi.stubGlobal('fetch', fetch)
    const view = render(<WorkspaceInvitations userId="u1" workspaceId="w1" timezone="UTC" onAccessLost={vi.fn()} />)
    await waitFor(() => expect(screen.getByRole('button', { name: '生成邀请码' })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: '生成邀请码' }))
    await screen.findByText(/尚未找到原请求/)
    view.unmount(); render(<WorkspaceInvitations userId="u1" workspaceId="w1" timezone="UTC" onAccessLost={vi.fn()} />)
    await screen.findByText(/尚未找到原请求/)
    expect(screen.getByRole('button', { name: '生成邀请码' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '重试生成同一邀请' }))
    expect(await screen.findByLabelText('生成的邀请码')).toHaveValue('recovered-code')
    expect(ids).toHaveLength(2); expect(ids[0]).toBe(ids[1])
  })
  it('preserves an in-flight lock across collapse and reopening', async () => {
    let resolve!: (value: Response) => void
    let requestId = ''
    const fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === 'POST') { requestId = JSON.parse(String(init.body)).client_request_id; return new Promise<Response>(done => { resolve = done }) }
      return response({ items: requestId ? [{ ...invitation, status: 'revoked', client_request_id: requestId }] : [] })
    })
    vi.stubGlobal('fetch', fetch)
    const view = render(<WorkspaceInvitations userId="u1" workspaceId="w1" timezone="UTC" onAccessLost={vi.fn()} />)
    await waitFor(() => expect(screen.getByRole('button', { name: '生成邀请码' })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: '生成邀请码' })); view.unmount()
    render(<WorkspaceInvitations userId="u1" workspaceId="w1" timezone="UTC" onAccessLost={vi.fn()} />)
    await screen.findByText(/原操作仍在处理中/)
    expect(screen.getByRole('button', { name: '生成邀请码' })).toBeDisabled()
    expect(screen.getByRole('button', { name: '重试生成同一邀请' })).toBeDisabled()
    resolve(response({ invitation: { ...invitation, client_request_id: requestId }, code: 'not-rendered' }))
    await new Promise(done => setTimeout(done, 0))
    fireEvent.click(screen.getByRole('button', { name: '重新读取邀请状态' }))
    await screen.findByText(/原邀请已撤销/)
    expect(fetch.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
  })
  it('treats initial read permission loss as lost access', async () => {
    const lost = vi.fn()
    vi.stubGlobal('fetch', vi.fn(async () => response({ detail: 'denied' }, 403)))
    render(<WorkspaceInvitations userId="u1" workspaceId="w1" timezone="UTC" onAccessLost={lost} />)
    await waitFor(() => expect(lost).toHaveBeenCalledOnce())
    expect(screen.getByRole('button', { name: '生成邀请码' })).toBeDisabled()
    expect(screen.queryByText(/近期邀请/)).not.toBeInTheDocument()
  })
  it.each([401, 403])('clears invitation data on lost access %s', async status => {
    const lost = vi.fn()
    vi.stubGlobal('fetch', vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? response({ detail: 'denied' }, status) : response({ items: [invitation] })))
    render(<WorkspaceInvitations userId="u1" workspaceId="w1" timezone="UTC" onAccessLost={lost} />)
    await waitFor(() => expect(screen.getByRole('button', { name: '生成邀请码' })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: '生成邀请码' }))
    await waitFor(() => expect(lost).toHaveBeenCalledOnce())
    expect(screen.queryByText('近期邀请 · 1')).not.toBeInTheDocument()
  })
  it('accepts once and hands the returned workspace session to the app', async () => {
    const done = vi.fn()
    const fetch = vi.fn(async () => response(joined)); vi.stubGlobal('fetch', fetch)
    render(<InvitationEntry onJoined={done} />)
    fireEvent.change(screen.getByRole('textbox', { name: '邀请码' }), { target: { value: '  private-code  ' } })
    fireEvent.click(screen.getByRole('button', { name: '加入工作空间' }))
    await waitFor(() => expect(done).toHaveBeenCalledWith(joined))
    expect(fetch).toHaveBeenCalledWith('/api/v1/invitations/accept', expect.objectContaining({ method: 'POST', body: JSON.stringify({ code: 'private-code' }) }))
  })
  it('keeps request recovery isolated between administrators of the same workspace', async () => {
    let requestId = ''
    let posts = 0
    vi.stubGlobal('fetch', vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method !== 'POST') return response({ items: [] })
      const id = JSON.parse(String(init.body)).client_request_id
      if (++posts === 1) { requestId = id; throw new TypeError('offline') }
      expect(id).toBe(requestId)
      return response({ invitation: { ...invitation, client_request_id: id }, code: 'private-retry-code' })
    }))
    const first = render(<WorkspaceInvitations userId="actor-one" workspaceId="w1" timezone="UTC" onAccessLost={vi.fn()} />)
    await waitFor(() => expect(screen.getByRole('button', { name: '生成邀请码' })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: '生成邀请码' }))
    await screen.findByText(/尚未找到原请求/); first.unmount()
    const second = render(<WorkspaceInvitations userId="actor-two" workspaceId="w1" timezone="UTC" onAccessLost={vi.fn()} />)
    await waitFor(() => expect(screen.getByRole('button', { name: '生成邀请码' })).toBeEnabled())
    expect(screen.queryByRole('button', { name: '重试生成同一邀请' })).not.toBeInTheDocument()
    second.unmount()
    render(<WorkspaceInvitations userId="actor-one" workspaceId="w1" timezone="UTC" onAccessLost={vi.fn()} />)
    await screen.findByText(/尚未找到原请求/)
    fireEvent.click(screen.getByRole('button', { name: '重试生成同一邀请' }))
    expect(await screen.findByLabelText('生成的邀请码')).toHaveValue('private-retry-code')
  })
  it('retries the same acceptance code after a lost response and enters the intended workspace', async () => {
    let count = 0
    const done = vi.fn()
    const fetch = vi.fn(async () => ++count === 1 ? response({ detail: 'response lost' }, 503) : response(joined))
    vi.stubGlobal('fetch', fetch)
    render(<InvitationEntry onJoined={done} />)
    fireEvent.change(screen.getByRole('textbox', { name: '邀请码' }), { target: { value: 'same-invitation' } })
    fireEvent.click(screen.getByRole('button', { name: '加入工作空间' }))
    await screen.findByText(/可重试同一邀请码/)
    expect(done).not.toHaveBeenCalled()
    expect(screen.getByRole('textbox', { name: '邀请码' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '重试加入工作空间' }))
    await waitFor(() => expect(done).toHaveBeenCalledWith(joined))
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(fetch).toHaveBeenNthCalledWith(2, '/api/v1/invitations/accept', expect.objectContaining({ body: JSON.stringify({ code: 'same-invitation' }) }))
  })
  it('explains an expired invitation while retaining the input', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ detail: '邀请已失效或过期，请向管理员获取新邀请' }, 410)))
    render(<InvitationEntry onJoined={vi.fn()} />)
    fireEvent.change(screen.getByRole('textbox', { name: '邀请码' }), { target: { value: 'expired-code' } })
    fireEvent.click(screen.getByRole('button', { name: '加入工作空间' }))
    await screen.findByText(/邀请已失效或过期/)
    expect(screen.getByRole('textbox', { name: '邀请码' })).toHaveValue('expired-code')
  })
  it('keeps uninvited users outside business navigation while allowing onboarding help, including direct business URLs', async () => {
    const fetch = vi.fn<(url: RequestInfo | URL) => Promise<Response>>(async () => response(pending)); vi.stubGlobal('fetch', fetch)
    render(<RouterProvider router={createMemoryRouter([{ path: '*', element: <App /> }], { initialEntries: ['/rules'] })} />)
    await screen.findByRole('heading', { name: '欢迎，开始你的第一条转发' })
    expect(screen.queryByRole('navigation', { name: '主要导航' })).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: '转发规则' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '退出登录' })).toBeEnabled()
    expect(screen.getByRole('textbox', { name: '空间开通码' })).toBeEnabled()
    expect(fetch.mock.calls.every(([url]) => url === '/api/v1/auth/me')).toBe(true)
  })
  it('allows a platform owner without a workspace to provision their first space', async () => {
    const owner = { ...pending, user: { ...pending.user, is_platform_owner: true, is_platform_admin: true, account_role: 'owner' } }
    vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL) => String(url) === '/api/v1/auth/me' ? response(owner) : String(url).startsWith('/api/v1/admin/access?') ? response({ current_user_id: 'u1', owner_count: 1, next_cursor: null, items: [{ id: 'u1', name: '小林', username: 'lin', telegram_id: '12', account_role: 'owner', workspaces: [] }] }) : response({})))
    render(<RouterProvider router={createMemoryRouter([{ path: '*', element: <App /> }])} />)
    fireEvent.click(await screen.findByText('已注册用户与权限管理', {}, { timeout: 5000 }))
    expect(await screen.findByRole('button', { name: '为 小林 开通工作空间' })).toBeEnabled()
    expect(screen.queryByRole('textbox', { name: '邀请码' })).not.toBeInTheDocument()
  })
})
