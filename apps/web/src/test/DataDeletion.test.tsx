import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DataDeletionPanel } from '../components/DataDeletionPanel'
import type { DataDeletionPreview } from '../lib/api'

const preview = (): DataDeletionPreview => ({
  token: 'synthetic-single-use-token', expires_at: new Date(Date.now() + 300_000).toISOString(),
  summary: { owned_workspaces: 1, shared_workspaces: 2, channels: 3, subscriptions: 4, deliveries: 5, test_deliveries: 6, sessions: 2 }, blockers: [], warnings: [],
})
function response(body: unknown, status = 200) {
  return new Response(status === 204 ? null : JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}
afterEach(() => vi.unstubAllGlobals())

describe('个人数据删除', () => {
  it('读取影响范围，要求精确文字后才删除并退出', async () => {
    const data = preview()
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => init?.method === 'DELETE' ? response(null, 204) : response(data))
    vi.stubGlobal('fetch', fetch)
    const done = vi.fn()
    const user = userEvent.setup()
    render(<DataDeletionPanel onDeleted={done} />)
    await user.click(screen.getByRole('button', { name: '删除我的数据…' }))
    const dialog = await screen.findByRole('dialog', { name: '删除我的数据' })
    expect(await within(dialog).findByText('3 个频道 / 4 条规则')).toBeInTheDocument()
    expect(within(dialog).getByText(/不会撤回已发到 Telegram/)).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: '永久删除我的数据' })).toBeDisabled()
    const input = within(dialog).getByRole('textbox', { name: '输入“删除我的数据”以确认' })
    await user.type(input, '删除')
    expect(fetch.mock.calls.filter(([, init]) => init?.method === 'DELETE')).toHaveLength(0)
    await user.clear(input)
    await user.type(input, '删除我的数据')
    await user.click(within(dialog).getByRole('button', { name: '永久删除我的数据' }))
    await waitFor(() => expect(done).toHaveBeenCalledOnce())
    expect(fetch).toHaveBeenCalledWith('/api/v1/privacy', expect.objectContaining({ credentials: 'include', method: 'DELETE', body: JSON.stringify({ token: data.token, confirmation: '删除我的数据', acknowledge_uncertain: false }) }))
  })

  it('取消和Escape不删除，焦点返回入口', async () => {
    const fetch = vi.fn(async () => response(preview()))
    vi.stubGlobal('fetch', fetch)
    const user = userEvent.setup()
    render(<DataDeletionPanel onDeleted={vi.fn()} />)
    const trigger = screen.getByRole('button', { name: '删除我的数据…' })
    await user.click(trigger)
    await screen.findByRole('textbox')
    await user.click(screen.getByRole('button', { name: '取消' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
    await user.click(trigger)
    await screen.findByRole('textbox')
    await user.keyboard('{Escape}')
    expect(trigger).toHaveFocus()
    expect(fetch).toHaveBeenCalledTimes(2)
  })

  it('共享所有者或在途任务阻塞时只允许重新核对', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...preview(), blockers: [{ code: 'shared_owner', message: '请先交接共享工作空间所有权' }, { code: 'in_flight', message: '仍有正在发送的任务' }] })))
    const user = userEvent.setup()
    render(<DataDeletionPanel onDeleted={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: '删除我的数据…' }))
    expect(await screen.findByText('请先交接共享工作空间所有权')).toBeInTheDocument()
    expect(screen.getByText('仍有正在发送的任务')).toBeInTheDocument()
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '永久删除我的数据' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '重新核对范围' })).toBeEnabled()
  })

  it('过期预览不能提交', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...preview(), expires_at: new Date(Date.now() - 1000).toISOString() })))
    const user = userEvent.setup()
    render(<DataDeletionPanel onDeleted={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: '删除我的数据…' }))
    expect(await screen.findByText('确认已过期，请重新核对删除范围。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '永久删除我的数据' })).not.toBeInTheDocument()
  })

  it('缺失删除范围字段时显示安全错误，不允许确认', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ token: 'synthetic', summary: {} })))
    const user = userEvent.setup()
    render(<DataDeletionPanel onDeleted={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: '删除我的数据…' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('删除范围格式异常')
    expect(screen.queryByRole('button', { name: '永久删除我的数据' })).not.toBeInTheDocument()
  })

  it('结果未知记录需要额外确认，默认不勾选', async () => {
    const data = { ...preview(), warnings: [{ code: 'uncertain', message: '有 1 条结果未知的发送记录，删除后无法核查' }] }
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => init?.method === 'DELETE' ? response(null, 204) : response(data))
    vi.stubGlobal('fetch', fetch)
    const user = userEvent.setup()
    render(<DataDeletionPanel onDeleted={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: '删除我的数据…' }))
    await user.type(await screen.findByRole('textbox'), '删除我的数据')
    expect(screen.getByRole('button', { name: '永久删除我的数据' })).toBeDisabled()
    const consent = screen.getByRole('checkbox', { name: /我理解删除后将丢弃这些核查记录/ })
    expect(consent).not.toBeChecked()
    await user.click(consent)
    await user.click(screen.getByRole('button', { name: '永久删除我的数据' }))
    expect(fetch).toHaveBeenCalledWith('/api/v1/privacy', expect.objectContaining({ method: 'DELETE', body: JSON.stringify({ token: data.token, confirmation: '删除我的数据', acknowledge_uncertain: true }) }))
  })

  it('预览请求挂起时可以取消，迟到结果不会重新打开', async () => {
    let finish!: (value: Response) => void
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((resolve) => { finish = resolve })))
    const user = userEvent.setup()
    render(<DataDeletionPanel onDeleted={vi.fn()} />)
    const trigger = screen.getByRole('button', { name: '删除我的数据…' })
    await user.click(trigger)
    await user.click(screen.getByRole('button', { name: '取消' }))
    await act(async () => finish(response(preview())))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
  })

  it('删除时二次检查失败后必须重新取得确认码', async () => {
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => init?.method === 'DELETE' ? response({ detail: '仍有正在发送的任务' }, 409) : response(preview()))
    vi.stubGlobal('fetch', fetch)
    const done = vi.fn()
    const user = userEvent.setup()
    render(<DataDeletionPanel onDeleted={done} />)
    await user.click(screen.getByRole('button', { name: '删除我的数据…' }))
    await user.type(await screen.findByRole('textbox'), '删除我的数据')
    await user.click(screen.getByRole('button', { name: '永久删除我的数据' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('仍有正在发送的任务')
    expect(screen.queryByRole('button', { name: '永久删除我的数据' })).not.toBeInTheDocument()
    expect(done).not.toHaveBeenCalled()
  })

  it('网络丢失不冒充删除成功，也不允许直接重发', async () => {
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === 'DELETE') throw new TypeError('offline')
      return response(preview())
    })
    vi.stubGlobal('fetch', fetch)
    const done = vi.fn()
    const user = userEvent.setup()
    render(<DataDeletionPanel onDeleted={done} />)
    await user.click(screen.getByRole('button', { name: '删除我的数据…' }))
    await user.type(await screen.findByRole('textbox'), '删除我的数据')
    await user.click(screen.getByRole('button', { name: '永久删除我的数据' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('暂时无法确认删除结果')
    expect(screen.queryByRole('button', { name: '永久删除我的数据' })).not.toBeInTheDocument()
    expect(done).not.toHaveBeenCalled()
    expect(screen.getByRole('button', { name: '检查账户状态' })).toBeEnabled()
  })

  it('卸载后的旧请求不会弹出其他工作空间的确认框', async () => {
    let finish!: (value: Response) => void
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((resolve) => { finish = resolve })))
    const user = userEvent.setup()
    const page = render(<DataDeletionPanel onDeleted={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: '删除我的数据…' }))
    page.unmount()
    await act(async () => finish(response(preview())))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })
})
