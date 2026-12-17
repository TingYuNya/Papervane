import userEvent from '@testing-library/user-event'
import { act, fireEvent, render as testingRender, screen, waitFor } from '@testing-library/react'
import type { ReactElement } from 'react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { WorkspaceXCredentialPanel } from '../components/WorkspaceXCredentialPanel'
import type { WorkspaceXCredentialStatus } from '../lib/api'
import { UnsavedChangesContext } from '../lib/unsavedChanges'

const configured = { configured: true, updated_at: '2026-10-16T04:00:00Z' }
const empty = { configured: false, updated_at: null }
const response = (data: WorkspaceXCredentialStatus = configured, status = 200) => new Response(JSON.stringify(data), { status })
const notify = vi.fn()
const render = (ui: ReactElement) => testingRender(ui, { wrapper: MemoryRouter })
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); notify.mockReset() })

it.each(['viewer', 'operator'] as const)('仅向%s显示状态，没有密钥输入或写操作', async role => {
  const fetch = vi.fn().mockResolvedValue(response())
  vi.stubGlobal('fetch', fetch)
  render(<WorkspaceXCredentialPanel workspaceId="one" role={role} notify={notify} />)
  expect(await screen.findByText('已配置凭证')).toBeInTheDocument()
  expect(screen.queryByLabelText(/Bearer Token/)).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: '移除凭证…' })).not.toBeInTheDocument()
  expect(screen.queryByRole('link', { name: '添加 X 账号' })).not.toBeInTheDocument()
  expect(fetch).toHaveBeenCalledTimes(1)
})

it('管理员保存密钥后清空输入，不写storage也不回显服务端字段', async () => {
  const store = vi.spyOn(Storage.prototype, 'setItem')
  const fetch = vi.fn().mockResolvedValueOnce(response(empty)).mockResolvedValueOnce(response())
  vi.stubGlobal('fetch', fetch)
  render(<WorkspaceXCredentialPanel workspaceId="one" role="admin" notify={notify} />)
  const input = await screen.findByLabelText('Bearer Token')
  expect(input).toHaveAttribute('type', 'password')
  fireEvent.change(input, { target: { value: '  synthetic-secret  ' } })
  fireEvent.click(screen.getByRole('button', { name: '保存 X 凭证' }))
  await waitFor(() => expect(notify).toHaveBeenCalledWith('工作空间 X 凭证已保存。'))
  expect(screen.getByLabelText('替换 Bearer Token')).toHaveValue('')
  expect(fetch.mock.calls[1]).toEqual(['/api/v1/workspaces/one/x-credential', expect.objectContaining({ method: 'PUT', body: JSON.stringify({ bearer_token: 'synthetic-secret' }) })])
  expect(store).not.toHaveBeenCalled()
  expect(screen.getByRole('link', { name: '添加 X 账号' })).toHaveAttribute('href', '/sources')
  expect(screen.getByText(/保存凭证不代表已成功连接 X/)).toBeInTheDocument()
})

it('移除需要明确确认；取消和Escape恢复焦点，不提前DELETE', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(response()).mockResolvedValueOnce(response(empty))
  vi.stubGlobal('fetch', fetch)
  render(<WorkspaceXCredentialPanel workspaceId="one" role="owner" notify={notify} />)
  const remove = await screen.findByRole('button', { name: '移除凭证…' })
  fireEvent.click(remove)
  expect(screen.getByRole('dialog')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: '取消' })).toHaveFocus()
  expect(fetch).toHaveBeenCalledTimes(1)
  fireEvent.keyDown(document, { key: 'Escape' })
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(remove).toHaveFocus()
  fireEvent.click(remove)
  fireEvent.click(screen.getByRole('button', { name: '确认移除凭证' }))
  await waitFor(() => expect(notify).toHaveBeenCalledWith('工作空间 X 凭证已移除。'))
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(screen.getByText('尚未配置凭证')).toBeInTheDocument()
})

it('未知保存结果只能查询；查询失败保留阻断，成功后重新输入才能写入', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(response()).mockRejectedValueOnce(new TypeError('synthetic-secret')).mockRejectedValueOnce(new TypeError('offline')).mockResolvedValueOnce(response())
  vi.stubGlobal('fetch', fetch)
  render(<WorkspaceXCredentialPanel workspaceId="one" role="owner" notify={notify} />)
  fireEvent.change(await screen.findByLabelText('替换 Bearer Token'), { target: { value: 'synthetic-secret' } })
  fireEvent.click(screen.getByRole('button', { name: '保存 X 凭证' }))
  const check = await screen.findByRole('button', { name: '检查凭证状态' })
  expect(screen.queryByRole('link', { name: '添加 X 账号' })).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: '保存 X 凭证' })).not.toBeInTheDocument()
  expect(screen.queryByText('synthetic-secret')).not.toBeInTheDocument()
  fireEvent.click(check)
  expect(await screen.findByText('仍无法核对凭证状态，请稍后再次检查。')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: '检查凭证状态' }))
  expect(await screen.findByLabelText('替换 Bearer Token')).toHaveValue('')
  expect(screen.getByRole('button', { name: '保存 X 凭证' })).toBeDisabled()
  expect(screen.getByRole('link', { name: '添加 X 账号' })).toBeInTheDocument()
  expect(fetch.mock.calls.map(call => call[1]?.method ?? 'GET')).toEqual(['GET', 'PUT', 'GET', 'GET'])
  expect(notify).not.toHaveBeenCalled()
})

