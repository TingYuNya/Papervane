import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import { DeliveriesPage } from '../pages/DeliveriesPage'
import type { DeliveryRecord } from '../lib/api'

const response = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

const quietOverview = {
  timezone: 'UTC',
  day: '2026-10-16',
  sent_today: 0,
  sent_without_time: 0,
  delivery_counts: { queued: 0, processing: 0, sent: 0, failed: 0, skipped: 0, uncertain: 0 },
  recent_deliveries: [],
  attention_deliveries: [],
  services: { observed_at: '2026-10-16T00:00:00Z', collector: 'polling', worker: 'fresh' },
}

const record: DeliveryRecord = {
  id: 'first', status: 'sent', channel_id: 'channel', channel_title: '测试频道', channel_username: null,
  x_source_id: 'source', x_source_username: 'sample', x_source_display_name: '示例来源', x_post_id: '123', post_text: '第一页正文',
  x_created_at: '2026-10-15T00:00:00Z', received_at: '2026-10-15T00:00:00Z', created_at: '2026-10-15T00:00:00Z', updated_at: '2026-10-15T00:00:00Z',
  is_reply: false, is_quote: false, is_repost: false, media_count: 1, media: [{ type: 'photo', url: 'https://pbs.twimg.com/example.jpg', alt_text: '示例图片' }], include_images: true, attempt_count: 1,
  next_attempt_at: null, last_error_code: null, error_message: null, telegram_message_id: 1, previous_telegram_message_id: null,
  x_post_url: 'https://x.com/sample/status/123', telegram_message_url: null, enqueued_at: null,
  review_action: null, reviewed_by_user_id: null, reviewed_at: null, can_confirm_sent: false, can_retry: false,
}

type PageHandler = (url: string) => Response | Promise<Response>

function stubDeliveriesFetch(handlers: PageHandler[]) {
  const pageCalls: string[] = []
  let index = 0
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input)
    if (url.includes('/deliveries/page')) {
      pageCalls.push(url)
      const handler = handlers[index++]
      if (!handler) throw new Error(`Unexpected /deliveries/page call #${index}: ${url}`)
      return Promise.resolve(handler(url))
    }
    if (url.endsWith('/overview')) return Promise.resolve(response(quietOverview))
    if (url.endsWith('/channels')) return Promise.resolve(response([]))
    return Promise.resolve(response([]))
  })
  vi.stubGlobal('fetch', fetchMock)
  return { fetchMock, pageCalls }
}

afterEach(() => vi.unstubAllGlobals())

it('分页失败保留列表，重试追加记录且保留选中详情', async () => {
  const { pageCalls } = stubDeliveriesFetch([
    () => response({ items: [record], next_cursor: 'first' }),
    () => response({ detail: '读取下一页失败' }, 503),
    () => response({ items: [{ ...record, id: 'second', post_text: '第二页正文' }], next_cursor: null }),
  ])
  render(<MemoryRouter><DeliveriesPage workspaceId="one" role="viewer" notify={vi.fn()} /></MemoryRouter>)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: '加载更早记录' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('读取下一页失败')
  expect(screen.getByRole('complementary', { name: '投递详情' })).toHaveTextContent('第一页正文')
  await user.click(screen.getByRole('button', { name: '重试加载更多' }))
  expect(await screen.findByText('第二页正文')).toBeInTheDocument()
  expect(screen.getByText('2 条记录')).toBeInTheDocument()
  expect(screen.getByRole('complementary', { name: '投递详情' })).toHaveTextContent('第一页正文')
  await waitFor(() => expect(screen.getByRole('button', { name: /第二页正文/ })).toHaveFocus())
  expect(pageCalls.at(2)).toBe('/api/v1/workspaces/one/deliveries/page?cursor=first')
})

it('切换状态后忽略旧的分页响应，不把旧结果追加到新筛选', async () => {
  let resolveMore!: (result: Response) => void
  const { pageCalls } = stubDeliveriesFetch([
    () => response({ items: [record], next_cursor: 'first' }),
    () => new Promise<Response>((resolve) => { resolveMore = resolve }),
    () => response({ items: [{ ...record, id: 'failure', status: 'failed', post_text: '当前失败记录' }], next_cursor: null }),
  ])
  render(<MemoryRouter><DeliveriesPage workspaceId="one" role="viewer" notify={vi.fn()} /></MemoryRouter>)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: '加载更早记录' }))
  const filterGroup = screen.getByRole('group', { name: '按投递状态筛选' })
  await user.click(within(filterGroup).getByRole('button', { name: '失败' }))
  await screen.findAllByText('当前失败记录')
  expect(pageCalls.at(2)).toContain('status=failed')
  await act(async () => resolveMore(response({ items: [{ ...record, id: 'old', post_text: '旧分页结果' }], next_cursor: 'old' })))
  expect(screen.queryByText('旧分页结果')).not.toBeInTheDocument()
  expect(screen.getByText('1 条记录')).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: '加载更早记录' })).not.toBeInTheDocument()
})

