import { AnimatePresence, MotionGlobalConfig, m } from 'motion/react'
import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from 'react'
import {
  fetchChannels,
  fetchDeliveryPage,
  fetchTestDeliveries,
  fetchTestDelivery,
  prepareTestDelivery,
  sendTestDelivery,
  type DeliveryRecord,
  type RuleDraft,
  type TelegramChannel,
  type TestDeliveryResponse,
  type WorkspaceRole,
} from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { safeExternalLinkUrl } from '../lib/safeUrl'
import { useUnsavedChanges } from '../lib/unsavedChanges'
import { usePrefersReducedMotion } from '../lib/useMediaQuery'
import { Icon } from './Icon'
import { MediaPreviewGrid } from './MediaPreviewGrid'
import { StatusBadge, type StatusTone } from './StatusBadge'
import { ConfirmSheet } from './ui/AdaptiveSheet'
import { InfoPopover } from './ui/Disclosure'
import './TestSendPanel.css'

type Props = {
  timezone?: string
  workspaceId: string
  role: WorkspaceRole
  unsavedTemplate: boolean
  initialChannelId?: string
  fixedChannelId?: string
  fixedSampleDeliveryId?: string
  draftRule?: RuleDraft
  staleDraft?: boolean
  onBlockedChange?: (blocked: boolean) => void
}

type ActiveAction = 'idle' | 'prepare' | 'query' | 'send'

const labels: Record<TestDeliveryResponse['status'], string> = {
  prepared: '待确认',
  sending: '发送中',
  sent: '已发送',
  failed: '发送失败',
  uncertain: '结果待核查',
  expired: '预览已过期',
}

const mediaLabels: Record<string, string> = {
  text: '正文',
  photo: '图片',
  video: '视频',
  animation: '动图',
  album: '媒体组',
  animated_gif: '动图',
}

const APPLE_EASE = [0.22, 1, 0.36, 1] as const

const message = (reason: unknown) => (reason instanceof Error ? reason.message : '请求失败，请重试')

function getStatusTone(status: TestDeliveryResponse['status'], unknown: boolean): StatusTone {
  if (unknown || status === 'uncertain') return 'warning'
  if (status === 'sent') return 'success'
  if (status === 'failed') return 'danger'
  if (status === 'sending' || status === 'prepared') return 'info'
  return 'neutral'
}

export function TestSendPanel(props: Props) {
  return (
    <TestSendWorkspace
      key={`${props.workspaceId}:${props.role}:${props.draftRule ? 'draft' : (props.fixedChannelId ?? props.initialChannelId ?? 'all')}`}
      {...props}
    />
  )
}

