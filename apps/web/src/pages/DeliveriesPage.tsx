import { useEffect, useMemo, useRef, useState, type MouseEvent } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Icon } from '../components/Icon'
import { MediaPreviewGrid } from '../components/MediaPreviewGrid'
import { ResourceEmpty, ResourceError, ResourceLoading } from '../components/ResourceState'
import { StatusBadge, type StatusTone } from '../components/StatusBadge'
import { ConfirmSheet } from '../components/ui/AdaptiveSheet'
import { Disclosure } from '../components/ui/Disclosure'
import {
  ApiError,
  fetchChannels,
  fetchDeliveryPage,
  fetchWorkspaceOverview,
  reviewDelivery,
  type DeliveryRecord,
  type DeliveryStatus,
  type TelegramChannel,
  type WorkspaceOverview,
  type WorkspaceRole,
} from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { safeExternalLinkUrl } from '../lib/safeUrl'
import { useUnsavedChanges } from '../lib/unsavedChanges'
import { useMediaQuery } from '../lib/useMediaQuery'
import './DeliveriesPage.css'

const statusMeta: Record<DeliveryStatus, { label: string; tone: StatusTone }> = {
  queued: { label: '排队中', tone: 'neutral' },
  processing: { label: '发送中', tone: 'warning' },
  sent: { label: '已发送', tone: 'success' },
  failed: { label: '失败', tone: 'danger' },
  skipped: { label: '已跳过', tone: 'neutral' },
  uncertain: { label: '待人工确认', tone: 'warning' },
}

const primaryFilters: ReadonlyArray<{ value: 'all' | 'failed' | 'uncertain'; label: string }> = [
  { value: 'all', label: '全部' },
  { value: 'failed', label: '失败' },
  { value: 'uncertain', label: '待确认' },
]

const validStatuses = new Set<DeliveryStatus>(['queued', 'processing', 'sent', 'failed', 'skipped', 'uncertain'])

type OperationalAlertBanner = {
  tone: 'danger' | 'warning'
  title: string
  to: string
  actionLabel: string
  resetsList?: boolean
}

function isValidOverview(value: unknown): value is WorkspaceOverview {
  if (!value || typeof value !== 'object') return false
  const candidate = value as Partial<WorkspaceOverview>
  return (
    typeof candidate.delivery_counts === 'object' &&
    candidate.delivery_counts !== null &&
    typeof candidate.services === 'object' &&
    candidate.services !== null
  )
}

function isValidChannelList(value: unknown): value is TelegramChannel[] {
  return (
    Array.isArray(value) &&
    value.every(
      (item) =>
        item !== null &&
        typeof item === 'object' &&
        typeof (item as Partial<TelegramChannel>).id === 'string' &&
        typeof (item as Partial<TelegramChannel>).title === 'string' &&
        typeof (item as Partial<TelegramChannel>).status === 'string',
    )
  )
}

function buildOperationalAlertBanner(
  channels: TelegramChannel[],
  overview: WorkspaceOverview | null,
  filter: 'all' | DeliveryStatus,
): OperationalAlertBanner | null {
  const permissionChannels = channels.filter(
    (channel) => channel.status === 'permission_lost' || (channel.status === 'active' && channel.bot_can_post === false),
  )
  const failingChannels = channels
    .filter(
      (channel) =>
        channel.status === 'active' && channel.bot_can_post !== false && (channel.consecutive_failures ?? 0) > 0,
    )
    .sort((a, b) => (b.consecutive_failures ?? 0) - (a.consecutive_failures ?? 0))

  const uncertainCount = overview?.delivery_counts.uncertain ?? 0
  const failedCount = overview?.delivery_counts.failed ?? 0

  const firstPermissionChannel = permissionChannels[0]
  if (firstPermissionChannel) {
    return {
      tone: 'danger',
      title:
        permissionChannels.length === 1
          ? `${firstPermissionChannel.title} 发布权限异常`
          : `${permissionChannels.length} 个频道发布权限异常`,
      to:
        permissionChannels.length === 1
          ? `/channels?channel=${encodeURIComponent(firstPermissionChannel.id)}`
          : '/channels?status=attention',
      actionLabel: '查看频道',
    }
  }

  const firstFailingChannel = failingChannels[0]
  if (firstFailingChannel) {
    const failures = firstFailingChannel.consecutive_failures ?? 1
    return {
      tone: 'danger',
      title:
        failingChannels.length === 1
          ? `${firstFailingChannel.title} 连续 ${failures} 次投递失败`
          : `${failingChannels.length} 个频道连续投递失败`,
      to:
        failingChannels.length === 1
          ? `/channels?channel=${encodeURIComponent(firstFailingChannel.id)}`
          : '/channels?status=attention',
      actionLabel: '查看频道',
    }
  }

  const collectorStatus = overview?.services.collector
  const workerStatus = overview?.services.worker
  const collectorIssue =
    collectorStatus === 'disconnected' || collectorStatus === 'stale' || collectorStatus === 'unavailable'
  const workerIssue = workerStatus === 'stale' || workerStatus === 'unavailable'

  if (collectorIssue || workerIssue) {
    return {
      tone: 'warning',
      title:
        collectorIssue && workerIssue
          ? '采集与投递服务状态异常'
          : collectorIssue
            ? 'X 采集服务状态异常'
            : 'Telegram 投递服务状态异常',
      to: '/settings#x-credential',
      actionLabel: '查看诊断',
    }
  }

  if (uncertainCount > 0 && filter !== 'uncertain') {
    return {
      tone: 'warning',
      title: `${uncertainCount} 条待人工确认`,
      to: '/deliveries?status=uncertain',
      actionLabel: '去确认',
      resetsList: true,
    }
  }

  if (failedCount > 0 && filter !== 'failed') {
    return {
      tone: 'danger',
      title: `${failedCount} 条投递失败`,
      to: '/deliveries?status=failed',
      actionLabel: '去排查',
      resetsList: true,
    }
  }

  return null
}

