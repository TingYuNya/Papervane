import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { PlatformControlPanel } from '../components/PlatformControlPanel'

const policy = { version: 1, active_subscription_limit: 0, x_daily_request_limit: 0, active_subscriptions: 3, x_requests: { date: '2026-10-16', attempts: 4, remaining: null, status: 'ok' }, updated_at: null }
const targets = { channels: [{ id: 'c1', title: '合成频道', workspace_id: 'w1', workspace_name: '合成空间', active_subscriptions: 3 }], workspaces: [{ id: 'w1', name: '合成空间', active_subscriptions: 3 }], truncated: false }
function response(body: unknown, status = 200) { return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }) }
function install(patch?: (init?: RequestInit) => Promise<Response>, pause?: () => Promise<Response>) {
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input)
    if (path.endsWith('/policy')) return init?.method === 'PATCH' ? patch ? patch(init) : response({ ...policy, version: 2, active_subscription_limit: 10 }) : response(policy)
    if (path.includes('/control-targets?')) return response(targets)
    if (path.endsWith('/pause-subscriptions')) return pause ? pause() : response({ paused_count: 3, target_type: 'workspace', target_id: 'w1' })
    throw new Error(path)
  })
  vi.stubGlobal('fetch', fetch)
  return fetch
}
function mount() { render(<PlatformControlPanel timezone="UTC" />) }
async function openPause() { fireEvent.click(screen.getByRole('button', { name: '查询并核对目标' }));fireEvent.click(await screen.findByRole('button', { name: '暂停工作空间 合成空间' })) }
afterEach(() => vi.unstubAllGlobals())

describe('platform controls', () => {
  it('loads defaults and saves numeric limits with expected version', async () => {
    const fetch = install();mount()
    fireEvent.change(await screen.findByLabelText('启用规则上限'), { target: { value: '10' } })
    fireEvent.click(screen.getByRole('button', { name: '保存平台策略' }))
    expect(await screen.findByText('平台策略已保存。')).toBeVisible()
    expect(fetch).toHaveBeenCalledWith('/api/v1/admin/policy', expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ expected_version: 1, active_subscription_limit: 10, x_daily_request_limit: 0 }) }))
  })

  it('blocks concurrent conflict retry until refresh while preserving edited values', async () => {
    install(async () => response({ detail: '版本冲突' }, 409));mount()
    fireEvent.change(await screen.findByLabelText('启用规则上限'), { target: { value: '27' } })
    fireEvent.click(screen.getByRole('button', { name: '保存平台策略' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('请先刷新当前策略')
    expect(screen.getByRole('button', { name: '保存平台策略' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '刷新当前策略' }))
    await waitFor(() => expect(screen.getByRole('button', { name: '保存平台策略' })).toBeEnabled())
    expect(screen.getByLabelText('启用规则上限')).toHaveValue('27')
    expect(screen.getByText(/当前保存值：规则上限 0/)).toBeVisible()
  })

  it('treats unknown save result as requiring a read first', async () => {
    install(async () => { throw new TypeError('network') });mount()
    await screen.findByLabelText('启用规则上限');fireEvent.click(screen.getByRole('button', { name: '保存平台策略' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('保存结果未确定')
    expect(screen.getByRole('button', { name: '保存平台策略' })).toBeDisabled()
  })

  it('disables all modifications when platform authorization is revoked', async () => {
    install(async () => response({ detail: '权限已撤销' }, 403));mount()
    await screen.findByLabelText('启用规则上限');fireEvent.click(screen.getByRole('button', { name: '保存平台策略' }))
    await screen.findByText('当前平台权限不可用，所有修改已停用。恢复权限后请刷新当前策略。')
    expect(screen.getByRole('button', { name: '保存平台策略' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '查询并核对目标' }))
    expect(await screen.findByRole('button', { name: '暂停工作空间 合成空间' })).toBeDisabled()
  })

  it('requires pause confirmation and refreshes target before another mutation', async () => {
    const fetch = install();mount();await screen.findByLabelText('启用规则上限');await openPause()
    expect(screen.getByRole('button', { name: '确认暂停规则' })).toBeDisabled()
    fireEvent.click(screen.getByRole('checkbox'));fireEvent.click(screen.getByRole('button', { name: '确认暂停规则' }))
    await screen.findByText('已暂停 3 条规则。请重新查询目标以核对当前状态。')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '暂停工作空间 合成空间' })).toBeDisabled()
    expect(fetch).toHaveBeenCalledWith('/api/v1/admin/pause-subscriptions', expect.objectContaining({ body: JSON.stringify({ target_type: 'workspace', target_id: 'w1', confirmed: true }) }))
  })

  it('does not blindly retry a pause with unknown result', async () => {
    install(undefined, async () => { throw new TypeError('network') });mount();await screen.findByLabelText('启用规则上限');await openPause()
    fireEvent.click(screen.getByRole('checkbox'));fireEvent.click(screen.getByRole('button', { name: '确认暂停规则' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('暂停结果未确定')
    expect(screen.getByRole('button', { name: '确认暂停规则' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '取消' }))
    expect(screen.getByRole('button', { name: '暂停工作空间 合成空间' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '查询并核对目标' }))
    await waitFor(() => expect(screen.getByRole('button', { name: '暂停工作空间 合成空间' })).toBeEnabled())
  })

  it('rejects values outside PostgreSQL integer bounds', async () => {
    install();mount();fireEvent.change(await screen.findByLabelText('每日 X 请求上限'), { target: { value: '2147483648' } })
    expect(screen.getByRole('button', { name: '保存平台策略' })).toBeDisabled()
    fireEvent.change(screen.getByLabelText('每日 X 请求上限'), { target: { value: '-1' } })
    expect(screen.getByRole('button', { name: '保存平台策略' })).toBeDisabled()
  })

  it('shows malformed policy error and a retry control', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({})));mount()
    expect(await screen.findByRole('alert')).toHaveTextContent('平台策略格式异常')
    expect(screen.getByRole('button', { name: '刷新当前策略' })).toBeEnabled()
  })
})