function TestSendWorkspace({
  workspaceId,
  role,
  unsavedTemplate,
  initialChannelId,
  fixedChannelId,
  fixedSampleDeliveryId,
  draftRule,
  staleDraft = false,
  onBlockedChange,
  timezone = 'Asia/Shanghai',
}: Props) {
  const canManage = role === 'owner' || role === 'admin'
  const localPreview = import.meta.env.VITE_LOCAL_PREVIEW === 'true'
  const reducedMotion = usePrefersReducedMotion()
  const panelId = useId()
  const titleId = `${panelId}-title`
  const searchInputId = `${panelId}-search`

  const [channels, setChannels] = useState<TelegramChannel[]>([])
  const [posts, setPosts] = useState<DeliveryRecord[]>([])
  const [history, setHistory] = useState<TestDeliveryResponse[]>([])
  const [search, setSearch] = useState('')
  const [searching, setSearching] = useState(false)
  const [selectedSourceId, setSourceId] = useState('')
  const sourceId = fixedSampleDeliveryId ?? selectedSourceId
  const [selectedChannelId, setChannelId] = useState(fixedChannelId ?? initialChannelId ?? '')
  const channelId = fixedChannelId ?? selectedChannelId
  const inputScope = JSON.stringify([sourceId, channelId, draftRule])
  const [preparedFor, setPreparedFor] = useState<{ id: string; scope: string } | null>(null)
  const [current, setCurrent] = useState<TestDeliveryResponse | null>(null)
  const expectedMessages =
    current?.messages.reduce(
      (count, item) => count + (item.kind === 'album' ? item.media_types.length : 1),
      0,
    ) ?? 0
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [activeAction, setActiveAction] = useState<ActiveAction>('idle')
  const busy = activeAction !== 'idle'
  const [unknown, setUnknown] = useState(false)
  const [confirming, setConfirming] = useState(false)
  const [checked, setChecked] = useState(false)

  const [expiredId, setExpiredId] = useState('')
  const selectedChannel = channels.find((channel) => channel.id === channelId)
  const selectedPost = posts.find((post) => post.id === sourceId)
  const pendingResult = unknown || current?.status === 'sending' || current?.status === 'uncertain'
  const previewMatches = Boolean(
    current && preparedFor?.id === current.id && preparedFor.scope === inputScope &&
    selectedPost && current.source_delivery_id === sourceId && selectedChannel &&
    current.channel_id === channelId && !staleDraft &&
    (draftRule ? Object.entries(draftRule).every(
      ([key, value]) => current.rule_draft?.[key as keyof RuleDraft] === value,
    ) : !current.rule_draft),
  )
  const canConfirm = previewMatches && current?.status === 'prepared' && current.can_send &&
    current.id !== expiredId && !unsavedTemplate && !unknown && !loading && !searching && !busy

  useEffect(() => {
    if (current?.status !== 'prepared') return
    const remaining = Date.parse(current.expires_at) - Date.now()
    if (remaining > 2_147_483_647) return
    const timer = window.setTimeout(() => setExpiredId(current.id), Math.max(0, remaining))
    return () => window.clearTimeout(timer)
  }, [current])

  useEffect(() => {
    onBlockedChange?.(confirming || busy || unknown || current?.status === 'sending')
  }, [confirming, busy, unknown, current?.status, onBlockedChange])

  useUnsavedChanges(false, busy || current?.status === 'sending')

  const alive = useRef(true)
  const lock = useRef(false)
  const searchVersion = useRef(0)
  const confirmTrigger = useRef<HTMLButtonElement>(null)
  const wasConfirming = useRef(false)

  const closeConfirm = useCallback(() => {
    if (!lock.current) setConfirming(false)
  }, [])

  useEffect(() => {
    if (confirming) {
      wasConfirming.current = true
      return
    }
    if (!wasConfirming.current) return
    wasConfirming.current = false
    const triggerEl = confirmTrigger.current
    if (triggerEl && triggerEl.isConnected && !triggerEl.disabled) {
      triggerEl.focus({ preventScroll: true })
    }
  }, [confirming])

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  const load = useCallback(async () => {
    if (lock.current) return
    lock.current = true
    setPreparedFor(null)
    setLoading(true)
    setError('')
    try {
      const [allChannels, page, recent] = await Promise.all([
        fetchChannels(workspaceId),
        fetchDeliveryPage(
          workspaceId,
          fixedSampleDeliveryId ? { deliveryId: fixedSampleDeliveryId } : {},
        ),
        fetchTestDeliveries(workspaceId),
      ])
      if (!alive.current) return
      setChannels(
        allChannels.filter(
          (channel) =>
            channel.status === 'active' &&
            channel.bot_can_post &&
            (!fixedChannelId || channel.id === fixedChannelId),
        ),
      )
      setPosts(page.items)
      setSearch('')
      setHistory(
        fixedChannelId ? recent.filter((item) => item.channel_id === fixedChannelId) : recent,
      )
    } catch (reason) {
      if (alive.current) setError(message(reason))
    } finally {
      lock.current = false
      if (alive.current) setLoading(false)
    }
  }, [workspaceId, fixedChannelId, fixedSampleDeliveryId])

  useEffect(() => {
    let active = true
    if (canManage) {
      void Promise.resolve().then(() => {
        if (active) void load()
      })
    }
    return () => {
      active = false
    }
  }, [canManage, load])

  function remember(result: TestDeliveryResponse) {
    if (!draftRule && fixedChannelId && result.channel_id !== fixedChannelId) {
      throw new Error('测试响应目标频道不匹配，请重新查询')
    }
    if (current?.id === result.id && (
      result.channel_id !== current.channel_id || result.source_delivery_id !== current.source_delivery_id
    )) {
      throw new Error('测试记录的帖子或频道已变化，请核查频道')
    }
    setCurrent(result)
    setHistory((items) => [result, ...items.filter((item) => item.id !== result.id)].slice(0, 10))
  }

  async function searchPosts(event: FormEvent) {
    event.preventDefault()
    if (lock.current || pendingResult) return
    const version = ++searchVersion.current
    setPreparedFor(null)
    setSearching(true)
    setError('')
    try {
      const result = await fetchDeliveryPage(workspaceId, { search: search.trim() })
      if (!alive.current || version !== searchVersion.current) return
      setPosts(result.items)
      setSourceId('')
    } catch (reason) {
      if (alive.current && version === searchVersion.current) setError(message(reason))
    } finally {
      if (alive.current && version === searchVersion.current) setSearching(false)
    }
  }

  async function prepare() {
    if (
      lock.current ||
      unsavedTemplate ||
      staleDraft ||
      !canManage ||
      !selectedPost ||
      !selectedChannel ||
      searching ||
      pendingResult
    ) {
      return
    }
    lock.current = true
    setPreparedFor(null)
    setActiveAction('prepare')
    setError('')
    try {
      const result = await prepareTestDelivery(workspaceId, sourceId, channelId, draftRule)
      if (alive.current) {
        remember(result)
        setPreparedFor({ id: result.id, scope: inputScope })
        setUnknown(false)
      }
    } catch (reason) {
      if (alive.current) setError(message(reason))
    } finally {
      lock.current = false
      if (alive.current) setActiveAction('idle')
    }
  }

  async function query(id: string) {
    if (lock.current || (pendingResult && current?.id !== id)) return
    lock.current = true
    setActiveAction('query')
    setError('')
    try {
      const result = await fetchTestDelivery(workspaceId, id)
      if (alive.current) {
        remember(result)
        setUnknown(false)
      }
    } catch (reason) {
      if (alive.current) setError(message(reason))
    } finally {
      lock.current = false
      if (alive.current) setActiveAction('idle')
    }
  }

  async function send() {
    if (
      lock.current ||
      !current ||
      !checked ||
      !confirming ||
      !canManage ||
      !canConfirm ||
      Date.parse(current.expires_at) <= Date.now()
    ) {
      return
    }
    lock.current = true
    setActiveAction('send')
    setError('')
    try {
      const result = await sendTestDelivery(workspaceId, current.id)
      if (alive.current) {
        if (result.status === 'prepared') throw new Error('服务尚未确认本次操作')
        remember(result)
      }
    } catch (reason) {
      if (alive.current) {
        setUnknown(true)
        setError(`无法确认发送结果：${message(reason)}。请仅查询状态，勿重复发送。`)
      }
    } finally {
      lock.current = false
      if (alive.current) {
        setActiveAction('idle')
        setConfirming(false)
      }
    }
  }

  const skipMotion = Boolean(MotionGlobalConfig.skipAnimations)
  const safePostUrl = current ? safeExternalLinkUrl(current.post_url, ['x.com']) : null
  const safeTelegramUrl = current
    ? safeExternalLinkUrl(current.telegram_message_url, ['t.me'])
    : null
  const expired = current?.status === 'prepared' && current.id === expiredId
  const currentStatusKey = current ? (unknown ? 'unknown' : expired ? 'expired' : current.status) : ''
  const currentStatusLabel = current
    ? unknown
      ? '发送结果尚未确认'
      : labels[expired ? 'expired' : current.status]
    : ''
  const currentIsSending = Boolean(current && !unknown && current.status === 'sending')
  const currentIsSent = Boolean(current && !unknown && current.status === 'sent')
  const prepareDisabled =
    busy ||
    searching ||
    !selectedPost ||
    !selectedChannel ||
    unsavedTemplate ||
    staleDraft ||
    pendingResult

  return (
    <section className="test-send-panel" aria-labelledby={titleId}>
      <header className="test-send-header">
        <div className="test-send-heading">
          <h2 id={titleId}>{localPreview ? '模拟频道测试' : '向频道发送真实测试'}</h2>
          <span className="test-send-subtitle">
            {draftRule ? '使用当前规则草稿' : '使用已保存模板'}
          </span>
        </div>
        {canManage && !localPreview && (
          <InfoPopover label="测试发送说明" title="测试发送说明">
            <p>先准备真实预览，再单独确认发送。确认后会向目标频道发出真实消息。</p>
            <p>
              可能产生多条消息；已发消息会保留在频道，不会自动删除。搜索列表最多返回 50
              条记录，服务端保留最近 10 次测试。
            </p>
          </InfoPopover>
        )}
      </header>

      {!canManage ? (
        <p className="permission-note test-send-readonly">
          当前角色只读；仅所有者和管理员可准备和发送测试。
        </p>
      ) : (
        <>
          {error && (
            <div className="inline-error test-send-alert" role="alert">
              <Icon name="warning" size={16} color="error" />
              <span>{error}</span>
            </div>
          )}

          {loading ? (
            <p role="status" className="test-send-loading">
              <Icon name="loading" size={16} motion="spin" />
              <span>正在读取测试资料…</span>
            </p>
          ) : (
            <div className="test-send-composer">
              {!fixedSampleDeliveryId && (
                <form
                  role="search"
                  aria-label="搜索测试用历史帖子"
                  onSubmit={(event) => void searchPosts(event)}
                  className="test-send-search"
                >
                  <label className="test-send-label" htmlFor={searchInputId}>
                    搜索历史帖子
                  </label>
                  <div className="test-send-search-row">
                    <div className="test-send-search-input">
                      <Icon name="search" size={16} color="muted" />
                      <input
                        id={searchInputId}
                        type="search"
                        maxLength={200}
                        enterKeyHint="search"
                        value={search}
                        onChange={(event) => setSearch(event.target.value)}
                        placeholder="正文、来源或帖子 ID"
                      />
                    </div>
                    <button
                      className="btn secondary button test-send-icon-btn"
                      disabled={busy || searching || pendingResult}
                      type="submit"
                    >
                      <Icon
                        name={searching ? 'loading' : 'search'}
                        size={16}
                        motion={searching ? 'spin' : 'none'}
                      />
                      <span>搜索帖子</span>
                    </button>
                  </div>
                </form>
              )}

              <div className="test-send-fields">
                <label className="field management-field test-send-field">
                  <span>历史帖子</span>
                  <select
                    value={sourceId}
                    disabled={busy || searching || pendingResult || Boolean(fixedSampleDeliveryId)}
                    onChange={(event) => {
                      setPreparedFor(null)
                      setSourceId(event.target.value)
                    }}
                  >
                    <option value="">选择历史帖子</option>
                    {posts.map((post) => (
                      <option key={post.id} value={post.id}>
                        @{post.x_source_username} · {post.post_text.slice(0, 80) || post.x_post_id}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="field management-field test-send-field">
                  <span>目标频道</span>
                  <select
                    value={channelId}
                    disabled={busy || pendingResult || Boolean(fixedChannelId)}
                    onChange={(event) => {
                      setPreparedFor(null)
                      setChannelId(event.target.value)
                    }}
                  >
                    <option value="">选择可发送频道</option>
                    {channels.map((channel) => (
                      <option key={channel.id} value={channel.id}>
                        {channel.title}{channel.username ? ` · @${channel.username}` : channels.some((other) => other.id !== channel.id && other.title === channel.title) ? ` · ${channel.id.slice(0, 8)}` : ''}
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              {!error && !posts.length && <p className="form-note">没有匹配的历史帖子，请更换搜索词或等首次投递后再试。</p>}
              {!error && !channels.length && <p className="form-note">请先在本空间连接频道，并授予 Bot 发布消息权限。</p>}
              {initialChannelId && channelId !== initialChannelId && selectedChannel && (
                <p className="test-send-notice" role="status">已改为「{selectedChannel.title}」，将使用该频道的模板。</p>
              )}
              {staleDraft && (
                <p className="test-send-notice">
                  <Icon name="warning" size={16} color="warning" />
                  <span>规则草稿已变化，请重新生成预览并打开测试；旧记录仅可查询。</span>
                </p>
              )}
              {unsavedTemplate && (
                <p className="test-send-notice">
                  <Icon name="warning" size={16} color="warning" />
                  <span>模板存在未保存更改，请先保存模板，再准备测试。</span>
                </p>
              )}

              <div className="form-actions test-send-actions">
                <button
                  className="btn primary button test-send-icon-btn"
                  type="button"
                  disabled={prepareDisabled}
                  onClick={() => void prepare()}
                >
                  <Icon
                    name={activeAction === 'prepare' ? 'loading' : 'forward'}
                    size={16}
                    motion={activeAction === 'prepare' ? 'spin' : 'none'}
                  />
                  <span>{localPreview ? '准备模拟预览' : '准备真实预览'}</span>
                </button>
                <button
                  className="btn secondary button test-send-icon-btn"
                  type="button"
                  disabled={busy || searching}
                  onClick={() => void load()}
                >
                  <Icon name="refresh" size={16} motion={loading ? 'spin' : 'none'} />
                  <span>刷新测试资料</span>
                </button>
              </div>
            </div>
          )}

          <AnimatePresence initial={false}>
            {current && (
              <m.div
                key="test-send-result"
                className="test-send-result"
                aria-label={localPreview ? '模拟测试预览' : '真实测试预览'}
                role="group"
                data-status={currentStatusKey}
                initial={skipMotion ? false : reducedMotion ? { opacity: 0 } : { opacity: 0, y: 8 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0 }}
                transition={{ duration: reducedMotion ? 0.14 : 0.24, ease: APPLE_EASE }}
              >
                <div className="test-send-result-header">
                  <h3>{current.channel_title}</h3>
                  <AnimatePresence mode="popLayout" initial={false}>
                    <m.span
                      key={currentStatusKey}
                      className="test-send-status-wrap"
                      initial={skipMotion ? false : reducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.92 }}
                      animate={{ opacity: 1, scale: 1 }}
                      exit={{ opacity: 0 }}
                      transition={{ duration: reducedMotion ? 0.12 : 0.2, ease: APPLE_EASE }}
                    >
                      <StatusBadge
                        tone={getStatusTone(current.status, unknown)}
                        variant={currentIsSending ? 'dot' : 'pill'}
                        pulse={currentIsSending}
                      >
                        {currentStatusLabel}
                      </StatusBadge>
                    </m.span>
                  </AnimatePresence>
                </div>

                <p className="test-send-meta">
                  {current.template_layout === 'auto' ? '自动合并' : '正文优先'} ·{' '}
                  {current.include_images
                    ? `含 ${current.media_types.length} 项媒体`
                    : '不含媒体'}{' '}
                  · 预计 {expectedMessages} 条消息
                  {current.messages.length < expectedMessages && `，分 ${current.messages.length} 批发送`}
                </p>

                <div className="test-send-source-bar">
                  <p className="test-send-body">{current.post_text || '此帖没有正文'}</p>
                  {safePostUrl && (
                    <a
                      className="preview-link test-send-link"
                      href={safePostUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      <span>在 X 查看原帖</span>
                      <Icon name="external" size={14} />
                    </a>
                  )}
                </div>

                {(current.media?.length ?? 0) > 0 && (
                  <MediaPreviewGrid items={current.media ?? []} variant="compact" />
                )}

                <ol className="message-sequence test-send-sequence" aria-label={localPreview ? '模拟消息发送顺序' : '真实消息发送顺序'}>
                  {current.messages.map((item, index) => (
                    <m.li
                      key={`${current.id}-${index}`}
                      className="preview-message"
                      initial={skipMotion || reducedMotion ? false : { opacity: 0, y: 6 }}
                      animate={{ opacity: 1, y: 0 }}
                      transition={{
                        duration: reducedMotion ? 0.01 : 0.2,
                        delay: reducedMotion ? 0 : Math.min(index * 0.045, 0.22),
                        ease: APPLE_EASE,
                      }}
                    >
                      <div className="test-send-step-head">
                        <strong>
                          第 {index + 1} 步 · {mediaLabels[item.kind] ?? item.kind}
                        </strong>
                        {item.media_types.length > 0 && (
                          <span className="test-send-media-flow">
                            {item.media_types
                              .map((kind) => mediaLabels[kind] ?? kind)
                              .join(' · ')}
                          </span>
                        )}
                      </div>
                      {item.text && <p>{item.text}</p>}
                      {item.original_link && <span className="test-send-origin-tag">包含原帖入口</span>}
                    </m.li>
                  ))}
                </ol>

                {currentIsSent && (
                  <m.div
                    className="test-send-sent-banner"
                    initial={skipMotion ? false : reducedMotion ? { opacity: 0 } : { opacity: 0, y: 4, scale: 0.98 }}
                    animate={{ opacity: 1, y: 0, scale: 1 }}
                    transition={{ duration: reducedMotion ? 0.14 : 0.24, ease: APPLE_EASE }}
                  >
                    <span className="test-send-sent-copy">
                      <Icon name="check" size={16} color="success" motion="confirm" />
                      <span>{localPreview ? '已模拟发送至' : '测试消息已发送至'} {current.channel_title}</span>
                    </span>
                    {safeTelegramUrl && (
                      <a
                        className="preview-link test-send-link"
                        href={safeTelegramUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        <span>在 Telegram 查看消息</span>
                        <Icon name="external" size={14} />
                      </a>
                    )}
                  </m.div>
                )}

                {!currentIsSent && safeTelegramUrl && (
                  <a
                    className="preview-link test-send-link"
                    href={safeTelegramUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    <span>在 Telegram 查看消息</span>
                    <Icon name="external" size={14} />
                  </a>
                )}

                {current.status === 'prepared' && !unknown && !expired && (
                  <p className="test-send-expiry">
                    预览有效至 {formatWorkspaceDate(current.expires_at, timezone)}
                  </p>
                )}
                {current.status === 'prepared' && !unknown && (expired || !previewMatches) && (
                  <p className="test-send-notice" role="status">此预览仅供查看，请核对帖子和目标频道后重新准备。</p>
                )}

                {currentIsSent && current.error_code && !current.error_message && (
                  <p className="test-send-notice" role="status">部分媒体可能未发出，请核对频道消息。</p>
                )}

                {current.error_message && (
                  <div role="status" className="inline-error test-send-alert">
                    <Icon name="warning" size={16} color="error" />
                    <span>{current.error_message}</span>
                  </div>
                )}

                {(unknown || current.status === 'uncertain' || current.status === 'sending') && (
                  <p className="test-send-notice">
                    <Icon name="warning" size={16} color="warning" />
                    <span>请查询状态并核查频道消息，不会自动重发。</span>
                  </p>
                )}

                <div className="form-actions test-send-actions">
                  {current.can_send && !unknown && current.status === 'prepared' && (
                    <button
                      ref={confirmTrigger}
                      className="btn primary button test-send-icon-btn"
                      type="button"
                      disabled={!canConfirm}
                      onClick={() => {
                        setChecked(false)
                        setConfirming(true)
                      }}
                    >
                      <Icon name="forward" size={16} />
                      <span>确认发送测试…</span>
                    </button>
                  )}
                  <button
                    className="btn secondary button test-send-icon-btn"
                    type="button"
                    disabled={busy}
                    onClick={() => void query(current.id)}
                  >
                    <Icon
                      name="refresh"
                      size={16}
                      motion={activeAction === 'query' ? 'spin' : 'none'}
                    />
                    <span>仅查询状态</span>
                  </button>
                </div>
              </m.div>
            )}
          </AnimatePresence>

          <div className="test-send-history-section">
            <h3 className="test-send-history-title">最近测试</h3>
            {!history.length ? (
              <p className="form-note">暂无测试记录。</p>
            ) : (
              <ul className="test-send-history">
                {history.map((item) => {
                  const isActive = current?.id === item.id
                  const rowMetaId = `${panelId}-hist-${item.id}`
                  return (
                    <li key={item.id}>
                      <button
                        type="button"
                        className="test-send-history-row"
                        aria-label={`查看测试 ${item.id.slice(0, 8)}`}
                        aria-describedby={rowMetaId}
                        data-active={isActive ? 'true' : undefined}
                        disabled={busy || loading || (pendingResult && !isActive)}
                        onClick={() => void query(item.id)}
                      >
                        <span id={rowMetaId} className="test-send-history-meta">
                          <strong>{item.channel_title}</strong>
                          <small>{formatWorkspaceDate(item.created_at, timezone)}</small>
                        </span>
                        <span className="test-send-history-trail">
                          <StatusBadge
                            variant="dot"
                            tone={getStatusTone(item.status, false)}
                            pulse={item.status === 'sending'}
                          >
                            {labels[item.status]}
                          </StatusBadge>
                          <Icon name="next" size={14} className="test-send-history-chevron" />
                        </span>
                      </button>
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
        </>
      )}

      <ConfirmSheet
        open={Boolean(confirming && current)}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) closeConfirm()
        }}
        title={localPreview ? '确认模拟发送？' : current ? `向 ${current.channel_title} 发送真实消息？` : '确认发送真实消息？'}
        description={localPreview ? '本机体验不会联系 Telegram，也不会发出消息。' : `预计发送 ${expectedMessages} 条消息。频道成员可能收到通知，消息将保留，不会自动删除。媒体无法发送时可能降为正文，实际消息数可能变化。`}
        tone="danger"
        busy={busy}
        confirmLabel={busy ? '正在发送…' : localPreview ? '模拟发送' : '发送到此频道'}
        cancelLabel="取消"
        confirmDisabled={!checked || !canConfirm}
        onConfirm={send}
        className="test-send-confirm-sheet"
      >
        {selectedChannel && <p className="form-note">
          {selectedChannel.username ? `@${selectedChannel.username}` : `频道标识 ${selectedChannel.id.slice(0, 8)}`} · 每分钟限一次
        </p>}
        {expired && <p role="alert">预览已过期，请取消并重新准备。</p>}
        <label className="test-send-consent">
          <input
            type="checkbox"
            checked={checked}
            disabled={busy}
            onChange={(event) => setChecked(event.target.checked)}
          />
          <span>{localPreview ? '我已核对帖子和模拟频道。' : '我已核对帖子和目标频道，确认真实发送。'}</span>
        </label>
      </ConfirmSheet>
    </section>
  )
}
