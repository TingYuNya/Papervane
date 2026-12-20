import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { PlatformAccessPanel } from '../components/PlatformAccessPanel'

const self = { id: 'self', name: '当前所有者', username: 'self', telegram_id: '10001', account_role: 'owner', workspaces: [{ id: 'w0', member_id: 'm0', name: '原有空间', role: 'owner' }] }
const target = { id: 'target', name: '目标用户', username: null, telegram_id: '9007199254740993', account_role: 'pending', workspaces: [] }
const workspace = { id: 'w1', member_id: 'm1', name: '目标用户的工作空间', timezone: 'UTC', role: 'owner' }
const assigned = { ...target, account_role: 'admin', workspaces: [workspace] }
const page = { current_user_id: 'self', owner_count: 1, items: [self, target], next_cursor: null }
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
function install(write?: () => Promise<Response>) {
  const fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST' ? write ? write() : response({ user: assigned, workspace }) : response(page))
  vi.stubGlobal('fetch', fetch); return fetch
}
async function open() { fireEvent.click(await screen.findByRole('button', { name: '为 目标用户 开通工作空间' })) }
async function submit() { await open(); fireEvent.click(screen.getByRole('button', { name: '开通并设为空间所有者' })) }
afterEach(() => vi.unstubAllGlobals())

describe('workspace provisioning by platform owner', () => {
  it('distinguishes scopes and opens a workspace in one explicit action without extra confirmations', async () => {
    const fetch = install(); const refresh = vi.fn().mockResolvedValue(undefined)
    render(<PlatformAccessPanel actorId="self" onWorkspaceCreated={refresh} />)
    await open()
    expect(screen.getByText('Telegram ID 9007199254740993')).toBeVisible()
    expect(screen.getByRole('textbox', { name: '工作空间名称' })).toHaveFocus()
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /撤销.*平台/ })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '开通并设为空间所有者' }))
    await screen.findByText(/已为 目标用户 开通/)
    expect(fetch).toHaveBeenCalledWith('/api/v1/admin/access/target/workspace', expect.objectContaining({ method: 'POST', body: JSON.stringify({ name: workspace.name, confirmed: true }) }))
    expect(refresh).toHaveBeenCalledOnce()
    expect(screen.queryByRole('button', { name: '为 目标用户 开通工作空间' })).not.toBeInTheDocument()
  })
  it.each([409, 500, null])('automatically reconciles %s instead of asking for repeated confirmation', async status => {
    const fetch = install(async () => { if (status === null) throw new TypeError('network'); return response({ detail: 'changed' }, status) })
    render(<PlatformAccessPanel actorId="self" />); await submit()
    await screen.findByText('已核对：目标用户 尚无自有工作空间，可以重新开通。')
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining('query=9007199254740993'), expect.anything())
    expect(screen.getByRole('button', { name: '为 目标用户 开通工作空间' })).toBeEnabled()
  })
  it('preserves the write block across remount until the exact target is read', async () => {
    let mode = 'initial'
    vi.stubGlobal('fetch', vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === 'POST') { mode = 'missing'; throw new TypeError('network') }
      return response(mode === 'missing' ? { ...page, items: [self] } : page)
    }))
    const view = render(<PlatformAccessPanel actorId="self" />); await submit(); await screen.findByText(/尚未找到刚才操作的账号/)
    view.unmount(); render(<PlatformAccessPanel actorId="self" />); await screen.findByText(/尚未找到刚才操作的账号/)
    expect(screen.getByRole('button', { name: '搜索' })).toBeDisabled()
    mode = 'initial'; fireEvent.click(screen.getByRole('button', { name: '重新检查状态' }))
    await screen.findByText(/已核对：目标用户/)
  })
  it('reconciles writes that finish after leaving the page', async () => {
    let resolve!: (value: Response) => void
    install(() => new Promise(done => { resolve = done }))
    const view = render(<PlatformAccessPanel actorId="self" />); await submit(); view.unmount()
    resolve(response({ user: assigned, workspace })); await new Promise(done => setTimeout(done, 0))
    render(<PlatformAccessPanel actorId="self" />)
    await screen.findByText(/已核对：目标用户/)
  })
  it('rejects mismatched mutation results and reads the actual target', async () => {
    install(async () => response({ user: { ...assigned, id: 'wrong' }, workspace }))
    render(<PlatformAccessPanel actorId="self" />); await submit(); await screen.findByText(/已核对：目标用户/)
  })
  it('rejects numeric Telegram IDs to preserve precision', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...page, items: [{ ...target, telegram_id: 9007199254740992 }] })))
    render(<PlatformAccessPanel actorId="self" />); await screen.findByText('用户数据格式异常，请重新读取。')
    expect(screen.queryByRole('button', { name: '为 目标用户 开通工作空间' })).not.toBeInTheDocument()
  })
  it.each([401, 403])('clears user rows and stops writes on permission loss %s', async status => {
    install(async () => response({ detail: 'denied' }, status)); render(<PlatformAccessPanel actorId="self" />)
    await submit(); await screen.findByText(/用户资料已清空/)
    expect(screen.queryByText('目标用户')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '搜索' })).toBeDisabled()
  })
  it('blocks double submissions while saving', async () => {
    let resolve!: (value: Response) => void
    const fetch = install(() => new Promise(done => { resolve = done })); render(<PlatformAccessPanel actorId="self" />)
    await submit(); fireEvent.click(screen.getByRole('button', { name: '正在开通…' }))
    expect(screen.getByRole('button', { name: '取消' })).toBeDisabled()
    expect(fetch.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
    resolve(response({ user: assigned, workspace })); await screen.findByText(/已为 目标用户 开通/)
  })
  it('paginates and ignores stale search responses', async () => {
    let resolve!: (value: Response) => void
    const fetch = vi.fn(async (url: RequestInfo | URL) => {
      const path = String(url)
      if (path.includes('query=old')) return new Promise<Response>(done => { resolve = done })
      return response({ ...page, next_cursor: path.includes('cursor=next') ? null : 'next' })
    }); vi.stubGlobal('fetch', fetch); render(<PlatformAccessPanel actorId="self" />)
    fireEvent.click(await screen.findByRole('button', { name: '下一页' }))
    await waitFor(() => expect(fetch).toHaveBeenCalledWith(expect.stringContaining('cursor=next'), expect.anything()))
    fireEvent.change(screen.getByLabelText('查找用户'), { target: { value: 'old' } }); fireEvent.click(screen.getByRole('button', { name: '搜索' }))
    fireEvent.change(screen.getByLabelText('查找用户'), { target: { value: 'new' } }); fireEvent.click(screen.getByRole('button', { name: '搜索' }))
    await screen.findByText('目标用户')
    resolve(response({ ...page, items: [{ ...target, name: '过期结果' }] }))
    await waitFor(() => expect(screen.queryByText('过期结果')).not.toBeInTheDocument())
  })
})
