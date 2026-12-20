import { act, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { RuleSamplePreview } from '../components/RuleSamplePreview'
import type { RuleDraft, TelegramChannel } from '../lib/api'

const draft: RuleDraft = {
  x_source_id: 'source', include_originals: true, include_quotes: true,
  include_replies: false, include_reposts: false, include_images: true, require_image: false,
}
const channels = [{ id: 'one', title: '一' }, { id: 'two', title: '二' }] as TelegramChannel[]
const result = {
  channel_id: 'one', template_layout: 'auto', post_text: '示例', post_url: 'https://x.com/example/status/1',
  matched: true, reason: 'matched', media_types: [], messages: [
    { kind: 'text', text: '预览正文', media_types: [], original_link: true },
  ],
}
const reply = (body: unknown) => new Response(JSON.stringify(body))
afterEach(() => vi.unstubAllGlobals())

it('预览只读取本来源样本，切频道时丢弃旧响应并显示过滤原因', async () => {
  let release!: (value: Response) => void
  const fetch = vi.fn(async (input: string, init?: RequestInit) => {
    if (input.endsWith('/deliveries/page?source_id=source')) {
      return reply({ items: [
        { id: 'sample', x_source_id: 'source', post_text: '当前样本' },
        { id: 'other', x_source_id: 'other', post_text: '无关样本' },
      ] })
    }
    if (!input.endsWith('/subscriptions/preview') || init?.method !== 'POST') throw new Error()
    const request = JSON.parse(String(init.body))
    if (request.channel_id === 'one') return new Promise<Response>((resolve) => { release = resolve })
    return reply({ ...result, channel_id: 'two', matched: false, reason: 'image_required', messages: [] })
  })
  vi.stubGlobal('fetch', fetch)
  render(<RuleSamplePreview workspaceId="space" channels={channels} primaryId="one" draft={{ ...draft, require_image: true }} />)
  fireEvent.click(screen.getByRole('button', { name: '用历史帖子预览' }))
  await screen.findByRole('option', { name: /当前样本/ })
  expect(screen.queryByRole('option', { name: /无关样本/ })).not.toBeInTheDocument()
  fireEvent.change(screen.getByLabelText('选择本账号的历史帖子'), { target: { value: 'sample' } })
  fireEvent.click(screen.getByRole('button', { name: /预览规则效果/ }))
  fireEvent.change(screen.getByLabelText('预览频道'), { target: { value: 'two' } })
  fireEvent.click(screen.getByRole('button', { name: /预览规则效果/ }))
  expect(await screen.findByRole('status')).toHaveTextContent('没有照片')
  await act(async () => release(reply(result)))
  expect(screen.queryByText('预览正文')).not.toBeInTheDocument()
  expect(screen.getByRole('status')).toHaveTextContent('没有照片')
  expect(fetch.mock.calls).toHaveLength(3)
  expect(JSON.parse(String(fetch.mock.calls[2]?.[1]?.body))).toMatchObject({
    channel_id: 'two', sample_delivery_id: 'sample', require_image: true, x_source_id: 'source',
  })
})
