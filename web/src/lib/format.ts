import type { Filters } from './api'

const parts = (value: string | Date, timeZone: string) => {
  const list = new Intl.DateTimeFormat('en-CA', { timeZone, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).formatToParts(new Date(value))
  const pick = (type: string) => list.find((part) => part.type === type)?.value ?? ''
  return { day: `${pick('year')}-${pick('month')}-${pick('day')}`, month: Number(pick('month')), date: Number(pick('day')), time: `${pick('hour')}:${pick('minute')}` }
}

export const clockOf = (value: string, zone: string) => parts(value, zone).time

/** 今天、昨天，或几月几日。 */
export function dayOf(value: string, zone: string, now = new Date()) {
  const at = parts(value, zone)
  if (at.day === parts(now, zone).day) return '今天'
  if (at.day === parts(new Date(now.getTime() - 86_400_000), zone).day) return '昨天'
  return `${at.month}月${at.date}日`
}

export function momentOf(value: string | null, zone: string) {
  return value ? `${dayOf(value, zone)} ${clockOf(value, zone)}` : '还没有'
}

const kinds = [
  ['include_originals', '原帖'],
  ['include_quotes', '引用'],
  ['include_replies', '回复'],
  ['include_reposts', '转帖'],
] as const

/** 一行说清转发哪些内容。 */
export function summaryOf(filters: Filters) {
  const picked = kinds.filter(([key]) => filters[key]).map(([, label]) => label)
  const types = picked.length === kinds.length ? '全部帖子' : picked.length === 1 ? `仅${picked[0]}` : picked.join('、')
  const media = filters.require_image && filters.require_video ? '有图且有视频' : filters.require_image ? '有图' : filters.require_video ? '有视频' : ''
  return [types, media, !filters.include_images && '不带附件'].filter(Boolean).join('、')
}

const zones = ['Asia/Shanghai', 'Asia/Hong_Kong', 'Asia/Taipei', 'Asia/Tokyo', 'Asia/Singapore', 'Europe/London', 'Europe/Berlin', 'America/New_York', 'America/Los_Angeles', 'Australia/Sydney', 'UTC']
const zoneNames: Record<string, string> = {
  'Asia/Shanghai': '北京', 'Asia/Hong_Kong': '香港', 'Asia/Taipei': '台北', 'Asia/Tokyo': '东京', 'Asia/Singapore': '新加坡',
  'Europe/London': '伦敦', 'Europe/Berlin': '柏林', 'America/New_York': '纽约', 'America/Los_Angeles': '洛杉矶', 'Australia/Sydney': '悉尼', UTC: '世界标准时间',
}
export const zoneName = (zone: string) => zoneNames[zone] ?? zone
/** 常用时区。当前值不在表里时排在最前。 */
export const zoneOptions = (current: string) => (zones.includes(current) ? zones : [current, ...zones])

/** 只加载 X 官方图床的图片。 */
export function safeImage(value: string | null) {
  return value?.startsWith('https://pbs.twimg.com/') ? value : null
}