function postKind(delivery: DeliveryRecord) {
  if (delivery.is_repost) return '转帖'
  if (delivery.is_reply) return '回复'
  if (delivery.is_quote) return '引用帖'
  return '原帖'
}

function sourceEmblemGlyph(delivery: DeliveryRecord): string {
  const candidate = (delivery.x_source_display_name || delivery.x_source_username || '').replace(/^@+/, '').trim()
  const first = Array.from(candidate)[0]
  return first ? first.toUpperCase() : 'X'
}

function parseIsoMs(value: string): number {
  return Date.parse(/(?:Z|[+-]\d{2}:\d{2})$/i.test(value) ? value : `${value}Z`)
}

function dayKeyInTimezone(ms: number, timeZone: string): string | null {
  if (!Number.isFinite(ms)) return null
  try {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).formatToParts(new Date(ms))
    const year = parts.find((p) => p.type === 'year')?.value
    const month = parts.find((p) => p.type === 'month')?.value
    const day = parts.find((p) => p.type === 'day')?.value
    return year && month && day ? `${year}-${month}-${day}` : null
  } catch {
    return null
  }
}

function formatDayGroupLabel(
  dayKey: string,
  todayKey: string | null,
  yesterdayKey: string | null,
  currentYear: string | null,
): string {
  if (dayKey === 'unknown') return '更早记录'
  if (todayKey && dayKey === todayKey) return '今天'
  if (yesterdayKey && dayKey === yesterdayKey) return '昨天'
  const [year, month, day] = dayKey.split('-')
  if (!year || !month || !day) return dayKey
  if (currentYear && year === currentYear) return `${Number(month)} 月 ${Number(day)} 日`
  return `${year} 年 ${Number(month)} 月 ${Number(day)} 日`
}

