import { act, fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { PlatformAccessPanel } from '../components/PlatformAccessPanel'

const space = { id: 'workspace-one', member_id: 'member-one', name: '编辑部', role: 'owner' }
const second = { id: 'workspace-two', member_id: 'member-two', name: '观察室', role: 'viewer' }
const actor = { id: 'owner-account', name: '平台所有者', username: 'platform', telegram_id: '101', account_role: 'owner', workspaces: [{ ...space, member_id: 'self-member' }] }
const user = { id: 'target', name: '空间负责人', username: 'editor', telegram_id: '9007199254740993', account_role: 'admin', workspaces: [space, second] }
const page = (target = user, actorId = actor.id) => ({ current_user_id: actorId, owner_count: 1, next_cursor: null, items: [{ ...actor, id: actorId }, target] })
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
const manageName = '管理 空间负责人 在 编辑部 的权限'
async function edit() { fireEvent.click(await screen.findByRole('button', { name: manageName })) }
async function role(value: string) { await edit(); fireEvent.change(screen.getByLabelText('编辑部的角色'), { target: { value } }); fireEvent.click(screen.getByRole('button', { name: '保存权限' })) }
async function revoke() { await edit(); fireEvent.click(screen.getByRole('button', { name: '撤回授权' })) }
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

describe('platform per-workspace authorization', () => {
  it('shows each space scope, hides controls for platform owners, and saves an ordinary role once', async () => {
    const start = { ...user, workspaces: [{ ...space, role: 'admin' }, second] }
    const fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'PATCH' ? response({ user: { ...start, account_role: 'member', workspaces: [{ ...space, role: 'operator' }, second] } }) : response(page(start)))
    vi.stubGlobal('fetch', fetch)
    const refresh = vi.fn().mockResolvedValue(undefined)
    render(<PlatformAccessPanel actorId={actor.id} onWorkspaceCreated={refresh} />)
    await role('operator')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /管理 平台所有者/ })).not.toBeInTheDocument()
    await screen.findByText('已将 空间负责人 在「编辑部」的角色改为操作员。')
    expect(fetch).toHaveBeenCalledWith('/api/v1/admin/access/target/workspaces/workspace-one', expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ role: 'operator', expected_role: 'admin', expected_member_id: 'member-one' }) }))
    expect(screen.getByText('观察室')).toBeInTheDocument()
    expect(refresh).toHaveBeenCalledOnce()
    expect(fetch.mock.calls.filter(([, init]) => init?.method === 'PATCH')).toHaveLength(1)
  })
  it('demotes an owner with one focused confirmation and no typed phrase or checkbox', async () => {
    const fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'PATCH' ? response({ user: { ...user, workspaces: [{ ...space, role: 'admin' }, second] } }) : response(page()))
    vi.stubGlobal('fetch', fetch)
    const root = document.createElement('div'); root.id = 'root'; document.body.append(root)
    const view = render(<PlatformAccessPanel actorId={actor.id} />, { container: root })
    const userAction = userEvent.setup()
    await role('admin')
    const dialog = screen.getByRole('dialog')
    expect(dialog).toHaveAttribute('aria-modal', 'true')
    expect(dialog).toHaveTextContent('空间所有者 → 管理员')
    expect(dialog).toHaveTextContent('不会自动提权其他成员')
    expect(within(dialog).getByRole('button', { name: '取消' })).toHaveFocus()
    expect(root).toHaveAttribute('data-base-ui-inert')
    expect(screen.queryByRole('button', { name: '保存权限' })).not.toBeInTheDocument()
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
    await userAction.tab()
    expect(within(dialog).getByRole('button', { name: '确认更改权限' })).toHaveFocus()
    await userAction.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(root).not.toHaveAttribute('data-base-ui-inert')
    expect(screen.getByRole('button', { name: '保存权限' })).toHaveFocus()
    expect(fetch.mock.calls.some(([, init]) => init?.method === 'PATCH')).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: '保存权限' }))
    fireEvent.click(screen.getByRole('button', { name: '确认更改权限' }))
    await screen.findByText(/已将 空间负责人.*管理员/)
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    view.unmount(); root.remove()
  })
  it('withdraws only the selected owner membership after one confirmation, preserving the other space', async () => {
    const fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? response({ user: { ...user, account_role: 'member', workspaces: [second] } }) : response(page()))
    vi.stubGlobal('fetch', fetch); render(<PlatformAccessPanel actorId={actor.id} />)
    await revoke()
    expect(screen.getByRole('dialog')).toHaveTextContent('空间数据、其他成员和正在运行的任务保留')
    expect(screen.getByRole('dialog')).toHaveTextContent('不会自动将其他成员提升为所有者')
    expect(fetch.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: '确认撤回授权' }))
    await screen.findByText(/已撤回 空间负责人 对「编辑部」/)
    expect(screen.queryByRole('button', { name: manageName })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '管理 空间负责人 在 观察室 的权限' })).toBeEnabled()
    expect(fetch).toHaveBeenCalledWith('/api/v1/admin/access/target/workspaces/workspace-one/revoke', expect.objectContaining({ method: 'POST', body: JSON.stringify({ expected_role: 'owner', expected_member_id: 'member-one', confirmed: true }) }))
  })
  it('promotes to owner through one confirmation, preserving the server conflict message after exact readback', async () => {
    const start = { ...user, workspaces: [{ ...space, role: 'admin' }, second] }
    const fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'PATCH' ? response({ detail: '该空间已有所有者，请使用所有权交接' }, 409) : response(page(start)))
    vi.stubGlobal('fetch', fetch); render(<PlatformAccessPanel actorId={actor.id} />)
    await role('owner'); fireEvent.click(screen.getByRole('button', { name: '确认更改权限' }))
    await screen.findByText('该空间已有所有者，请使用所有权交接')
    await screen.findByText(/已核对：空间负责人 在「编辑部」当前为管理员/)
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining('query=9007199254740993'), expect.anything())
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: manageName })).toBeEnabled()
  })
  it('reconciles a lost revoke response as no access without affecting remaining memberships', async () => {
    let changed = false
    const refresh = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('fetch', vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === 'POST') { changed = true; throw new TypeError('offline') }
      return response(page(changed ? { ...user, account_role: 'member', workspaces: [second] } : user))
    }))
    render(<PlatformAccessPanel actorId={actor.id} onWorkspaceCreated={refresh} />)
    await revoke(); fireEvent.click(screen.getByRole('button', { name: '确认撤回授权' }))
    await screen.findByText(/当前已无「编辑部」的授权/)
    expect(screen.getByRole('button', { name: '管理 空间负责人 在 观察室 的权限' })).toBeEnabled()
    expect(refresh).toHaveBeenCalledOnce()
  })
  it('rejects mismatched returned membership identity and uses the exact refreshed identity before another change', async () => {
    let written = false
    const fresh = { ...user, workspaces: [{ ...space, member_id: 'replacement-member', role: 'viewer' }, second] }
    const fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === 'PATCH') { written = true; return response({ user: { ...fresh, workspaces: [{ ...fresh.workspaces[0], role: 'admin' }, second] } }) }
      return response(page(written ? fresh : user))
    })
    vi.stubGlobal('fetch', fetch); render(<PlatformAccessPanel actorId={actor.id} />)
    await role('admin'); fireEvent.click(screen.getByRole('button', { name: '确认更改权限' }))
    await screen.findByText(/成员身份已变化，当前为只读成员/)
    await edit()
    expect(screen.getByLabelText('编辑部的角色')).toHaveValue('viewer')
    expect(screen.getByRole('button', { name: '保存权限' })).toBeDisabled()
    expect(fetch.mock.calls.filter(([, init]) => init?.method === 'PATCH')).toHaveLength(1)
  })
  it('requires an exact target user match across recovery pages', async () => {
    let written = false
    const fetch = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === 'PATCH') { written = true; return response({ detail: 'lost' }, 500) }
      if (written && !String(url).includes('cursor=next')) return response({ ...page(), items: [{ ...user, id: 'different-user' }], next_cursor: 'next' })
      return response(page())
    })
    vi.stubGlobal('fetch', fetch); render(<PlatformAccessPanel actorId={actor.id} />)
    await role('admin'); fireEvent.click(screen.getByRole('button', { name: '确认更改权限' }))
    await screen.findByText(/已核对：空间负责人 在「编辑部」当前为空间所有者/)
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining('cursor=next'), expect.anything())
  })
  it.each([401, 403])('clears all user and modal data when the mutation loses platform access %s', async status => {
    vi.stubGlobal('fetch', vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? response({ detail: 'denied' }, status) : response(page())))
    render(<PlatformAccessPanel actorId={actor.id} />); await revoke(); fireEvent.click(screen.getByRole('button', { name: '确认撤回授权' }))
    await screen.findByText(/用户资料已清空/)
    expect(screen.queryByText('空间负责人')).not.toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '搜索' })).toBeDisabled()
  })
  it('isolates in-flight recovery by actor and ignores the old actor response after switching accounts', async () => {
    let currentActor = actor.id
    let resolve!: (value: Response) => void
    const fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? new Promise<Response>(done => { resolve = done }) : response(page(user, currentActor)))
    vi.stubGlobal('fetch', fetch)
    const view = render(<PlatformAccessPanel actorId={actor.id} />)
    await revoke(); fireEvent.click(screen.getByRole('button', { name: '确认撤回授权' }))
    currentActor = 'second-owner'; view.rerender(<PlatformAccessPanel actorId={currentActor} />)
    expect(await screen.findByRole('button', { name: manageName })).toBeEnabled()
    await act(async () => resolve(response({ user: { ...user, workspaces: [second] } })))
    expect(screen.getByRole('button', { name: manageName })).toBeEnabled()
    expect(screen.queryByText(/已撤回 空间负责人/)).not.toBeInTheDocument()
    currentActor = actor.id; view.rerender(<PlatformAccessPanel actorId={actor.id} />)
    await screen.findByText(/已核对：空间负责人 在「编辑部」当前为空间所有者/)
    expect(fetch.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
  })
  it('keeps confirmation open and blocks all duplicate actions while submitting', async () => {
    let resolve!: (value: Response) => void
    const fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? new Promise<Response>(done => { resolve = done }) : response(page()))
    vi.stubGlobal('fetch', fetch); render(<PlatformAccessPanel actorId={actor.id} />)
    await revoke(); fireEvent.click(screen.getByRole('button', { name: '确认撤回授权' }))
    fireEvent.click(screen.getByRole('button', { name: '正在提交…' })); fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.getByRole('dialog')).toBeVisible(); expect(screen.getByRole('button', { name: '取消' })).toBeDisabled()
    expect(fetch.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
    resolve(response({ user: { ...user, workspaces: [second] } })); await screen.findByText(/已撤回 空间负责人/)
  })
  it('clears stale data when a read response belongs to another logged-in platform actor', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(page(user, 'different-actor'))))
    render(<PlatformAccessPanel actorId={actor.id} />)
    await screen.findByText(/用户资料已清空/)
    expect(screen.queryByText('空间负责人')).not.toBeInTheDocument()
  })
  it('rejects missing membership ids so stale membership protection cannot be bypassed', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(page({ ...user, workspaces: [{ ...space, member_id: '' }] }))))
    render(<PlatformAccessPanel actorId={actor.id} />)
    await screen.findByText('用户数据格式异常，请重新读取。')
    expect(screen.queryByRole('button', { name: manageName })).not.toBeInTheDocument()
  })
})
