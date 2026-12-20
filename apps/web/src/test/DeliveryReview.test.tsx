import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import type { DeliveryRecord } from '../lib/api'
import { DeliveriesPage } from '../pages/DeliveriesPage'

const response = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

afterEach(() => vi.unstubAllGlobals())

it('同一投递再次进入待核对时，旧确认失效并要求重新勾选', async () => {
  const initial = 'a'.repeat(64)
  const next = 'b'.repeat(64)
  const stamp = '2026-10-15T00:00:00Z'
  const delivery: DeliveryRecord = {
    id: 'delivery', status: 'uncertain', channel_id: 'channel', channel_title: '测试频道', channel_username: null,
    x_source_id: 'source', x_source_username: 'sample', x_source_display_name: '来源', x_post_id: '123',
    post_text: '待核对的消息', x_created_at: stamp, received_at: stamp, created_at: stamp, updated_at: stamp,
    is_reply: false, is_quote: false, is_repost: false, media_count: 0, include_images: false, attempt_count: 1,
    next_attempt_at: null, last_error_code: 'telegram_network_uncertain', error_message: '请先核对频道',
    telegram_message_id: null, previous_telegram_message_id: null, x_post_url: 'https://x.com/sample/status/123',
    telegram_message_url: null, enqueued_at: null, review_action: null, reviewed_by_user_id: null,
    reviewed_at: null, can_confirm_sent: true, can_retry: true,
  }
  const reviews: unknown[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input)
    if (path.endsWith('/deliveries/page')) {
      return response({ items: [{ ...delivery, review_version: reviews.length ? next : initial }], next_cursor: null })
    }
    if (path.endsWith('/deliveries/delivery/review')) {
      reviews.push(JSON.parse(String(init?.body)))
      if (reviews.length === 1) return response({ detail: '投递已变化，请重新核对' }, 409)
      return response({ ...delivery, status: 'queued', can_confirm_sent: false, can_retry: false })
    }
    return response([])
  }))
  const user = userEvent.setup()
  const notify = vi.fn()
  render(<MemoryRouter><DeliveriesPage workspaceId="one" role="owner" notify={notify} /></MemoryRouter>)
  for (const version of [initial, next]) {
    await user.click(await screen.findByRole('button', { name: '确认未发送并重试' }))
    const submit = screen.getByRole('button', { name: '重新排队' })
    expect(submit).toBeDisabled()
    await user.click(screen.getByRole('checkbox', { name: '我已确认原消息没有发送' }))
    await user.click(submit)
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(reviews.at(-1)).toEqual({ action: 'retry', confirm_original_not_sent: true, expected_review_version: version })
  }
  expect(reviews).toHaveLength(2)
  expect(notify).toHaveBeenCalledWith('投递已重新排队。')
})
