import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { RulesPage } from '../pages/RulesPage'
import type { Subscription, WorkspaceRole } from '../lib/api'

const first: Subscription = { id: 'r1', channel_id: 'c1', channel_title: '科技频道', x_source_id: 's1', x_source_username: 'one', include_originals: true, include_quotes: true, include_replies: false, include_reposts: false, include_images: true, status: 'active', created_at: '2026-10-15T00:00:00Z', updated_at: '2026-10-15T00:00:00Z' }
const second: Subscription = { ...first, id: 'r2', x_source_username: 'two', channel_title: '第二频道' }
function respond(body: unknown, status = 200) { return new Response(status === 204 ? null : JSON.stringify(body), { status }) }
function setup(role: WorkspaceRole = 'owner', handler?: (path: string, init: RequestInit) => Response | Promise<Response>) {
  const mock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input)
    if (init?.method) return handler ? handler(path, init) : respond({ ...first, ...JSON.parse(String(init.body ?? '{}')) })
    if (path.includes('/deliveries/page')) return respond({ items: [], next_cursor: null })
    if (path.endsWith('/subscriptions')) return respond([first, second])
    if (path.endsWith('/channels') || path.endsWith('/x-sources')) return respond([])
    throw new Error(path)
  })
  vi.stubGlobal('fetch', mock)
  render(<MemoryRouter><RulesPage workspaceId="w" role={role} notify={vi.fn()} /></MemoryRouter>)
  return mock
}
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

it('编辑保留固定来源目标，失败保留输入并成功发送仅过滤字段', async () => {
  let tries = 0
  const mock = setup('owner', (_path, init) => ++tries === 1 ? respond({ detail: '保存暂时失败' }, 503) : respond({ ...first, ...JSON.parse(String(init.body)) }))
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: '编辑 @one 到 科技频道' }))
  const dialog = screen.getByRole('dialog', { name: '编辑转发内容' })
  expect(within(dialog).queryByRole('combobox')).not.toBeInTheDocument()
  await user.click(within(dialog).getByRole('checkbox', { name: '回复' }))
  await user.click(within(dialog).getByRole('button', { name: '保存转发内容' }))
  expect(await within(dialog).findByText('保存暂时失败')).toBeInTheDocument()
  expect(within(dialog).getByRole('button', { name: '保存转发内容' })).toBeDisabled()
  await user.click(within(dialog).getByRole('button', { name: '读取规则核对结果' }))
  await waitFor(() => expect(within(dialog).getByRole('button', { name: '保存转发内容' })).toBeEnabled())
  expect(within(dialog).getByRole('checkbox', { name: '回复' })).toBeChecked()
  await user.click(within(dialog).getByRole('button', { name: '保存转发内容' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  const patch = mock.mock.calls.filter(([, init]) => init?.method === 'PATCH').at(-1)?.[1]
  expect(JSON.parse(String(patch?.body))).toEqual({ include_originals: true, include_quotes: true, include_replies: true, include_reposts: false, include_images: true, require_image: false, require_video: false })
})

it('禁止关闭全部帖子类型，不发请求；取消恢复编辑按钮焦点', async () => {
  const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
  const mock = setup()
  const user = userEvent.setup()
  const trigger = await screen.findByRole('button', { name: '编辑 @one 到 科技频道' })
  await user.click(trigger)
  const dialog = screen.getByRole('dialog', { name: '编辑转发内容' })
  await user.click(within(dialog).getByRole('checkbox', { name: '原帖' }))
  await user.click(within(dialog).getByRole('checkbox', { name: '引用帖' }))
  await user.click(within(dialog).getByRole('button', { name: '保存转发内容' }))
  expect(await within(dialog).findByRole('alert')).toHaveTextContent('至少需要选择一种帖子类型')
  expect(mock.mock.calls.some(([, init]) => init?.method)).toBe(false)
  await user.click(within(dialog).getByRole('button', { name: '取消' }))
  expect(confirm).toHaveBeenCalledWith(expect.stringContaining('尚未保存'))
  expect(dialog).toBeInTheDocument()
  expect(within(dialog).getByRole('checkbox', { name: '原帖' })).not.toBeChecked()
  await user.keyboard('{Escape}')
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(trigger).toHaveFocus()
})

it('删除先确认影响，失败保留对话框，成功移除行', async () => {
  let calls = 0
  const mock = setup('owner', () => ++calls === 1 ? respond({ detail: '删除失败' }, 503) : respond(null, 204))
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: '编辑 @one 到 科技频道' }))
  const editDialog = screen.getByRole('dialog', { name: '编辑转发内容' })
  await user.click(within(editDialog).getByRole('button', { name: '删除这条转发规则' }))
  const dialog = screen.getByRole('dialog', { name: '删除这条转发规则？' })
  expect(within(dialog).getByText(/已有投递记录保留/)).toHaveTextContent('不影响其他工作空间')
  expect(mock.mock.calls.some(([, init]) => init?.method === 'DELETE')).toBe(false)
  await user.click(within(dialog).getByRole('button', { name: '确认删除规则' }))
  expect(await within(dialog).findByRole('alert')).toHaveTextContent('删除失败')
  await user.click(within(dialog).getByRole('button', { name: '确认删除规则' }))
  await waitFor(() => expect(screen.queryByRole('button', { name: '编辑 @one 到 科技频道' })).not.toBeInTheDocument())
})

