import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Avatar } from '../components/Avatar'
import { Icon } from '../components/Icon'
import { PageHeader } from '../components/PageHeader'
import { ResourceEmpty, ResourceError, ResourceLoading } from '../components/ResourceState'
import { StatusBadge, type StatusTone } from '../components/StatusBadge'
import { AdaptiveSheet } from '../components/ui/AdaptiveSheet'
import { GroupedList } from '../components/ui/GroupedList'
import { SegmentedControl, type SegmentedOption } from '../components/ui/SegmentedControl'
import {
  fetchChannelConnection,
  fetchChannels,
  type ChannelStatus,
  type TelegramChannel,
  type WorkspaceRole,
} from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { safeExternalLinkUrl } from '../lib/safeUrl'
import { ChannelDetailsPage } from './ChannelDetailsPage'
import './ChannelsPage.css'

type ChannelStatusFilter = 'all' | 'active' | 'attention' | 'disabled'

const STATUS_FILTER_OPTIONS: ReadonlyArray<SegmentedOption<ChannelStatusFilter>> = [
  { value: 'all', label: '全部' },
  { value: 'active', label: '可发布' },
  { value: 'attention', label: '待处理' },
  { value: 'disabled', label: '已停用' },
]

const statusMeta: Record<ChannelStatus, { label: string; tone: StatusTone }> = {
  pending_verification: { label: '等待绑定', tone: 'warning' },
  active: { label: '权限正常', tone: 'success' },
  permission_lost: { label: '权限已丢失', tone: 'danger' },
  disabled: { label: '已停用', tone: 'neutral' },
}

function parseStatusFilter(value: string | null): ChannelStatusFilter {
  if (value === 'active' || value === 'attention' || value === 'disabled') {
    return value
  }
  return 'all'
}

function getChannelStatusDisplay(channel: TelegramChannel): {
  label: string
  tone: StatusTone
  needsAttention: boolean
} {
  if (channel.status === 'active' && !channel.bot_can_post) {
    return { label: '无发布权限', tone: 'warning', needsAttention: true }
  }
  const base = statusMeta[channel.status]
  const needsAttention =
    channel.status !== 'disabled' && (channel.status !== 'active' || !channel.bot_can_post)
  return { ...base, needsAttention }
}

