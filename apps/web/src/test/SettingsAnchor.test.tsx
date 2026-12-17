import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { SettingsPage } from '../pages/SettingsPage'

const settings = { name: '测试空间', timezone: 'Asia/Shanghai' }
const requiredCred = { configured: false }
const noApiCred = { configured: false, updated_at: null, required: false, mode: 'no_api_public' }
const response = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

function show(path = '/settings#x-credential') {
  render(
    <MemoryRouter initialEntries={[path]}>
      <div id="main-content" tabIndex={-1}>
        <SettingsPage workspaceId="w" role="owner" notify={vi.fn()} onSaved={vi.fn()} onDeleted={vi.fn()} />
      </div>
    </MemoryRouter>,
  )
}

it('auto-opens 采集与系统诊断 dialog on /settings#x-credential and keeps focus inside when settings finish loading', async () => {
  let resolve!: (value: Response) => void
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/settings')) return new Promise<Response>((done) => { resolve = done })
      if (url.endsWith('/template')) return response({ layout: 'auto' })
      if (url.endsWith('/x-credential')) return response(requiredCred)
      throw new Error(`Unexpected request: ${url}`)
    }),
  )
  show('/settings#x-credential')

  const dialog = await screen.findByRole('dialog', { name: '采集与系统诊断' })
  expect(dialog).toBeVisible()
  const tokenInput = await within(dialog).findByLabelText('Bearer Token')
  expect(dialog.contains(document.activeElement)).toBe(true)

  await act(async () => resolve(response(settings)))
  expect(screen.getByRole('dialog', { name: '采集与系统诊断' })).toBeVisible()
  expect(dialog.contains(document.activeElement)).toBe(true)
  expect(tokenInput).not.toHaveFocus()

  fireEvent.click(within(dialog).getByRole('button', { name: '关闭' }))
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '采集与系统诊断' })).not.toBeInTheDocument())
  expect(screen.getByLabelText('工作空间名称')).toHaveValue('测试空间')
})

it.each(['pointerdown', 'keydown'] as const)(
  'does not interrupt user input inside diagnostics dialog during delayed settings loading after %s',
  async (event) => {
    let resolve!: (value: Response) => void
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/settings')) return new Promise<Response>((done) => { resolve = done })
        if (url.endsWith('/template')) return response({ layout: 'auto' })
        if (url.endsWith('/x-credential')) return response(requiredCred)
        throw new Error(`Unexpected request: ${url}`)
      }),
    )
    show('/settings#x-credential')
    const input = await screen.findByLabelText('Bearer Token')
    if (event === 'pointerdown') fireEvent.pointerDown(input)
    else fireEvent.keyDown(document, { key: 'Tab' })
    input.focus()
    fireEvent.change(input, { target: { value: 'synthetic-draft' } })
    await act(async () => resolve(response(settings)))
    expect(input).toHaveFocus()
    expect(input).toHaveValue('synthetic-draft')
  },
)

it('leaves diagnostics dialog closed on ordinary settings navigation and exposes trigger row', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/settings')) return response(settings)
      if (url.endsWith('/template')) return response({ layout: 'auto' })
      if (url.endsWith('/x-credential')) return response(noApiCred)
      throw new Error(`Unexpected request: ${url}`)
    }),
  )
  show('/settings')
  await screen.findByLabelText('工作空间名称')
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  const trigger = screen.getByRole('button', { name: /采集与系统诊断/ })
  expect(trigger).toHaveAttribute('id', 'x-credential')
  expect(trigger).not.toHaveFocus()
})