it('提交搜索查全部历史，改变工作空间后旧响应不会覆盖新记录', async () => {
  let resolveSearch!: (result: Response) => void
  const { pageCalls } = stubDeliveriesFetch([
    () => response({ items: [record], next_cursor: null }),
    () => new Promise<Response>((resolve) => { resolveSearch = resolve }),
    () => response({ items: [{ ...record, id: 'other', post_text: '第二空间结果' }], next_cursor: null }),
  ])
  const { rerender } = render(<MemoryRouter><DeliveriesPage workspaceId="one" role="viewer" notify={vi.fn()} /></MemoryRouter>)
  await screen.findByText('已显示全部匹配记录')
  fireEvent.change(screen.getByRole('searchbox'), { target: { value: '历史%内容' } })
  fireEvent.submit(screen.getByRole('search'))
  await waitFor(() => expect(pageCalls).toHaveLength(2))
  expect(pageCalls.at(1)).toContain('search=%E5%8E%86%E5%8F%B2%25%E5%86%85%E5%AE%B9')
  rerender(<MemoryRouter><DeliveriesPage workspaceId="two" role="viewer" notify={vi.fn()} /></MemoryRouter>)
  await screen.findAllByText('第二空间结果')
  await act(async () => resolveSearch(response({ items: [{ ...record, post_text: '第一空间过期搜索' }], next_cursor: null })))
  expect(screen.queryByText('第一空间过期搜索')).not.toBeInTheDocument()
  expect(screen.getByText('1 条记录')).toBeInTheDocument()
})

it('快速重复加载只发一次请求，刷新后丢弃该请求的延迟失败', async () => {
  let rejectMore!: (reason: Error) => void
  const { pageCalls } = stubDeliveriesFetch([
    () => response({ items: [record], next_cursor: 'first' }),
    () => new Promise<Response>((_, reject) => { rejectMore = reject }),
    () => response({ items: [record], next_cursor: null }),
  ])
  render(<MemoryRouter><DeliveriesPage workspaceId="one" role="viewer" notify={vi.fn()} /></MemoryRouter>)
  const button = await screen.findByRole('button', { name: '加载更早记录' })
  fireEvent.click(button)
  fireEvent.click(button)
  expect(pageCalls).toHaveLength(2)
  fireEvent.click(screen.getByRole('button', { name: '刷新' }))
  await screen.findByText('已显示全部匹配记录')
  await act(async () => rejectMore(new Error('旧分页失败')))
  expect(screen.queryByText('旧分页失败')).not.toBeInTheDocument()
})

it('按工作空间时区将投递记录分组展示，保留时间组标题与完整选择交互', async () => {
  stubDeliveriesFetch([
    () =>
      response({
        items: [
          { ...record, id: 'day2-a', created_at: '2026-10-16T02:00:00Z', post_text: '十六日第一条' },
          { ...record, id: 'day2-b', created_at: '2026-10-16T01:00:00Z', post_text: '十六日第二条' },
          { ...record, id: 'day1-a', created_at: '2026-10-15T10:00:00Z', post_text: '十五日记录' },
        ],
        next_cursor: null,
      }),
  ])
  render(<MemoryRouter><DeliveriesPage workspaceId="one" role="viewer" timezone="UTC" notify={vi.fn()} /></MemoryRouter>)

  expect(await screen.findByRole('heading', { name: /10 月 16 日/ })).toBeInTheDocument()
  expect(screen.getByRole('heading', { name: /10 月 15 日/ })).toBeInTheDocument()
  const day16 = screen.getByRole('region', { name: /10 月 16 日/ })
  expect(day16.querySelectorAll('.delivery-row')).toHaveLength(2)
  const day15 = screen.getByRole('region', { name: /10 月 15 日/ })
  expect(day15.querySelectorAll('.delivery-row')).toHaveLength(1)
})
