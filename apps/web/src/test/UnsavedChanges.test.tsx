import { StrictMode, useState } from 'react'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createMemoryRouter, Link, Outlet, RouterProvider, useNavigate, MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { UnsavedChangesProvider } from '../components/UnsavedChangesProvider'
import { useUnsavedChanges } from '../lib/unsavedChanges'
import { SourcesPage } from '../pages/SourcesPage'

function ExtraDraft() { useUnsavedChanges(true); return null }
function Draft({ extra = false }: { extra?: boolean }) {
  const [value, setValue] = useState('')
  const [pending, setPending] = useState(false)
  const navigate = useNavigate()
  const { markSaved } = useUnsavedChanges(Boolean(value), pending)
  return <><input aria-label="草稿" value={value} onChange={event => setValue(event.target.value)} />
    <Link to="/other">离开</Link><button onClick={() => setPending(true)}>开始请求</button>
    <button onClick={() => { setPending(false) }}>保存失败</button>
    <button onClick={() => { setPending(false); setValue('') }}>保存成功</button>
    <button onClick={() => { markSaved(); navigate('/other') }}>保存并离开</button>
    {extra && <ExtraDraft />}</>
}
function mount(extra = false) {
  const router = createMemoryRouter([{ element: <UnsavedChangesProvider><Outlet /></UnsavedChangesProvider>, children: [
    { path: '/edit', element: <Draft extra={extra} /> }, { path: '/other', element: <p>其他页面</p> },
  ] }], { initialEntries: ['/other', '/edit'] })
  render(<StrictMode><RouterProvider router={router} /></StrictMode>)
  return router
}
function unload() { const event = new Event('beforeunload', { cancelable: true }); fireEvent(window, event); return event.defaultPrevented }
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

it('离开取消保留草稿，确认后导航；StrictMode下不重复询问', async () => {
  const confirm = vi.spyOn(window, 'confirm')
  mount()
  const user = userEvent.setup()
  await user.type(screen.getByRole('textbox'), '未保存文字')
  await user.click(screen.getByRole('link', { name: '离开' }))
  expect(screen.getAllByRole('dialog')).toHaveLength(1)
  expect(screen.getByRole('dialog', { name: '放弃未保存的修改？' })).toBeInTheDocument()
  expect(screen.getByText('尚未保存的更改将会丢失。')).toBeInTheDocument()
  const cancelButton = screen.getByRole('button', { name: '继续编辑' })
  expect(cancelButton).toHaveFocus()
  await user.click(cancelButton)
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(screen.getByRole('textbox')).toHaveValue('未保存文字')
  await user.click(screen.getByRole('link', { name: '离开' }))
  expect(screen.getAllByRole('dialog')).toHaveLength(1)
  expect(screen.getByRole('dialog', { name: '放弃未保存的修改？' })).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '放弃修改' }))
  expect(await screen.findByText('其他页面')).toBeInTheDocument()
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(confirm).not.toHaveBeenCalled()
  expect(unload()).toBe(false)
})

it('浏览器返回也保护草稿，多个表单只提示一次', async () => {
  const confirm = vi.spyOn(window, 'confirm')
  const router = mount(true)
  const user = userEvent.setup()
  await act(async () => { await router.navigate(-1) })
  expect(router.state.location.pathname).toBe('/edit')
  expect(screen.getAllByRole('dialog')).toHaveLength(1)
  expect(screen.getByRole('dialog', { name: '放弃未保存的修改？' })).toBeInTheDocument()
  await user.keyboard('{Escape}')
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(router.state.location.pathname).toBe('/edit')
  await act(async () => { await router.navigate(-1) })
  expect(screen.getAllByRole('dialog')).toHaveLength(1)
  expect(screen.getByRole('dialog', { name: '放弃未保存的修改？' })).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '放弃修改' }))
  expect(await screen.findByText('其他页面')).toBeInTheDocument()
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(confirm).not.toHaveBeenCalled()
})

it('脏表单/未完成请求拦卸载，失败保留，成功清除', async () => {
  const confirm = vi.spyOn(window, 'confirm')
  mount()
  const user = userEvent.setup()
  expect(unload()).toBe(false)
  await user.type(screen.getByRole('textbox'), '草稿')
  expect(unload()).toBe(true)
  await user.click(screen.getByRole('button', { name: '开始请求' }))
  await user.click(screen.getByRole('link', { name: '离开' }))
  expect(screen.getByRole('dialog', { name: '操作仍在处理中，确定离开？' })).toBeInTheDocument()
  expect(screen.getByText('离开不会取消请求，请稍后核对结果。')).toBeInTheDocument()
  const stayButton = screen.getByRole('button', { name: '留在当前页' })
  expect(stayButton).toHaveFocus()
  expect(screen.getByRole('button', { name: '仍然离开' })).toBeInTheDocument()
  await user.click(stayButton)
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '保存失败' }))
  expect(unload()).toBe(true)
  await user.click(screen.getByRole('button', { name: '保存成功' }))
  expect(unload()).toBe(false)
  await user.click(screen.getByRole('link', { name: '离开' }))
  expect(await screen.findByText('其他页面')).toBeInTheDocument()
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(confirm).not.toHaveBeenCalled()
})

it('保存成功后立即导航无需再次确认', async () => {
  const confirm = vi.spyOn(window, 'confirm')
  mount()
  const user = userEvent.setup()
  await user.type(screen.getByRole('textbox'), '草稿')
  await user.click(screen.getByRole('button', { name: '保存并离开' }))
  expect(await screen.findByText('其他页面')).toBeInTheDocument()
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(confirm).not.toHaveBeenCalled()
})

it('来源输入不抢焦点，Escape取消保留草稿，确认放弃后重开为空', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('[]')))
  const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
  render(<MemoryRouter><SourcesPage workspaceId="w" role="owner" notify={vi.fn()} /></MemoryRouter>)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /添加 X 账号/ }))
  const field = screen.getByRole('textbox', { name: /X 用户名/ })
  await user.type(field, 'somebody')
  expect(field).toHaveValue('somebody')
  expect(field).toHaveFocus()
  await user.keyboard('{Escape}')
  expect(field).toHaveValue('somebody')
  expect(screen.getByRole('dialog')).toBeInTheDocument()
  await user.keyboard('{Escape}')
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  await user.click(screen.getByRole('button', { name: /添加 X 账号/ }))
  expect(screen.getByRole('textbox', { name: /X 用户名/ })).toHaveValue('')
  expect(confirm).toHaveBeenCalledTimes(2)
})
