import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import App from '../App'

const pending = { user: { id: 'u', telegram_id: 12, first_name: '小林', last_name: null, username: 'lin', photo_url: null, is_platform_admin: false, is_platform_owner: false }, workspaces: [], current_workspace: null }
const summary = { timezone: 'UTC', day: '2026-10-19', sent_today: 0, sent_without_time: 0, delivery_counts: { queued: 0, failed: 0, uncertain: 0 }, recent_deliveries: [], attention_deliveries: [], services: { collector: 'never_observed', worker: 'never_observed', observed_at: '2026-10-19T00:00:00Z' } }
const response = (value: unknown) => new Response(JSON.stringify(value))
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); sessionStorage.clear() })
function setup(kind: 'created' | 'joined', delayed = false) {
  const workspace = { id: 'w', name: kind === 'created' ? '我的空间' : '团队空间', role: kind === 'created' ? 'owner' : 'viewer' }
  const session = { ...pending, workspaces: [workspace], current_workspace: workspace }
  let resolve!: (response: Response) => void
  let firstSubscriptions = true
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input)
    if (path.endsWith('/auth/me')) return response(pending)
    if (path.endsWith('/redeem') || path.endsWith('/accept')) return response(session)
    if (path.endsWith('/system/status')) return response({ status: 'available' })
    if (path.endsWith('/overview')) return response(summary)
    if (path.endsWith('/subscriptions')) {
      if (delayed && firstSubscriptions) { firstSubscriptions = false; return new Promise<Response>(done => { resolve = done }) }
      return response([])
    }
    if (path.endsWith('/x-credential')) return response({ configured: false, updated_at: null })
    return response([])
  }))
  const router = createMemoryRouter([{ path: '*', element: <App /> }])
  render(<RouterProvider router={router} />)
  return { router, ready: () => resolve(response([])) }
}
async function submit(kind: 'created' | 'joined') {
  await screen.findByRole('heading', { name: '欢迎，开始你的第一条转发' })
  if (kind === 'joined') fireEvent.click(screen.getByText('受邀协作？加入已有工作空间'))
  const input = screen.getByLabelText(kind === 'created' ? '空间开通码' : '邀请码')
  fireEvent.change(input, { target: { value: 'synthetic-code' } })
  input.focus()
  fireEvent.click(screen.getByRole('button', { name: kind === 'created' ? '创建我的工作空间' : '加入工作空间' }))
}
it.each(['created', 'joined'] as const)('announces an accurate %s result once and focuses the ready home heading', async kind => {
  const { router } = setup(kind)
  await submit(kind)
  await screen.findByRole('region', { name: '运行状态' })
  const heading = screen.getByRole('heading', { name: '转发' })
  await waitFor(() => expect(heading).toHaveFocus())
  expect(await screen.findByRole('status')).toHaveTextContent(kind === 'created' ? '已创建「我的空间」。' : '已加入「团队空间」。')
  fireEvent.click(screen.getByRole('button', { name: '关闭提示' }))
  await act(async () => { await router.navigate('/sources'); await router.navigate('/') })
  await screen.findByRole('region', { name: '运行状态' })
  expect(screen.getByRole('heading', { name: '转发' })).toBeInTheDocument()
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
})
it('preserves user focus if they interact while rules data is loading', async () => {
  const { ready } = setup('created', true)
  await submit('created')
  await screen.findByText('正在读取转发规则…')
  const accountTrigger = screen.getByRole('button', { name: '账户与工作空间' })
  fireEvent.keyDown(document, { key: 'Tab' }); accountTrigger.focus()
  await act(async () => ready())
  await screen.findByRole('region', { name: '运行状态' })
  expect(screen.getByRole('heading', { name: '转发' })).toBeInTheDocument()
  expect(accountTrigger).toHaveFocus()
  expect(await screen.findByRole('status')).toHaveTextContent('已创建「我的空间」。')
  const dismiss = screen.getByRole('button', { name: '关闭提示' })
  dismiss.focus()
  fireEvent.click(dismiss)
  expect(accountTrigger).toHaveFocus()
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
})
it('does not interrupt navigation with a delayed arrival announcement or focus', async () => {
  const { router, ready } = setup('created', true)
  await submit('created'); await screen.findByText('正在读取转发规则…')
  await act(async () => { await router.navigate('/sources') })
  await screen.findByRole('heading', { name: 'X 账号' })
  await act(async () => ready())
  await act(async () => { await router.navigate('/') })
  await waitFor(() => expect(screen.getByRole('region', { name: '运行状态' })).toBeInTheDocument())
  expect(screen.getByRole('heading', { name: '转发' })).toBeInTheDocument()
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
})
