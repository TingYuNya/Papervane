import { expect, it } from 'vitest'
import { clockOf, dayOf, safeImage, summaryOf } from '../lib/format'

const all = { include_originals: true, include_quotes: true, include_replies: true, include_reposts: true, include_images: true, require_image: false, require_video: false }

it('日期按空间时区算', () => {
  const now = new Date('2026-12-24T17:00:00Z')
  expect(dayOf('2026-12-24T16:30:00Z', 'Asia/Shanghai', now)).toBe('今天')
  expect(dayOf('2026-12-24T15:30:00Z', 'Asia/Shanghai', now)).toBe('昨天')
  expect(dayOf('2026-12-01T00:00:00Z', 'Asia/Shanghai', now)).toBe('12月1日')
  expect(clockOf('2026-12-24T16:05:00Z', 'Asia/Shanghai')).toBe('00:05')
})

it('一行说清转发内容', () => {
  expect(summaryOf(all)).toBe('全部帖子')
  expect(summaryOf({ ...all, include_replies: false, include_reposts: false, require_image: true })).toBe('原帖、引用、有图')
  expect(summaryOf({ ...all, include_quotes: false, include_replies: false, include_reposts: false, include_images: false })).toBe('仅原帖、不带附件')
})

it('只加载官方图床', () => {
  expect(safeImage('https://pbs.twimg.com/media/a.jpg')).not.toBeNull()
  expect(safeImage('https://pbs.twimg.com.evil.example/a.jpg')).toBeNull()
  expect(safeImage('javascript:alert(1)')).toBeNull()
})