function formatRelativeTime(value: string | null | undefined, timeZone: string): string {
  if (!value) return '—'
  const ms = parseIsoMs(value)
  if (!Number.isFinite(ms)) return '—'
  const now = Date.now()
  const diffMs = now - ms
  if (diffMs >= -60_000 && diffMs < 60_000) return '刚刚'
  if (diffMs >= 60_000 && diffMs < 3_600_000) return `${Math.floor(diffMs / 60_000)} 分钟前`
  if (diffMs >= 3_600_000 && diffMs < 86_400_000) return `${Math.floor(diffMs / 3_600_000)} 小时前`
  if (diffMs >= 86_400_000 && diffMs < 7 * 86_400_000) return `${Math.floor(diffMs / 86_400_000)} 天前`
  try {
    const todayKey = dayKeyInTimezone(now, timeZone)
    const itemKey = dayKeyInTimezone(ms, timeZone)
    if (todayKey && itemKey && todayKey === itemKey) {
      return new Intl.DateTimeFormat('zh-CN', {
        timeZone,
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      }).format(new Date(ms))
    }
    return new Intl.DateTimeFormat('zh-CN', {
      timeZone,
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(new Date(ms))
  } catch {
    return formatWorkspaceDate(value, timeZone)
  }
}

function groupDeliveriesByDay(deliveries: DeliveryRecord[], timeZone: string) {
  const now = Date.now()
  const todayKey = dayKeyInTimezone(now, timeZone)
  const yesterdayKey = dayKeyInTimezone(now - 86_400_000, timeZone)
  const currentYear = todayKey?.slice(0, 4) ?? null
  const groups: { key: string; label: string; items: DeliveryRecord[] }[] = []

  for (const delivery of deliveries) {
    const ms = parseIsoMs(delivery.created_at || delivery.x_created_at)
    const dayKey = dayKeyInTimezone(ms, timeZone) ?? 'unknown'
    const last = groups[groups.length - 1]
    if (last && last.key === dayKey) {
      last.items.push(delivery)
    } else {
      groups.push({
        key: dayKey,
        label: formatDayGroupLabel(dayKey, todayKey, yesterdayKey, currentYear),
        items: [delivery],
      })
    }
  }
  return groups
}

export function DeliveriesPage({
  workspaceId,
  role,
  notify,
  timezone = 'Asia/Shanghai',
}: {
  workspaceId: string
  role: WorkspaceRole
  timezone?: string
  notify: (message: string) => void
}) {
  const [params, setParams] = useSearchParams()
  const statusParam = params.get('status')
  const filter: 'all' | DeliveryStatus =
    statusParam && validStatuses.has(statusParam as DeliveryStatus)
      ? (statusParam as DeliveryStatus)
      : 'all'
  const isDeepLinkStatus =
    filter === 'sent' || filter === 'queued' || filter === 'processing' || filter === 'skipped'
  const channelId = params.get('channel') ?? undefined
  const sourceId = params.get('source') ?? undefined
  const deliveryId = params.get('delivery') ?? undefined
  const sentDay = params.get('sent_day') ?? undefined
  const compact = useMediaQuery('(max-width: 1039px)')
  const [showDetail, setShowDetail] = useState(Boolean(deliveryId))
  const detailRef = useRef<HTMLElement>(null)
  const selectedRowRef = useRef<HTMLButtonElement | null>(null)
  const savedFeedScrollY = useRef<number | null>(null)
  const canOperate = role === 'owner' || role === 'admin' || role === 'operator'
  const canReviewUncertain = role === 'owner' || role === 'admin'
  const [deliveries, setDeliveries] = useState<DeliveryRecord[]>([])
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [query, setQuery] = useState(params.get('search') ?? '')
  const search = params.get('search') ?? ''
  const [revision, setRevision] = useState(0)
  const [nextCursor, setNextCursor] = useState<string | null>(null)
  const [loadingMore, setLoadingMore] = useState(false)
  const [moreError, setMoreError] = useState('')
  const requestId = useRef(0)
  const morePending = useRef(false)
  const listRef = useRef<HTMLDivElement>(null)
  const pendingFocusIndex = useRef<number | null>(null)
  const [state, setState] = useState<'loading' | 'ready' | 'error'>('loading')
  const scope = JSON.stringify([workspaceId, filter, search, channelId, sourceId, deliveryId, sentDay])
  const [resultScope, setResultScope] = useState('')
  const viewState = resultScope === scope ? state : 'loading'
  const [error, setError] = useState('')
  const [reviewTarget, setReviewTarget] = useState<{
    id: string; scope: string; status: DeliveryStatus; version?: string
  } | null>(null)
  const reviewPending = useRef(false)
  const [reviewKind, setReviewKind] = useState<'confirm_sent' | 'retry'>('confirm_sent')
  const [confirmNoMessage, setConfirmNoMessage] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [alertSnapshot, setAlertSnapshot] = useState<{
    workspaceId: string
    overview: WorkspaceOverview | null
    channels: TelegramChannel[]
  }>({ workspaceId: '', overview: null, channels: [] })
  useUnsavedChanges(false, submitting)
  const notifyRef = useRef(notify)
  useEffect(() => {
    notifyRef.current = notify
  }, [notify])

  function closeReview() {
    if (submitting) return
    setReviewTarget(null)
    setConfirmNoMessage(false)
  }

  useEffect(() => {
    if (pendingFocusIndex.current === null) return
    listRef.current?.querySelectorAll<HTMLButtonElement>('.delivery-row')[pendingFocusIndex.current]?.focus()
    pendingFocusIndex.current = null
  }, [deliveries])

  function resetList() {
    closeReview()
    pendingFocusIndex.current = null
    savedFeedScrollY.current = null
    requestId.current += 1
    morePending.current = false
    setLoadingMore(false)
    setMoreError('')
    setShowDetail(false)
    setState('loading')
  }

  function reload() {
    resetList()
    setRevision((value) => value + 1)
  }

  useEffect(() => {
    const current = ++requestId.current
    void fetchDeliveryPage(workspaceId, {
      status: filter === 'all' ? undefined : filter,
      search,
      channelId,
      sourceId,
      deliveryId,
      sentDay,
    })
      .then((page) => {
        if (current !== requestId.current) return
        setReviewTarget(null)
        setConfirmNoMessage(false)
        morePending.current = false
        setLoadingMore(false)
        setMoreError('')
        setResultScope(scope)
        setDeliveries(page.items)
        setNextCursor(page.next_cursor)
        setSelectedId((selected) =>
          selected && page.items.some((item) => item.id === selected) ? selected : (page.items[0]?.id ?? null),
        )
        setError('')
        setState('ready')
      })
      .catch((reason: unknown) => {
        if (current !== requestId.current) return
        setResultScope(scope)
        setError(reason instanceof Error ? reason.message : '投递记录读取失败')
        setState('error')
      })
    return () => {
      requestId.current += 1
    }
  }, [filter, search, channelId, sourceId, deliveryId, sentDay, workspaceId, revision, scope])

  useEffect(() => {
    let cancelled = false
    void Promise.all([
      fetchWorkspaceOverview(workspaceId).catch(() => null),
      fetchChannels(workspaceId).catch(() => null),
    ]).then(([overviewRaw, channelsRaw]) => {
      if (cancelled) return
      setAlertSnapshot({
        workspaceId,
        overview: isValidOverview(overviewRaw) ? overviewRaw : null,
        channels: isValidChannelList(channelsRaw) ? channelsRaw : [],
      })
    })
    return () => {
      cancelled = true
    }
  }, [workspaceId, revision])

  async function loadMore() {
    if (!nextCursor || morePending.current) return
    const current = requestId.current
    morePending.current = true
    setLoadingMore(true)
    setMoreError('')
    try {
      const page = await fetchDeliveryPage(workspaceId, {
        status: filter === 'all' ? undefined : filter,
        search,
        cursor: nextCursor,
        channelId,
        sourceId,
        deliveryId,
        sentDay,
      })
      if (current !== requestId.current) return
      if (!page.next_cursor) pendingFocusIndex.current = deliveries.length
      setDeliveries((rows) => [...rows, ...page.items.filter((item) => !rows.some((row) => row.id === item.id))])
      setNextCursor(page.next_cursor)
    } catch (reason) {
      if (current === requestId.current) setMoreError(reason instanceof Error ? reason.message : '读取下一页失败')
    } finally {
      if (current === requestId.current) {
        morePending.current = false
        setLoadingMore(false)
      }
    }
  }

  const selected = deliveries.find((delivery) => delivery.id === selectedId) ?? deliveries[0] ?? null
  const reviewOpen = Boolean(selected && viewState === 'ready' && reviewTarget?.scope === scope &&
    reviewTarget.id === selected.id && reviewTarget.status === selected.status &&
    reviewTarget.version === selected.review_version)
  const groupedDeliveries = useMemo(() => groupDeliveriesByDay(deliveries, timezone), [deliveries, timezone])
  const alertBanner =
    alertSnapshot.workspaceId === workspaceId
      ? buildOperationalAlertBanner(alertSnapshot.channels, alertSnapshot.overview, filter)
      : null

  useEffect(() => {
    if (compact && showDetail && viewState === 'ready') {
      detailRef.current?.focus({ preventScroll: true })
      detailRef.current?.scrollIntoView({ block: 'start', behavior: 'instant' })
    }
  }, [compact, showDetail, selected?.id, viewState])

  const elapsed = selected?.sent_at ? parseIsoMs(selected.sent_at) - parseIsoMs(selected.received_at) : null
  const latency =
    elapsed !== null && Number.isFinite(elapsed) && elapsed >= 0
      ? `${(elapsed / 1000).toLocaleString('zh-CN', { maximumFractionDigits: 3 })} 秒`
      : '暂无可确认时长'

  function updateFilter(key: string, value: string) {
    if ((params.get(key) ?? '') === (value === 'all' ? '' : value)) {
      reload()
      return
    }
    resetList()
    setParams((current) => {
      const next = new URLSearchParams(current)
      if (value && value !== 'all') next.set(key, value)
      else next.delete(key)
      return next
    })
  }

  function clearScopedFilters() {
    resetList()
    setParams((current) => {
      const next = new URLSearchParams(current)
      ;['channel', 'source', 'delivery', 'sent_day'].forEach((key) => next.delete(key))
      return next
    })
  }

  function clearSearchFilter() {
    setQuery('')
    updateFilter('search', '')
  }

  function clearStatusFilter() {
    updateFilter('status', 'all')
  }

  function clearAllFilters() {
    setQuery('')
    resetList()
    setParams((current) => {
      const next = new URLSearchParams(current)
      ;['status', 'search', 'channel', 'source', 'delivery', 'sent_day'].forEach((key) => next.delete(key))
      return next
    })
  }

  function handleSelectDelivery(delivery: DeliveryRecord, target: HTMLButtonElement) {
    if (compact) {
      savedFeedScrollY.current = window.scrollY
    }
    selectedRowRef.current = target
    setSelectedId(delivery.id)
    setShowDetail(true)
  }

  function handleBackToFeed() {
    setShowDetail(false)
    const restoreY = savedFeedScrollY.current
    savedFeedScrollY.current = null
    window.requestAnimationFrame(() => {
      if (restoreY !== null && window.scrollY !== restoreY) {
        try {
          window.scrollTo({ top: restoreY, behavior: 'instant' })
        } catch {
          // Ignore non-browser environments without scrollTo support.
        }
      }
      selectedRowRef.current?.focus({ preventScroll: true })
    })
  }

  async function copyError() {
    if (!selected?.error_message) return
    try {
      await navigator.clipboard.writeText(
        `投递 ID：${selected.id}\n状态：${statusMeta[selected.status].label}\n原因：${selected.error_message}\n尝试次数：${selected.attempt_count}`,
      )
      notify('已复制排查信息，不包含帖子正文、频道名称或凭证。')
    } catch {
      notify('无法访问剪贴板，请手动选择并复制错误说明。')
    }
  }

  function openReview(action: 'confirm_sent' | 'retry') {
    if (!selected || reviewPending.current || viewState !== 'ready') return
    setReviewKind(action)
    setConfirmNoMessage(false)
    setReviewTarget({ id: selected.id, scope, status: selected.status, version: selected.review_version })
  }

  async function submitReview() {
    if (!selected || !reviewTarget || !reviewOpen || reviewPending.current ||
      (reviewKind === 'retry' ? !showRetry || !confirmNoMessage : !showConfirmSent)) return
    reviewPending.current = true
    const action = reviewKind
    const previousStatus = selected.status
    const current = requestId.current
    setSubmitting(true)
    try {
      const updated = await reviewDelivery(workspaceId, selected.id, {
        action,
        expected_review_version: reviewTarget.version,
        ...(action === 'retry' ? { confirm_original_not_sent: confirmNoMessage } : {}),
      })
      if (current !== requestId.current) return
      if (updated.id !== selected.id || updated.channel_id !== selected.channel_id) throw new Error()
      setDeliveries((rows) =>
        rows
          .map((delivery) => (delivery.id === updated.id ? updated : delivery))
          .filter((delivery) => filter === 'all' || delivery.status === filter),
      )
      if (previousStatus !== updated.status) {
        setAlertSnapshot((snapshot) => {
          if (snapshot.workspaceId !== workspaceId || !snapshot.overview) return snapshot
          const prevCount = snapshot.overview.delivery_counts[previousStatus] ?? 0
          const nextCount = snapshot.overview.delivery_counts[updated.status] ?? 0
          return {
            ...snapshot,
            overview: {
              ...snapshot.overview,
              delivery_counts: {
                ...snapshot.overview.delivery_counts,
                [previousStatus]: Math.max(0, prevCount - 1),
                [updated.status]: nextCount + 1,
              },
            },
          }
        })
      }
      setReviewTarget(null)
      setConfirmNoMessage(false)
      notifyRef.current(action === 'confirm_sent' ? '投递已标记为发送成功。' : '投递已重新排队。')
    } catch (reason) {
      if (current !== requestId.current) return
      const accessChanged = reason instanceof ApiError && [401, 403, 404].includes(reason.status)
      if (!(reason instanceof ApiError) || reason.status >= 500 || reason.status === 409 || accessChanged) {
        setReviewTarget(null)
        setConfirmNoMessage(false)
        setState('loading')
        setRevision((value) => value + 1)
        notifyRef.current(accessChanged
          ? '登录状态、权限或投递记录已变化，正在重新读取。请重新核对后再操作。'
          : '投递状态可能已变化，正在重新读取。请先核对频道，避免重复操作。')
      } else {
        notifyRef.current(reason.message)
      }
    } finally {
      reviewPending.current = false
      setSubmitting(false)
    }
  }

  const safePostUrl = selected ? safeExternalLinkUrl(selected.x_post_url, ['x.com']) : null
  const safeTelegramUrl = selected ? safeExternalLinkUrl(selected.telegram_message_url, ['t.me']) : null
  const hasScopeFilter = Boolean(channelId || sourceId || deliveryId || sentDay)
  const scopeFilterLabel = deliveryId
    ? '指定投递'
    : channelId
      ? '指定频道'
      : sourceId
        ? '指定来源'
        : `${sentDay} 发送记录`
  const showConfirmSent = Boolean(selected?.status === 'uncertain' && selected.can_confirm_sent && canReviewUncertain)
  const showRetry = Boolean(selected?.can_retry && selected.telegram_message_id == null && (
    (selected.status === 'failed' && canOperate) || (selected.status === 'uncertain' && canReviewUncertain)
  ))

  function handleAlertStripClick(event: MouseEvent<HTMLAnchorElement>) {
    if (
      !alertBanner?.resetsList ||
      event.defaultPrevented ||
      event.button !== 0 ||
      event.metaKey ||
      event.altKey ||
      event.ctrlKey ||
      event.shiftKey
    ) {
      return
    }
    setQuery('')
    resetList()
  }

  return (
    <div className="deliveries-page">
      <header className="deliveries-header">
        <div className="deliveries-title-group">
          <h1>记录</h1>
          <span className="result-count delivery-result-count" role="status">
            {viewState === 'loading' ? '正在读取…' : `${deliveries.length} 条记录`}
          </span>
        </div>

        <form
          className="delivery-toolbar delivery-search"
          role="search"
          onSubmit={(event) => {
            event.preventDefault()
            updateFilter('search', query.trim())
          }}
        >
          <div className="search-field delivery-search-field">
            <label className="delivery-search-label">
              <Icon name="search" size={16} className="delivery-search-icon" />
              <span className="sr-only">搜索投递记录</span>
              <input
                name="search"
                type="search"
                enterKeyHint="search"
                autoComplete="off"
                maxLength={200}
                value={query}
                disabled={submitting}
                onChange={(event) => setQuery(event.target.value)}
                placeholder="搜索账号、频道或正文"
              />
            </label>
            {query.length > 0 && (
              <button
                className="delivery-search-clear"
                type="button"
                aria-label="清除搜索词"
                title="清除搜索词"
                disabled={submitting}
                onClick={() => {
                  setQuery('')
                  if (search) {
                    updateFilter('search', '')
                  }
                }}
              >
                <span className="delivery-search-clear-dot" aria-hidden="true">
                  <Icon name="close" size={14} weight="bold" />
                </span>
              </button>
            )}
          </div>
        </form>

        <button
          className="delivery-refresh-btn lg-glass lg-orb lg-orb-sm"
          type="button"
          aria-label="刷新"
          title="刷新"
          disabled={viewState === 'loading' || submitting}
          onClick={reload}
        >
          <Icon name="refresh" motion={viewState === 'loading' ? 'spin' : 'none'} size={18} />
        </button>
      </header>

      {alertBanner && (
        <Link
          className="delivery-alert-strip"
          data-tone={alertBanner.tone}
          to={alertBanner.to}
          onClick={alertBanner.resetsList ? handleAlertStripClick : undefined}
        >
          <span className="delivery-alert-dot" aria-hidden="true" />
          <span className="delivery-alert-title">{alertBanner.title}</span>
          <span className="delivery-alert-action">
            <span>{alertBanner.actionLabel}</span>
            <Icon name="next" size={14} />
          </span>
        </Link>
      )}

      <div className="delivery-filter-strip">
        <div className="delivery-filter-pills" role="group" aria-label="按投递状态筛选">
          {primaryFilters.map((option) => {
            const active = filter === option.value
            return (
              <button
                key={option.value}
                type="button"
                className="delivery-filter-pill"
                aria-pressed={active}
                disabled={submitting}
                onClick={() => {
                  if (option.value !== filter) {
                    updateFilter('status', option.value)
                  }
                }}
              >
                <span>{option.label}</span>
              </button>
            )
          })}
        </div>

        {(hasScopeFilter || isDeepLinkStatus || search) && (
          <div className="delivery-active-pills">
            {hasScopeFilter && (
              <div className="filter-banner">
                <Icon name="filter" size={14} className="delivery-pill-icon" />
                <span className="delivery-pill-label">{scopeFilterLabel}</span>
                <button
                  type="button"
                  className="btn ghost delivery-pill-clear"
                  aria-label="清除定位筛选"
                  title="清除定位筛选"
                  disabled={submitting}
                  onClick={clearScopedFilters}
                >
                  <Icon name="close" size={14} />
                </button>
              </div>
            )}
            {isDeepLinkStatus && (
              <div className="delivery-status-pill">
                <Icon name="filter" size={14} className="delivery-pill-icon" />
                <span className="delivery-pill-label">状态：{statusMeta[filter].label}</span>
                <button
                  type="button"
                  className="btn ghost delivery-pill-clear"
                  aria-label="清除状态筛选"
                  title="清除状态筛选"
                  disabled={submitting}
                  onClick={clearStatusFilter}
                >
                  <Icon name="close" size={14} />
                </button>
              </div>
            )}
            {search && (
              <div className="delivery-search-pill">
                <Icon name="search" size={14} className="delivery-pill-icon" />
                <span className="delivery-pill-label">搜索：{search}</span>
                <button
                  type="button"
                  className="btn ghost delivery-pill-clear"
                  aria-label="清除搜索"
                  title="清除搜索"
                  disabled={submitting}
                  onClick={clearSearchFilter}
                >
                  <Icon name="close" size={14} />
                </button>
              </div>
            )}
          </div>
        )}
      </div>

      {viewState === 'loading' && <ResourceLoading label="正在读取投递记录…" />}
      {viewState === 'error' && <ResourceError message={error} retry={reload} />}
      {viewState === 'ready' && deliveries.length === 0 && !nextCursor && (
        <ResourceEmpty
          title={search || filter !== 'all' || hasScopeFilter ? '没有匹配的投递记录' : '还没有投递记录'}
          description={
            search || filter !== 'all' || hasScopeFilter
              ? '尝试调整搜索内容或投递状态。'
              : '启用转发规则并收到新的 X 帖子后，任务状态会出现在这里。'
          }
          action={
            search || filter !== 'all' || hasScopeFilter ? (
              <button type="button" className="btn btn-secondary" disabled={submitting} onClick={clearAllFilters}>
                清除筛选
              </button>
            ) : undefined
          }
        />
      )}

      {viewState === 'ready' && (deliveries.length > 0 || nextCursor) && (
        <section className={`delivery-layout ${compact && showDetail && selected ? 'detail-is-open' : ''}`}>
          <div ref={listRef} className="delivery-feed" role="group" aria-label="投递记录列表">
            {groupedDeliveries.map((group) => (
              <section key={group.key} className="delivery-day-group" aria-label={group.label}>
                <h2 className="delivery-day-heading">{group.label}</h2>
                <div className="delivery-day-cards">
                  {group.items.map((delivery) => {
                    const isSelected = selected?.id === delivery.id
                    const isAlertStatus = delivery.status === 'failed' || delivery.status === 'uncertain'
                    const showDot = delivery.status !== 'sent'
                    const dotTone =
                      delivery.status === 'failed'
                        ? 'danger'
                        : delivery.status === 'uncertain'
                          ? 'warning'
                          : 'neutral'
                    return (
                      <button
                        className={`delivery-row ${isSelected ? 'selected' : ''}`}
                        type="button"
                        aria-pressed={!compact ? isSelected : undefined}
                        key={delivery.id}
                        onClick={(event) => handleSelectDelivery(delivery, event.currentTarget)}
                      >
                        <div className="delivery-row-top">
                          <div className="delivery-row-lead">
                            {showDot && (
                              <span
                                className={
                                  delivery.status === 'processing'
                                    ? 'delivery-status-dot is-pulse'
                                    : 'delivery-status-dot'
                                }
                                data-tone={dotTone}
                                aria-hidden="true"
                              />
                            )}
                            <strong className="delivery-row-handle">@{delivery.x_source_username}</strong>
                            {!isAlertStatus && (
                              <span className="sr-only"> {statusMeta[delivery.status].label}</span>
                            )}
                            <span className="delivery-row-target">
                              <Icon name="forward" size={14} className="delivery-route-arrow" />
                              <span className="delivery-route-channel">{delivery.channel_title}</span>
                            </span>
                          </div>
                          <div className="delivery-row-meta">
                            <time
                              dateTime={delivery.x_created_at}
                              title={formatWorkspaceDate(delivery.x_created_at, timezone)}
                            >
                              {formatRelativeTime(delivery.x_created_at, timezone)}
                            </time>
                            <Icon name="next" size={14} className="delivery-row-chevron" />
                          </div>
                        </div>
                        <p className="delivery-excerpt">{delivery.post_text || '媒体帖子'}</p>
                        {isAlertStatus && (
                          <div className="delivery-row-issue">
                            <span className="delivery-row-status-tag">
                              {statusMeta[delivery.status].label}
                            </span>
                            {delivery.error_message && (
                              <span className="delivery-row-error">{delivery.error_message}</span>
                            )}
                          </div>
                        )}
                      </button>
                    )
                  })}
                </div>
              </section>
            ))}

            <div className="delivery-pagination" role="group" aria-label="历史记录分页">
              {moreError && (
                <p role="alert" className="inline-error">
                  {moreError}
                </p>
              )}
              {nextCursor ? (
                <button
                  className="btn btn-secondary delivery-load-more"
                  type="button"
                  disabled={loadingMore || submitting}
                  onClick={() => void loadMore()}
                >
                  {loadingMore ? '正在加载…' : moreError ? '重试加载更多' : '加载更早记录'}
                </button>
              ) : (
                <p className="form-note">已显示全部匹配记录</p>
              )}
            </div>
          </div>

          {selected && (
            <aside ref={detailRef} className="delivery-detail" aria-label="投递详情" tabIndex={-1}>
              <div className="detail-back-bar">
                <button className="detail-back lg-glass lg-pill" type="button" onClick={handleBackToFeed}>
                  <Icon name="back" size={14} weight="bold" />
                  <span>返回投递列表</span>
                </button>
              </div>

              <div key={selected.id} className="delivery-detail-body">
                <div className="delivery-detail-head">
                  <div className="delivery-detail-identity">
                    <span className="delivery-detail-emblem" aria-hidden="true">
                      {sourceEmblemGlyph(selected)}
                    </span>
                    <div className="delivery-detail-titles">
                      <h2>
                        <span>@{selected.x_source_username}</span>
                        <Icon name="forward" size={14} className="delivery-head-arrow" />
                        <span>{selected.channel_title}</span>
                      </h2>
                      <span className="delivery-detail-sub">
                        {postKind(selected)} · {formatWorkspaceDate(selected.x_created_at, timezone)}
                      </span>
                    </div>
                  </div>
                  <StatusBadge
                    variant="dot"
                    tone={statusMeta[selected.status].tone}
                    pulse={selected.status === 'processing'}
                    className="delivery-detail-status"
                  >
                    {statusMeta[selected.status].label}
                  </StatusBadge>
                </div>

                {selected.error_message && (
                  <div
                    className={`delivery-error ${selected.status === 'uncertain' || selected.status === 'sent' ? 'warning' : ''}`}
                    data-tone={selected.status === 'uncertain' || selected.status === 'sent' ? 'warning' : 'danger'}
                  >
                    <span className="delivery-error-dot" aria-hidden="true" />
                    <div className="delivery-error-copy">
                      <strong>{selected.error_message}</strong>
                      {selected.last_error_code && <code>{selected.last_error_code}</code>}
                    </div>
                  </div>
                )}

                <dl className="delivery-key-facts">
                  <div className="delivery-fact-tile">
                    <dt>状态</dt>
                    <dd>{statusMeta[selected.status].label}</dd>
                  </div>
                  <div className="delivery-fact-tile">
                    <dt>目标频道</dt>
                    <dd>{selected.channel_title}</dd>
                  </div>
                  <div className="delivery-fact-tile">
                    <dt>实际发送完成</dt>
                    <dd>{selected.sent_at ? formatWorkspaceDate(selected.sent_at, timezone) : '暂无可确认时间'}</dd>
                  </div>
                  <div className="delivery-fact-tile">
                    <dt>发送耗时</dt>
                    <dd>{latency}</dd>
                  </div>
                </dl>

                <div className="delivery-preview-section">
                  <p className="post-preview">{selected.post_text || '媒体帖子'}</p>
                  <MediaPreviewGrid items={selected.media ?? []} label="帖子媒体预览" />
                  {selected.media?.length && !selected.include_images ? (
                    <p className="media-preview-note">
                      原帖包含 {selected.media.length} 项媒体，但这条规则设置为仅发送文字。
                    </p>
                  ) : null}
                </div>

                {(safePostUrl || safeTelegramUrl || selected.error_message) && (
                  <div className="delivery-links">
                    {safePostUrl && (
                      <a className="btn delivery-link-btn" href={safePostUrl} target="_blank" rel="noopener noreferrer">
                        <span>查看 X 原帖</span>
                        <Icon name="external" size={14} />
                      </a>
                    )}
                    {safeTelegramUrl && (
                      <a
                        className="btn delivery-link-btn"
                        href={safeTelegramUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        <span>查看 Telegram 消息</span>
                        <Icon name="external" size={14} />
                      </a>
                    )}
                    {selected.error_message && (
                      <button
                        className="btn btn-ghost delivery-copy-btn"
                        type="button"
                        onClick={() => void copyError()}
                      >
                        <Icon name="copy" size={14} />
                        <span>复制排查信息</span>
                      </button>
                    )}
                  </div>
                )}

                {(showConfirmSent || showRetry) && (
                  <div className="delivery-actions">
                    {showConfirmSent && (
                      <button
                        className="btn delivery-action-secondary"
                        type="button"
                        onClick={() => openReview('confirm_sent')}
                      >
                        <Icon name="success" size={16} />
                        <span>确认已发送</span>
                      </button>
                    )}
                    {showRetry && (
                      <button
                        className="btn btn-primary delivery-action-primary"
                        type="button"
                        onClick={() => openReview('retry')}
                      >
                        <Icon name="retry" size={16} />
                        <span>确认未发送并重试</span>
                      </button>
                    )}
                  </div>
                )}

                <div className="delivery-tech-section">
                  <Disclosure
                    summary="技术详情"
                    className="delivery-tech-disclosure"
                    summaryClassName="delivery-tech-summary"
                    contentClassName="delivery-tech-content"
                  >
                    <dl className="delivery-facts">
                      <div>
                        <dt>投递 ID</dt>
                        <dd className="delivery-fact-code">{selected.id}</dd>
                      </div>
                      <div>
                        <dt>X Post ID</dt>
                        <dd className="delivery-fact-code">{selected.x_post_id}</dd>
                      </div>
                      <div>
                        <dt>帖子类型</dt>
                        <dd>{postKind(selected)}</dd>
                      </div>
                      <div>
                        <dt>X 发布时间</dt>
                        <dd>{formatWorkspaceDate(selected.x_created_at, timezone)}</dd>
                      </div>
                      <div>
                        <dt>首次接收入库</dt>
                        <dd>{formatWorkspaceDate(selected.received_at, timezone)}</dd>
                      </div>
                      <div>
                        <dt>任务创建</dt>
                        <dd>{formatWorkspaceDate(selected.created_at, timezone)}</dd>
                      </div>
                      <div>
                        <dt>最近入队</dt>
                        <dd>{formatWorkspaceDate(selected.enqueued_at, timezone)}</dd>
                      </div>
                      <div>
                        <dt>最后更新</dt>
                        <dd>{formatWorkspaceDate(selected.updated_at, timezone)}</dd>
                      </div>
                      <div>
                        <dt>尝试次数</dt>
                        <dd>{selected.attempt_count}</dd>
                      </div>
                      <div>
                        <dt>Telegram Message ID</dt>
                        <dd className="delivery-fact-code">
                          {selected.telegram_message_id ?? selected.previous_telegram_message_id ?? '—'}
                        </dd>
                      </div>
                    </dl>
                    <p className="form-note delivery-latency-note">
                      耗时从首次本地入库算到实际发送完成，包含排队与重试等待；不包含 X 发布到本地接收的时间。旧记录或人工确认记录可能没有实际发送时间。
                    </p>
                  </Disclosure>
                </div>
              </div>
            </aside>
          )}
        </section>
      )}

      {selected && (
        <ConfirmSheet
          open={reviewOpen}
          onOpenChange={(nextOpen) => {
            if (!nextOpen) closeReview()
          }}
          title={reviewKind === 'confirm_sent' ? '确认消息已经发送？' : '确认原消息没有发送？'}
          description={
            reviewKind === 'confirm_sent'
              ? '请先在 Telegram 频道中确认消息确实存在。此操作只更新记录状态，不会再次调用 Telegram。'
              : '重新排队可能造成重复消息。只有在你已经检查频道并确认原消息不存在时才能继续。'
          }
          confirmLabel={submitting ? '正在处理…' : reviewKind === 'confirm_sent' ? '标记为已发送' : '重新排队'}
          cancelLabel="取消"
          tone="primary"
          busy={submitting}
          confirmDisabled={reviewKind === 'retry' && !confirmNoMessage}
          onConfirm={submitReview}
        >
          <p className="form-note">{selected.channel_title} · @{selected.x_source_username} · 帖子 {selected.x_post_id}</p>
          {reviewKind === 'retry' && (
            <label className="delivery-review-check">
              <input
                name="confirmNoMessage"
                type="checkbox"
                checked={confirmNoMessage}
                disabled={submitting}
                onChange={(event) => setConfirmNoMessage(event.target.checked)}
              />
              <span>我已确认原消息没有发送</span>
            </label>
          )}
        </ConfirmSheet>
      )}
    </div>
  )
}