it('未知移除结果先GET核对，未配置状态不再次DELETE', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(response()).mockResolvedValueOnce(response(configured, 503)).mockResolvedValueOnce(response(empty))
  vi.stubGlobal('fetch', fetch)
  render(<WorkspaceXCredentialPanel workspaceId="one" role="owner" notify={notify} />)
  fireEvent.click(await screen.findByRole('button', { name: '移除凭证…' }))
  fireEvent.click(screen.getByRole('button', { name: '确认移除凭证' }))
  fireEvent.click(await screen.findByRole('button', { name: '检查凭证状态' }))
  expect(await screen.findByText('已核对：当前未配置凭证。')).toBeInTheDocument()
  expect(fetch.mock.calls.map(call => call[1]?.method ?? 'GET')).toEqual(['GET', 'DELETE', 'GET'])
})

it('工作空间切换清除密钥草稿，旧请求结果不会通知或污染新空间', async () => {
  let resolve!: (response: Response) => void
  const fetch = vi.fn().mockResolvedValueOnce(response()).mockImplementationOnce(() => new Promise<Response>(r => { resolve = r })).mockResolvedValueOnce(response(empty))
  vi.stubGlobal('fetch', fetch)
  const { rerender } = render(<WorkspaceXCredentialPanel workspaceId="one" role="owner" notify={notify} />)
  fireEvent.change(await screen.findByLabelText('替换 Bearer Token'), { target: { value: 'old-secret' } })
  fireEvent.click(screen.getByRole('button', { name: '保存 X 凭证' }))
  rerender(<WorkspaceXCredentialPanel workspaceId="two" role="owner" notify={notify} />)
  expect(await screen.findByLabelText('Bearer Token')).toHaveValue('')
  await act(async () => resolve(response()))
  expect(screen.getByText('尚未配置凭证')).toBeInTheDocument()
  expect(notify).not.toHaveBeenCalled()
})

it('草稿及请求注册离开保护，清空后解除草稿', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response()))
  const register = vi.fn()
  render(<UnsavedChangesContext.Provider value={{ register, confirmLeave: () => true }}><WorkspaceXCredentialPanel workspaceId="one" role="owner" notify={notify} /></UnsavedChangesContext.Provider>)
  fireEvent.change(await screen.findByLabelText('替换 Bearer Token'), { target: { value: 'secret' } })
  expect(register).toHaveBeenLastCalledWith(expect.any(String), { dirty: true, pending: false })
  fireEvent.click(screen.getByRole('button', { name: '清空输入' }))
  expect(register).toHaveBeenLastCalledWith(expect.any(String), { dirty: false, pending: false })
})

it('读取失败可重试；403写失败保留草稿并隐藏任意服务端错误内容', async () => {
  vi.stubGlobal('fetch', vi.fn().mockRejectedValueOnce(new Error('secret')).mockResolvedValueOnce(response()).mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'secret' }), { status: 403 })))
  render(<WorkspaceXCredentialPanel workspaceId="one" role="owner" notify={notify} />)
  expect(await screen.findByText('无法读取凭证状态，请重试。')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: '重新加载' }))
  fireEvent.change(await screen.findByLabelText('替换 Bearer Token'), { target: { value: 'secret' } })
  fireEvent.click(screen.getByRole('button', { name: '保存 X 凭证' }))
  expect(await screen.findByText('当前没有修改凭证的权限。')).toBeInTheDocument()
  expect(screen.getByLabelText('替换 Bearer Token')).toHaveValue('secret')
  expect(screen.queryByText('secret')).not.toBeInTheDocument()
})


it.each(['owner', 'admin'] as const)('%s查看教程不丢失凭证草稿、不请求接口或保存到浏览器', async role => {
  const user = userEvent.setup()
  const storage = vi.spyOn(Storage.prototype, 'setItem')
  const fetch = vi.fn().mockResolvedValue(response(empty))
  vi.stubGlobal('fetch', fetch)
  render(<WorkspaceXCredentialPanel workspaceId="one" role={role} notify={notify} />)
  const input = await screen.findByLabelText('Bearer Token')
  fireEvent.change(input, { target: { value: 'synthetic-guide-draft' } })
  const summary = screen.getByText('X API 新手图文教程')
  const details = summary.closest('details')!
  expect(details).not.toHaveAttribute('open')
  await user.click(summary)
  expect(details).toHaveAttribute('open')
  expect(input).toHaveValue('synthetic-guide-draft')
  await user.click(summary)
  expect(details).not.toHaveAttribute('open')
  expect(input).toHaveValue('synthetic-guide-draft')
  expect(fetch).toHaveBeenCalledTimes(1)
  expect(storage).not.toHaveBeenCalled()
})

it.each(['viewer', 'operator'] as const)('%s可读教程且仍无凭证写入口', async role => {
  const user = userEvent.setup()
  const fetch = vi.fn().mockResolvedValue(response())
  vi.stubGlobal('fetch', fetch)
  render(<WorkspaceXCredentialPanel workspaceId="one" role={role} notify={notify} />)
  await screen.findByText('已配置凭证')
  const summary = screen.getByText('X API 新手图文教程')
  await user.click(summary)
  expect(summary.closest('details')).toHaveAttribute('open')
  expect(screen.queryByLabelText(/Bearer Token/)).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: '保存 X 凭证' })).not.toBeInTheDocument()
  expect(fetch).toHaveBeenCalledTimes(1)
})