it('批量先确认，逐项展示部分失败，筛选清除隐藏选择', async () => {
  const mock = setup('owner', (path) => path.endsWith('r1') ? respond({ ...first, status: 'paused' }) : respond({ detail: '没有权限' }, 403))
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: '选择' }))
  const selectAll = screen.getByRole('checkbox', { name: '选择当前筛选的全部规则' })
  expect(screen.queryByText(/更改筛选会清空选择/)).not.toBeInTheDocument()
  await user.click(selectAll)
  expect(screen.getByText(/更改筛选会清空选择/)).toBeVisible()
  await user.click(screen.getByRole('button', { name: '批量暂停' }))
  expect(mock.mock.calls.some(([, init]) => init?.method)).toBe(false)
  expect(screen.getByText(/暂停期间被领取的待发送任务会永久跳过/)).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '确认批量暂停' }))
  expect(await screen.findByText(/成功 1 条，失败 1 条/)).toBeInTheDocument()
  expect(screen.getByText(/@two → 第二频道：没有权限/)).toBeInTheDocument()
  await user.type(screen.getByRole('searchbox', { name: '搜索规则' }), 'one')
  expect(screen.getByRole('searchbox', { name: '搜索规则' })).toHaveValue('one')
  expect(screen.getByRole('searchbox', { name: '搜索规则' })).toHaveFocus()
  expect(screen.getByText('已选 0 条')).toBeInTheDocument()
  expect(screen.queryByText(/更改筛选会清空选择/)).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: '批量恢复' })).toBeDisabled()
})

it.each(['operator', 'viewer'] as const)('%s的规则操作保持权限', async (role) => {
  setup(role)
  const list = await screen.findByRole('list', { name: '转发规则列表' })
  await within(list).findByText('@one')
  expect(screen.queryByRole('button', { name: /编辑 @/ })).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /删除 @/ })).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: '批量恢复' })).not.toBeInTheDocument()
  if (role === 'viewer') expect(screen.queryByRole('checkbox', { name: '选择当前筛选的全部规则' })).not.toBeInTheDocument()
})

it('处理中禁用重复提交和取消，不产生第二次PATCH', async () => {
  let complete!: (response: Response) => void
  const mock = setup('owner', () => new Promise((resolve) => { complete = resolve }))
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: '编辑 @one 到 科技频道' }))
  await user.click(screen.getByRole('button', { name: '保存转发内容' }))
  expect(screen.getByRole('button', { name: '正在保存…' })).toBeDisabled()
  expect(screen.getByRole('button', { name: '取消' })).toBeDisabled()
  await user.keyboard('{Escape}')
  expect(screen.getByRole('dialog')).toBeInTheDocument()
  complete(respond(first))
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  expect(mock.mock.calls.filter(([, init]) => init?.method === 'PATCH')).toHaveLength(1)
})

it('规则卡光路区分运行/异常/暂停，开关受 operator 与 viewer 权限门控', async () => {
  const pausedRule: Subscription = { ...second, id: 'r2', status: 'paused' }
  const warnChannel = { id: 'c1', title: '科技频道', status: 'active', bot_can_post: true, consecutive_failures: 3 }
  const healthyChannel = { id: 'c2', title: '第二频道', status: 'active', bot_can_post: true, consecutive_failures: 0 }
  const mock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input)
    if (init?.method === 'PATCH') return respond({ ...first, ...JSON.parse(String(init.body ?? '{}')) })
    if (path.endsWith('/subscriptions')) return respond([first, { ...pausedRule, channel_id: 'c2' }])
    if (path.endsWith('/channels')) return respond([warnChannel, healthyChannel])
    if (path.endsWith('/x-sources')) return respond([])
    throw new Error(path)
  })
  vi.stubGlobal('fetch', mock)
  const user = userEvent.setup()
  const { container, unmount } = render(<MemoryRouter><RulesPage workspaceId="w" role="operator" notify={vi.fn()} /></MemoryRouter>)
  const pauseSwitch = await screen.findByRole('switch', { name: '暂停 @one' })
  const resumeSwitch = screen.getByRole('switch', { name: '恢复 @two' })
  expect(pauseSwitch).toHaveAttribute('aria-checked', 'true')
  expect(pauseSwitch).toBeEnabled()
  expect(resumeSwitch).toHaveAttribute('aria-checked', 'false')
  expect(resumeSwitch).toBeDisabled()
  expect(container.querySelectorAll('.rpath.warn')).toHaveLength(1)
  expect(screen.getByText('频道连续失败 3 次')).toBeVisible()
  expect(container.querySelectorAll('.rule-card.off')).toHaveLength(1)
  await user.click(pauseSwitch)
  await waitFor(() => expect(screen.getByRole('switch', { name: '恢复 @one' })).toBeDisabled())
  unmount()

  render(<MemoryRouter><RulesPage workspaceId="w" role="viewer" notify={vi.fn()} /></MemoryRouter>)
  expect(await screen.findByRole('switch', { name: '暂停 @one' })).toBeDisabled()
})