it('renders 3 grouped sections, timezone sheet, inline format control, workspace code sheet, links, and platform-admin-only row', async () => {
  const onCreated = vi.fn()
  const onSaved = vi.fn()
  const notify = vi.fn()
  const createdSession = {
    user: {
      id: 'u1',
      telegram_id: 101,
      first_name: '所有者',
      last_name: null,
      username: null,
      photo_url: null,
      is_platform_admin: true,
    },
    current_workspace: { id: 'w-new', name: '新空间', role: 'owner' as const, timezone: 'Asia/Shanghai' },
    workspaces: [{ id: 'w-new', name: '新空间', role: 'owner' as const, timezone: 'Asia/Shanghai' }],
  }
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    if (url.endsWith('/settings') && init?.method === 'PATCH') {
      return response(JSON.parse(String(init.body)))
    }
    if (url.endsWith('/settings')) return response(settings)
    if (url.endsWith('/template') && init?.method === 'PATCH') {
      return response(JSON.parse(String(init.body)))
    }
    if (url.endsWith('/template')) return response({ layout: 'auto' })
    if (url.endsWith('/x-credential')) return response(noApiCred)
    if (url.endsWith('/workspace-codes/redeem') && init?.method === 'POST') return response(createdSession)
    throw new Error(`Unexpected request: ${url}`)
  })
  vi.stubGlobal('fetch', fetchMock)

  const { rerender } = render(
    <MemoryRouter initialEntries={['/settings']}>
      <SettingsPage
        workspaceId="w"
        role="owner"
        notify={notify}
        onSaved={onSaved}
        onDeleted={vi.fn()}
        onCreated={onCreated}
      />
    </MemoryRouter>,
  )

  expect(await screen.findByRole('heading', { name: '转发' })).toBeInTheDocument()
  expect(screen.getByRole('heading', { name: '协作' })).toBeInTheDocument()
  expect(screen.getByRole('heading', { name: '高级与账户' })).toBeInTheDocument()

  expect(screen.getByRole('link', { name: /X 账号/ })).toHaveAttribute('href', '/sources')
  expect(screen.getByRole('link', { name: /Telegram 频道/ })).toHaveAttribute('href', '/channels')
  expect(screen.getByRole('link', { name: /成员管理/ })).toHaveAttribute('href', '/members')
  expect(screen.queryByRole('link', { name: /平台管理/ })).not.toBeInTheDocument()
  expect(screen.queryByRole('link', { name: /消息模板/ })).not.toBeInTheDocument()
  expect(screen.queryByText(/每日摘要/)).not.toBeInTheDocument()
  expect(screen.queryByText(/静默时段/)).not.toBeInTheDocument()

  // Inline 转发格式 SegmentedControl
  const formatGroup = screen.getByRole('group', { name: '转发格式' })
  const autoBtn = within(formatGroup).getByRole('button', { name: '自动合并' })
  const textFirstBtn = within(formatGroup).getByRole('button', { name: '正文优先' })
  expect(autoBtn).toHaveAttribute('aria-pressed', 'true')
  expect(textFirstBtn).toHaveAttribute('aria-pressed', 'false')
  fireEvent.click(textFirstBtn)
  await waitFor(() => expect(textFirstBtn).toHaveAttribute('aria-pressed', 'true'))
  expect(notify).toHaveBeenCalledWith('转发格式已更新')
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/v1/workspaces/w/template',
    expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ layout: 'text_first' }) }),
  )

  // Timezone row opens 选择时区 Sheet with preview, preset selection, and save
  const tzRow = screen.getByRole('button', { name: /时区/ })
  expect(tzRow).toHaveTextContent('北京时间')
  expect(tzRow.querySelector('svg[data-icon="globe"]')).not.toBeNull()
  fireEvent.click(tzRow)
  const tzDialog = await screen.findByRole('dialog', { name: '选择时区' })
  const tokyoOption = within(tzDialog).getByRole('button', { name: /东京时间/ })
  fireEvent.click(tokyoOption)
  expect(tokyoOption).toHaveAttribute('aria-pressed', 'true')
  const tzSaveBtn = within(tzDialog).getByRole('button', { name: '保存' })
  expect(tzSaveBtn).toBeEnabled()
  fireEvent.click(tzSaveBtn)
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '选择时区' })).not.toBeInTheDocument())
  expect(onSaved).toHaveBeenCalledWith('w', { name: '测试空间', timezone: 'Asia/Tokyo' })
  expect(screen.getByRole('button', { name: /时区/ })).toHaveTextContent('东京时间')

  // Workspace activation code row opens 使用空间开通码 Sheet
  fireEvent.click(screen.getByRole('button', { name: /使用空间开通码/ }))
  const codeDialog = await screen.findByRole('dialog', { name: '使用空间开通码' })
  fireEvent.change(within(codeDialog).getByLabelText('空间开通码'), { target: { value: 'ACT-123' } })
  fireEvent.change(within(codeDialog).getByLabelText('新工作空间名称'), { target: { value: '新空间' } })
  fireEvent.click(within(codeDialog).getByRole('button', { name: '创建我的工作空间' }))
  await waitFor(() => expect(onCreated).toHaveBeenCalledWith(createdSession))
  expect(screen.queryByRole('dialog', { name: '使用空间开通码' })).not.toBeInTheDocument()

  // Platform owners additionally see the Platform Management row
  rerender(
    <MemoryRouter initialEntries={['/settings']}>
      <SettingsPage
        workspaceId="w"
        role="owner"
        isPlatformOwner
        notify={notify}
        onSaved={onSaved}
        onDeleted={vi.fn()}
        onCreated={onCreated}
      />
    </MemoryRouter>,
  )
  expect(screen.getByRole('link', { name: /平台管理/ })).toHaveAttribute('href', '/admin')
})
