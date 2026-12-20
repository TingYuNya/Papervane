import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { MembersPage } from '../pages/MembersPage'

const members = [
  { id: 'owner', user_id: 'u1', telegram_id: 1, first_name: '原所有者', last_name: null, username: null, role: 'owner', created_at: '2026-10-16T00:00:00Z' },
  { id: 'next', user_id: 'u2', telegram_id: 2, first_name: '接任者', last_name: null, username: null, role: 'viewer', created_at: '2026-10-16T00:00:00Z' },
]
function response(body: unknown, status = 200) { return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }) }
afterEach(() => vi.unstubAllGlobals())

describe('workspace ownership transfer', () => {
  it('uses one confirmation and immediately removes owner controls', async () => {
    const fetch = vi.fn(async (input: RequestInfo | URL) => String(input).endsWith('/ownership?expected_role=viewer') ? response({ ...members[1], role: 'owner' }) : response(members))
    vi.stubGlobal('fetch', fetch)
    const refresh = vi.fn().mockResolvedValue(undefined)
    render(<MembersPage userId="u1" workspaceId="w1" role="owner" timezone="UTC" notify={vi.fn()} onOwnershipTransferred={refresh} />)
    fireEvent.click(await screen.findByRole('button', { name: '管理 接任者' }))
    fireEvent.click(screen.getByRole('button', { name: '转移所有权给 接任者' }))
    expect(screen.getByRole('button', { name: '确认交接所有权' })).toBeEnabled()
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '确认交接所有权' }))
    await waitFor(() => expect(refresh).toHaveBeenCalledOnce())
    expect(screen.queryByRole('button', { name: '添加成员' })).not.toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(fetch).toHaveBeenCalledWith('/api/v1/workspaces/w1/ownership?expected_role=viewer', expect.objectContaining({ method: 'POST', body: JSON.stringify({ member_id: 'next', confirmation: '转移所有权' }) }))
  })

  it('交接以打开确认时的成员角色为准，冲突时保留原所有者并阻止重复提交', async () => {
    const fetch = vi.fn(async (input: RequestInfo | URL) => String(input).endsWith('/members')
      ? response([members[0], { ...members[1], role: 'operator' }])
      : response({ detail: '成员角色已变化，请刷新核对后重试' }, 409))
    vi.stubGlobal('fetch', fetch)
    const refresh = vi.fn()
    render(<MembersPage userId="u1" workspaceId="w1" role="owner" timezone="UTC" notify={vi.fn()} onOwnershipTransferred={refresh} />)
    fireEvent.click(await screen.findByRole('button', { name: '管理 接任者' }))
    fireEvent.change(screen.getByRole('combobox', { name: '接任者的角色' }), { target: { value: 'admin' } })
    fireEvent.click(screen.getByRole('button', { name: '转移所有权给 接任者' }))
    fireEvent.click(screen.getByRole('button', { name: '确认交接所有权' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('刷新成员')
    expect(fetch).toHaveBeenCalledWith('/api/v1/workspaces/w1/ownership?expected_role=operator', expect.objectContaining({ method: 'POST' }))
    expect(screen.getByRole('button', { name: '确认交接所有权' })).toBeDisabled()
    expect(refresh).not.toHaveBeenCalled()
  })

  it('requires readback when the target or workspace is no longer available', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => String(input).endsWith('/ownership?expected_role=viewer') ? response({ detail: '成员不存在' }, 404) : response(members)))
    render(<MembersPage userId="u1" workspaceId="w1" role="owner" timezone="UTC" notify={vi.fn()} />)
    fireEvent.click(await screen.findByRole('button', { name: '管理 接任者' }))
    fireEvent.click(screen.getByRole('button', { name: '转移所有权给 接任者' }))
    fireEvent.click(screen.getByRole('button', { name: '确认交接所有权' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('操作结果需要核对')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '添加成员' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '刷新成员与权限' })).toBeEnabled()
  })

  it('admin cannot see ownership actions', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(members)))
    render(<MembersPage userId="u1" workspaceId="w1" role="admin" timezone="UTC" notify={vi.fn()} />)
    await screen.findByText('接任者')
    expect(screen.queryByRole('button', { name: /转移所有权给/ })).not.toBeInTheDocument()
  })
})