export function ChannelsPage({
  workspaceId,
  workspaceName,
  role,
  demo = false,
  notify,
  timezone = 'Asia/Shanghai',
}: {
  workspaceId: string
  workspaceName?: string
  role: WorkspaceRole
  demo?: boolean
  timezone?: string
  notify: (message: string) => void
}) {
  const [params, setParams] = useSearchParams()
  const selectedChannel = params.get('channel')
  const statusFilter = parseStatusFilter(params.get('status'))
  const canManage = role === 'owner' || role === 'admin'
  const [query, setQuery] = useState('')
  const [channels, setChannels] = useState<TelegramChannel[]>([])
  const [state, setState] = useState<'loading' | 'ready' | 'error'>('loading')
  const [error, setError] = useState('')
  const [refreshing, setRefreshing] = useState(false)
  const connectParamOpen = params.get('connect') === '1' && canManage
  const [guideOpen, setGuideOpen] = useState(false)
  const showGuide = (guideOpen || connectParamOpen) && canManage && !demo
  const [connection, setConnection] = useState<{ bot_url: string | null } | null>(null)
  const [connectionError, setConnectionError] = useState('')
  const connectButtonRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    if (!showGuide || selectedChannel) return
    let active = true
    void fetchChannelConnection(workspaceId)
      .then((value) => {
        if (active) {
          setConnection(value)
          setConnectionError('')
        }
      })
      .catch((reason) => {
        if (active) {
          setConnectionError(reason instanceof Error ? reason.message : 'Bot 入口读取失败')
        }
      })
    return () => {
      active = false
    }
  }, [selectedChannel, showGuide, workspaceId])

  const closeGuide = useCallback(() => {
    setGuideOpen(false)
    setParams(
      (current) => {
        if (!current.has('connect')) return current
        const next = new URLSearchParams(current)
        next.delete('connect')
        return next
      },
      { replace: true },
    )
  }, [setParams])

  const handleStatusFilterChange = useCallback(
    (nextStatus: ChannelStatusFilter) => {
      setParams((current) => {
        const next = new URLSearchParams(current)
        if (nextStatus === 'all') next.delete('status')
        else next.set('status', nextStatus)
        return next
      })
    },
    [setParams],
  )

  const clearFilters = useCallback(() => {
    setQuery('')
    handleStatusFilterChange('all')
  }, [handleStatusFilterChange])

  const notifyRef = useRef(notify)
  useEffect(() => {
    notifyRef.current = notify
  }, [notify])

  const load = useCallback(
    async (mode: 'manual' | 'background') => {
      if (mode === 'manual') setRefreshing(true)
      try {
        setChannels(await fetchChannels(workspaceId))
        setError('')
        setState('ready')
        if (mode === 'manual') notifyRef.current('频道状态已刷新。')
      } catch (reason) {
        const message = reason instanceof Error ? reason.message : '频道读取失败'
        if (mode === 'manual') notifyRef.current(message)
      } finally {
        if (mode === 'manual') setRefreshing(false)
      }
    },
    [workspaceId],
  )

  useEffect(() => {
    if (selectedChannel) return
    let active = true
    void fetchChannels(workspaceId)
      .then((rows) => {
        if (!active) return
        setChannels(rows)
        setError('')
        setState('ready')
      })
      .catch((reason: unknown) => {
        if (!active) return
        setError(reason instanceof Error ? reason.message : '频道读取失败')
        setState('error')
      })
    return () => {
      active = false
    }
  }, [workspaceId, selectedChannel])

  useEffect(() => {
    if (selectedChannel) return
    const refreshWhenVisible = () => {
      if (document.visibilityState === 'visible') void load('background')
    }
    const timer = window.setInterval(refreshWhenVisible, 15_000)
    window.addEventListener('focus', refreshWhenVisible)
    document.addEventListener('visibilitychange', refreshWhenVisible)
    return () => {
      window.clearInterval(timer)
      window.removeEventListener('focus', refreshWhenVisible)
      document.removeEventListener('visibilitychange', refreshWhenVisible)
    }
  }, [load, selectedChannel])

  const filtered = useMemo(() => {
    const normalizedQuery = query.trim().toLowerCase()
    return channels.filter((channel) => {
      const matchesQuery =
        !normalizedQuery ||
        `${channel.title}${channel.username ?? ''}`.toLowerCase().includes(normalizedQuery)
      const matchesStatus =
        statusFilter === 'all' ||
        (statusFilter === 'active'
          ? channel.status === 'active' && channel.bot_can_post
          : statusFilter === 'disabled'
            ? channel.status === 'disabled'
            : channel.status !== 'disabled' && (channel.status !== 'active' || !channel.bot_can_post))
      return matchesQuery && matchesStatus
    })
  }, [channels, query, statusFilter])

  const activeCount = useMemo(
    () => channels.filter((channel) => channel.status === 'active' && channel.bot_can_post).length,
    [channels],
  )

  if (selectedChannel) {
    return (
      <ChannelDetailsPage
        key={`${workspaceId}:${selectedChannel}`}
        workspaceId={workspaceId}
        channelId={selectedChannel}
        timezone={timezone}
        role={role}
      />
    )
  }

  const botUrl = safeExternalLinkUrl(connection?.bot_url, ['t.me'])
  const safeBotUrl = botUrl && /^[a-zA-Z0-9_-]{1,36}$/.test(workspaceId)
    ? `${botUrl}?start=connect_${workspaceId}` : null
  const trimmedQuery = query.trim()
  const headerDescription =
    state === 'ready' ? (
      <>
        <span>{channels.length} 个频道</span>
        <span aria-hidden="true"> · </span>
        <span>{activeCount} 个可发布</span>
      </>
    ) : (
      '连接并管理 Telegram 转发目标频道'
    )

  return (
    <>
      <div className="page-wrap channels-page">
        <Link to="/settings" className="subpage-back-link">
          <Icon name="back" size={14} />
          <span>返回设置</span>
        </Link>
        <PageHeader
          className="channels-page-header"
          title="Telegram 频道"
          description={demo ? '点击模拟频道，选择「发送测试消息」体验排版。' : headerDescription}
          actions={!demo && (
            <button
              ref={connectButtonRef}
              className="btn btn-primary channels-connect-btn"
              type="button"
              disabled={!canManage}
              title={canManage ? undefined : '当前角色无权连接频道'}
              onClick={() => setGuideOpen(true)}
            >
              <Icon name="add" size={16} />
              <span>连接频道</span>
            </button>
          )}
        />

        <section className="channels-toolbar" aria-label="筛选频道">
          <div className="channels-toolbar-search">
            <label className="search-field channels-search-field">
              <Icon name="search" size={16} />
              <span className="sr-only">搜索频道</span>
              <input
                name="search"
                type="search"
                enterKeyHint="search"
                autoComplete="off"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder="搜索频道名称或 @用户名"
              />
            </label>
            <button
              className="channels-refresh-btn"
              type="button"
              aria-label="刷新状态"
              title="刷新状态"
              disabled={refreshing}
              aria-busy={refreshing || undefined}
              onClick={() => void load('manual')}
            >
              <Icon name="refresh" motion={refreshing ? 'spin' : 'none'} size={18} />
            </button>
          </div>
          <SegmentedControl
            options={STATUS_FILTER_OPTIONS}
            value={statusFilter}
            onChange={handleStatusFilterChange}
            ariaLabel="按频道状态筛选"
            layoutId="channels-status-filter"
            className="channels-status-segmented"
          />
        </section>

        {state === 'loading' && <ResourceLoading label="正在读取频道…" />}
        {state === 'error' && <ResourceError message={error} retry={() => void load('manual')} />}
        {state === 'ready' && channels.length === 0 && (
          <ResourceEmpty
            icon="channel"
            title="还没有连接频道"
            description={demo ? '重启本机体验即可恢复模拟频道。' : canManage ? '在 Bot 私聊点「频道管理」→「绑定频道」，选择你管理的频道。' : '请联系本空间的管理员或所有者连接频道。'}
            action={
              canManage && !demo ? (
                <button className="btn btn-primary" type="button" onClick={() => setGuideOpen(true)}>
                  连接频道
                </button>
              ) : undefined
            }
          />
        )}
        {state === 'ready' && channels.length > 0 && filtered.length === 0 && (
          <ResourceEmpty
            icon="search"
            title="没有找到匹配的频道"
            description={
              trimmedQuery
                ? `没有匹配“${trimmedQuery}”的频道，尝试调整关键词或状态筛选。`
                : '当前筛选条件下没有频道。'
            }
            action={
              <button className="btn secondary" type="button" onClick={clearFilters}>
                清除筛选
              </button>
            }
          />
        )}
        {state === 'ready' && channels.length > 0 && filtered.length > 0 && (
          <section className="channels-list-section" aria-live="polite">
            <GroupedList as="ul" inset="none" className="channels-grouped-list" aria-label="频道列表">
              {filtered.map((channel) => {
                const statusInfo = getChannelStatusDisplay(channel)
                const failureCount = channel.consecutive_failures ?? 0
                const hasFailures = failureCount > 0
                const showCreateRule =
                  canManage && channel.status === 'active' && channel.bot_can_post
                const isDisabled = channel.status === 'disabled'
                const detailHref = `/channels?${new URLSearchParams({ channel: channel.id })}`

                return (
                  <li
                    key={channel.id}
                    className={`channel-row${isDisabled ? ' is-disabled' : ''}${showCreateRule ? ' has-action' : ''}`}
                  >
                    <Link
                      className="channel-row-hit"
                      to={detailHref}
                      aria-label={`查看 ${channel.title} 详情`}
                    />
                    <Avatar
                      className="channel-row-avatar"
                      size="md"
                      tone="neutral"
                      name={channel.title}
                      src={channel.avatar_url}
                    />
                    <div className="channel-row-main">
                      <div className="channel-row-head">
                        <h2 className="channel-row-title">{channel.title}</h2>
                        <StatusBadge tone={statusInfo.tone} variant="dot">
                          {statusInfo.label}
                        </StatusBadge>
                      </div>
                      <div className="channel-row-meta">
                        <span className="channel-meta-item channel-meta-handle">
                          {channel.username ? `@${channel.username}` : '私密频道'}
                        </span>
                        {channel.subscription_count != null && (
                          <>
                            <span className="channel-meta-sep" aria-hidden="true">
                              ·
                            </span>
                            <span className="channel-meta-item channel-meta-rules">
                              规则 <span>{channel.subscription_count} 条</span>
                            </span>
                          </>
                        )}
                      </div>
                      {channel.last_sent_at && (
                        <p className="channel-row-last-sent">
                          最近投递{' '}
                          <time dateTime={channel.last_sent_at}>
                            {formatWorkspaceDate(channel.last_sent_at, timezone)}
                          </time>
                        </p>
                      )}
                      {(hasFailures || statusInfo.needsAttention) && (
                        <div className="channel-row-notes">
                          {hasFailures && (
                            <span className="channel-meta-item is-warn">
                              连续失败 {failureCount} 次
                            </span>
                          )}
                          {statusInfo.needsAttention && (
                            <span className="channel-meta-item is-attention">
                              请在 Bot 中处理
                            </span>
                          )}
                        </div>
                      )}
                    </div>
                    {showCreateRule && (
                      <Link
                        className="channel-row-action"
                        to={`/rules?new=1&channel=${encodeURIComponent(channel.id)}`}
                        aria-label={`为 ${channel.title} 新建规则`}
                      >
                        <span className="channel-row-action-pill">
                          <Icon name="add" size={14} />
                          <span>新建规则</span>
                        </span>
                      </Link>
                    )}
                    <span className="channel-row-chevron" aria-hidden="true">
                      <Icon name="next" size={14} />
                    </span>
                  </li>
                )
              })}
            </GroupedList>
          </section>
        )}
      </div>

      <AdaptiveSheet
        open={showGuide}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) closeGuide()
        }}
        title="在 Telegram Bot 中完成绑定"
        description={`绑定到「${workspaceName || workspaceId}」。请核对工作空间和频道，绑定后刷新状态。`}
        size="md"
        closeLabel="关闭"
        finalFocus={connectButtonRef}
        footer={
          <div className="channel-sheet-footer">
            <button
              className="btn primary channel-sheet-primary"
              type="button"
              onClick={() => {
                closeGuide()
                void load('manual')
              }}
            >
              我已完成，刷新状态
            </button>
          </div>
        }
      >
        <div className="channel-sheet-content">
          {connectionError ? (
            <p role="alert" className="inline-error">
              {connectionError}
            </p>
          ) : safeBotUrl ? (
            <a
              className="btn soft channel-bot-cta"
              href={safeBotUrl}
              target="_blank"
              rel="noopener noreferrer"
            >
              <span>在 Telegram 中打开 Bot</span>
              <Icon name="external" size={16} />
            </a>
          ) : (
            <p className="channel-sheet-note">
              {connection
                ? '暂未配置公开 Bot 链接，请在 Telegram 中打开机器人的私聊。'
                : '正在读取 Bot 入口…'}
            </p>
          )}
          <ol className="channel-guide-steps" aria-label="绑定步骤">
            <li>
              <span className="guide-step-num" aria-hidden="true">
                1
              </span>
              <div className="guide-step-body">
                <strong>私聊 Bot，选择你管理的频道</strong>
                <p>从上方入口打开后点「开始」。也可在私聊点「频道管理」，核对空间编号后点「绑定频道」。</p>
                <code style={{ overflowWrap: 'anywhere', userSelect: 'all' }}>空间编号 {workspaceId.slice(0, 8)}</code>
              </div>
            </li>
            <li>
              <span className="guide-step-num" aria-hidden="true">
                2
              </span>
              <div className="guide-step-body">
                <strong>确认 Bot 可以发布消息</strong>
                <p>授予 Bot 管理员和发布消息权限。一个频道只能绑定到一个工作空间。</p>
              </div>
            </li>
          </ol>
        </div>
      </AdaptiveSheet>
    </>
  )
}
