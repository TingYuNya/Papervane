import { useDeferredValue, useEffect, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useApp, useScreen } from '../app/context'
import { useLive } from '../app/data'
import { useOverview, useRules, useSources } from '../app/queries'
import { textOf } from '../app/useTask'
import type { Delivery, DeliveryStatus } from '../lib/api'
import { clockOf, dayOf } from '../lib/format'
import { Button, Orb } from '../ui/Button'
import { Chips, SearchField, Tag } from '../ui/controls'
import { Tile } from '../ui/Icon'
import { Screen } from '../ui/Screen'
import { Empty, Load, Problem } from '../ui/states'
import { statusLook } from './shared'

const filters = ['', 'uncertain', 'failed', 'sent', 'queued', 'skipped'] as const
type Filter = (typeof filters)[number]

export function RecordsScreen() {
  const { api, workspace } = useApp()
  const { entry } = useScreen()
  const navigate = useNavigate()
  const params = new URLSearchParams(entry.search)
  const status = filters.find((item) => item === params.get('status')) ?? ''
  const source = params.get('source') ?? ''
  const channel = params.get('channel') ?? ''
  const [searching, setSearching] = useState(false)
  const [word, setWord] = useState('')
  const settled = useSettled(useDeferredValue(word.trim()))
  const query = { status, search: settled, source_id: source, channel_id: channel, limit: 30 }
  const key = `${workspace.id}/records?${JSON.stringify(query)}`
  const live = useLive(key, () => api.records(query), 20_000)
  const counts = useOverview().data?.delivery_counts

  const go = (next: { status?: string; source?: string; channel?: string }) => {
    const search = new URLSearchParams(Object.entries({ status, source, channel, ...next }).filter(([, value]) => value))
    void navigate(`/deliveries${search.size ? `?${search}` : ''}`, { replace: true })
  }
  const close = () => {
    setSearching(false)
    setWord('')
  }
  return (
    <Screen
      title="记录"
      onRefresh={live.refresh}
      action={<Orb icon={searching ? 'close' : 'search'} label={searching ? '收起搜索' : '搜索'} onClick={() => (searching ? close() : setSearching(true))} />}
      head={
        <>
          {searching && <SearchField value={word} onChange={setWord} label="搜索记录" placeholder="正文、账号或频道" />}
          <Chips
            label="按状态筛选"
            value={status}
            onChange={(next: Filter) => go({ status: next })}
            options={filters.map((value) => ({ value, label: value ? statusLook[value].label : '全部', count: value === 'uncertain' || value === 'failed' ? counts?.[value] : undefined }))}
          />
          <Scope source={source} channel={channel} onClear={() => go({ source: '', channel: '' })} />
        </>
      }
    >
      <Load live={live} rows={5}>
        {(first) => <Pages key={key} first={first.items} cursor={first.next_cursor} more={(cursor) => api.records({ ...query, cursor })} filtered={Boolean(status || settled || source || channel)} />}
      </Load>
    </Screen>
  )
}

/** 停止输入一会儿再查，少发请求。 */
function useSettled(value: string) {
  const [settled, setSettled] = useState(value)
  useEffect(() => {
    const timer = window.setTimeout(() => setSettled(value), 300)
    return () => window.clearTimeout(timer)
  }, [value])
  return settled
}

function Scope({ source, channel, onClear }: { source: string; channel: string; onClear: () => void }) {
  const sources = useSources().data
  const rules = useRules().data
  if (!source && !channel) return null
  const name = source
    ? (sources?.find((item) => item.id === source)?.display_name ?? 'X 账号')
    : (rules?.find((item) => item.channel_id === channel)?.channel_title ?? '频道')
  return (
    <button type="button" className="scope" onClick={onClear}>
      <Tag tone="peach" icon="close">
        只看 {name}
        <span className="sr">，点按取消</span>
      </Tag>
    </button>
  )
}

function Pages({ first, cursor, more, filtered }: { first: Delivery[]; cursor: string | null; more: (cursor: string) => Promise<{ items: Delivery[]; next_cursor: string | null }>; filtered: boolean }) {
  const { workspace } = useApp()
  const [older, setOlder] = useState<{ items: Delivery[]; next: string | null } | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const next = older ? older.next : cursor
  // 首页会自动更新，和已翻出的旧记录可能重叠。
  const all = [...new Map([...(older?.items ?? []), ...first].map((item) => [item.id, item])).values()].sort((a, b) => b.created_at.localeCompare(a.created_at) || b.id.localeCompare(a.id))
  if (!all.length) return <Empty title={filtered ? '没有符合的记录' : '还没有记录'} note={filtered ? undefined : '有新帖送达后，会出现在这里。'} />

  const load = async () => {
    if (!next) return
    setBusy(true)
    setError('')
    try {
      const page = await more(next)
      setOlder({ items: [...all, ...page.items], next: page.next_cursor })
    } catch (reason) {
      setError(textOf(reason))
    }
    setBusy(false)
  }
  const days = new Map<string, Delivery[]>()
  for (const item of all) {
    const day = dayOf(item.created_at, workspace.timezone)
    days.set(day, [...(days.get(day) ?? []), item])
  }
  return (
    <>
      {[...days].map(([day, items]) => (
        <section key={day} className="day">
          <h2>{day}</h2>
          <ul className="card">
            {items.map((item) => (
              <li key={item.id}>
                <RecordRow item={item} />
              </li>
            ))}
          </ul>
        </section>
      ))}
      <Problem text={error} />
      {next && (
        <Button kind="soft" busy={busy} onClick={() => void load()}>
          更早的记录
        </Button>
      )}
    </>
  )
}

export function RecordRow({ item }: { item: Delivery }) {
  const { workspace } = useApp()
  const look = statusLook[item.status satisfies DeliveryStatus]
  return (
    <Link to={`/deliveries/${item.id}`} className="record">
      <Tile icon={look.icon} tone={look.tone} round />
      <span className="record-text">
        <span className="record-top">
          <span className="record-from">
            {item.x_source_display_name} › {item.channel_title}
          </span>
          <time dateTime={item.created_at} className="num">
            {clockOf(item.created_at, workspace.timezone)}
          </time>
        </span>
        <span className="record-body">{item.post_text || (item.media_count ? `${item.media_count} 个附件` : '没有正文')}</span>
        {item.status !== 'sent' && <Tag tone={look.tone}>{look.label}</Tag>}
        {item.status === 'sent' && <span className="sr">{look.label}</span>}
      </span>
    </Link>
  )
}
