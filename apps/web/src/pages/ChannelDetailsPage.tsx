import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import { Avatar } from '../components/Avatar'
import { Icon } from '../components/Icon'
import { ResourceError, ResourceLoading } from '../components/ResourceState'
import { StatusBadge } from '../components/StatusBadge'
import { TestSendPanel } from '../components/TestSendPanel'
import { AdaptiveSheet, ConfirmSheet } from '../components/ui/AdaptiveSheet'
import { InfoPopover } from '../components/ui/Disclosure'
import { GroupedBlock, GroupedList, GroupedRow, GroupedSection } from '../components/ui/GroupedList'
import {
  ApiError,
  disconnectChannel,
  fetchChannelDetails,
  saveChannelSettings,
  type ChannelSettingsPatch,
  type WorkspaceRole,
} from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { useUnsavedChanges } from '../lib/unsavedChanges'
import { useResource } from '../lib/useResource'
import './ChannelDetailsPage.css'

const channelLabels = {
  pending_verification: '等待绑定',
  active: '权限正常',
  permission_lost: '权限已丢失',
  disabled: '已停用',
} as const

const deliveryLabels = {
  queued: '排队中',
  processing: '发送中',
  sent: '已发送',
  failed: '发送失败',
  skipped: '已跳过',
  uncertain: '结果待核对',
} as const

const TIMEZONE_PRESETS: readonly { value: string; label: string; offset?: string }[] = [
  { value: 'Asia/Shanghai', label: '北京', offset: 'UTC+8' },
  { value: 'Asia/Tokyo', label: '东京', offset: 'UTC+9' },
  { value: 'America/New_York', label: '纽约', offset: 'UTC−5' },
  { value: 'UTC', label: 'UTC' },
]

const COMMON_TIMEZONES = [
  'Asia/Shanghai',
  'Asia/Hong_Kong',
  'Asia/Taipei',
  'Asia/Singapore',
  'Asia/Tokyo',
  'Europe/London',
  'America/New_York',
  'America/Los_Angeles',
  'UTC',
] as const

export function ChannelDetailsPage({
  workspaceId,
  channelId,
  timezone,
  role,
}: {
  workspaceId: string
  channelId: string
  timezone: string
  role: WorkspaceRole
}) {
  const timezoneListId = useId()
  const load = useCallback(() => fetchChannelDetails(workspaceId, channelId), [workspaceId, channelId])
  const { data, setData, loading, error, reload } = useResource(load)
  const [draft, setDraft] = useState<ChannelSettingsPatch | null>(null)
  const [busy, setBusy] = useState(false)
  const [mutationError, setMutationError] = useState('')
  const [notice, setNotice] = useState('')
  const [needsRead, setNeedsRead] = useState(false)
  const [denied, setDenied] = useState(false)
  const [confirming, setConfirming] = useState(false)
  const [checked, setChecked] = useState(false)
  const [showTest, setShowTest] = useState(false)
  const [testSendBlocked, setTestSendBlocked] = useState(false)

  const values = draft ?? data?.channel
  const changed = Boolean(
    data &&
      draft &&
      (draft.timezone !== data.channel.timezone ||
        draft.template_layout !== data.channel.template_layout ||
        JSON.stringify(draft.alert_recipient_user_ids) !== JSON.stringify(data.channel.alert_recipient_user_ids)),
  )

  const pending = useRef(false)
  const alive = useRef(true)
  const { confirmDiscard, markSaved } = useUnsavedChanges(changed, busy)
  const refreshButton = useRef<HTMLButtonElement>(null)
  const testTriggerRef = useRef<HTMLElement>(null)
  const focusRefresh = useRef(false)

  useEffect(() => {
    if (focusRefresh.current && !loading && !confirming && !busy) {
      focusRefresh.current = false
      refreshButton.current?.focus()
    }
  }, [loading, confirming, busy])

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  const handleConfirmOpenChange = useCallback((nextOpen: boolean) => {
    if (!nextOpen && !pending.current) {
      setConfirming(false)
    }
  }, [])

  const handleTestSheetOpenChange = useCallback(
    (nextOpen: boolean) => {
      if (!nextOpen && !testSendBlocked) {
        setShowTest(false)
        setTestSendBlocked(false)
      }
    },
    [testSendBlocked],
  )

  const canManage = Boolean(data?.can_manage && ['owner', 'admin'].includes(role) && !denied)
  const blocked = busy || needsRead || !canManage

  function edit(patch: Partial<ChannelSettingsPatch>) {
    if (!values) return
    setDraft({
      timezone: values.timezone,
      template_layout: values.template_layout,
      alert_recipient_user_ids: values.alert_recipient_user_ids,
      ...patch,
    })
  }

  function refresh() {
    if (pending.current || !confirmDiscard()) return
    setDraft(null)
    setMutationError('')
    setNeedsRead(false)
    setDenied(false)
    setShowTest(false)
    setTestSendBlocked(false)
    reload()
  }

  async function save(event: FormEvent) {
    event.preventDefault()
    if (!values || !changed || blocked || pending.current) return
    pending.current = true
    setBusy(true)
    setMutationError('')
    setNotice('')
    try {
      const channel = await saveChannelSettings(workspaceId, channelId, {
        timezone: values.timezone.trim(),
        template_layout: values.template_layout,
        alert_recipient_user_ids: values.alert_recipient_user_ids,
      })
      if (alive.current) {
        setData((current) => (current ? { ...current, channel } : current))
        setDraft(null)
        markSaved()
        setNotice('频道设置已保存。')
      }
    } catch (reason) {
      if (!alive.current) return
      if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) setDenied(true)
      const uncertain = !(reason instanceof ApiError) || reason.status >= 500
      if (uncertain) setNeedsRead(true)
      setMutationError(
        uncertain ? '保存结果未确定，请刷新详情核对后再操作。' : reason instanceof Error ? reason.message : '设置保存失败',
      )
    } finally {
      pending.current = false
      if (alive.current) setBusy(false)
    }
  }

  async function disconnect() {
    if (!checked || blocked || pending.current) return
    pending.current = true
    setBusy(true)
    setMutationError('')
    setNotice('')
    try {
      const result = await disconnectChannel(workspaceId, channelId)
      if (alive.current) {
        focusRefresh.current = true
        markSaved()
        setDraft(null)
        setConfirming(false)
        setShowTest(false)
        setTestSendBlocked(false)
        setNotice(`已解除连接，暂停 ${result.paused_subscriptions} 条规则，跳过 ${result.skipped_deliveries} 条待发送任务。`)
        reload()
      }
    } catch (reason) {
      if (!alive.current) return
      if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) setDenied(true)
      setNeedsRead(true)
      setMutationError('解除结果尚未确认，请关闭确认框并刷新详情核对后再操作。')
    } finally {
      pending.current = false
      if (alive.current) setBusy(false)
    }
  }

  const pageTitle = !error && !loading ? data?.channel.title ?? '频道详情' : '频道详情'
  const showReconnectGuide = Boolean(data && (data.channel.status !== 'active' || !data.channel.bot_can_post))
  const channelStatusTone =
    data?.channel.status === 'active'
      ? data.channel.bot_can_post
        ? 'success'
        : 'warning'
      : data?.channel.status === 'permission_lost'
        ? 'danger'
        : 'neutral'
  const channelStatusLabel =
    data?.channel.status === 'active' && !data.channel.bot_can_post
      ? '不可发布'
      : data
        ? channelLabels[data.channel.status]
        : ''
  const channelStatusVariant = 'dot' as const
  const trimmedTimezone = values?.timezone.trim() ?? ''
  const canTestSend = Boolean(
    !loading &&
      !error &&
      data &&
      canManage &&
      data.channel.status === 'active' &&
      data.channel.bot_can_post,
  )

  return (
    <div className="page-wrap channel-details-page">
      <nav className="channel-detail-nav" aria-label="频道导航">
        <Link className="channel-back-link" to="/channels">
          <Icon name="back" size={14} />
          <span>返回频道列表</span>
        </Link>
      </nav>

      <header className="channel-detail-hero">
        {!loading && !error && data && (
          <Avatar size="lg" tone="channel" name={data.channel.title} src={data.channel.avatar_url} />
        )}
        <div className="channel-detail-hero-copy">
          <h1>{pageTitle}</h1>
          {!loading && !error && data && (
            <div className="channel-detail-meta">
              <span className="channel-detail-handle">
                {data.channel.username ? `@${data.channel.username}` : '私密频道'}
              </span>
              <span className="channel-meta-sep" aria-hidden="true">
                ·
              </span>
              <StatusBadge tone={channelStatusTone} variant={channelStatusVariant}>
                {channelStatusLabel}
              </StatusBadge>
            </div>
          )}
        </div>
        <button
          ref={refreshButton}
          className="channel-refresh-btn"
          type="button"
          aria-label="刷新频道详情"
          title="刷新频道详情"
          disabled={busy || loading}
          onClick={refresh}
        >
          <Icon name="refresh" size={16} motion={loading ? 'spin' : 'none'} />
          <span className="channel-refresh-label">刷新</span>
        </button>
      </header>

      {notice && (
        <div role="status" className="channel-notice">
          <span className="channel-notice-icon" aria-hidden="true">
            <Icon name="success" size={18} />
          </span>
          <span className="channel-notice-text">{notice}</span>
          <button
            type="button"
            className="channel-notice-dismiss"
            aria-label="关闭提示"
            onClick={() => setNotice('')}
          >
            <Icon name="close" size={14} />
          </button>
        </div>
      )}

      {loading && <ResourceLoading label="正在读取频道详情…" />}
      {!loading && error && <ResourceError message={error} retry={refresh} />}

      {!loading && !error && data && values && (
        <div className="channel-sections">
          {showReconnectGuide && (
            <GroupedSection title="恢复频道连接" className="channel-reconnect-section">
              <GroupedList>
                <GroupedBlock className="channel-reconnect-block">
                  <span
                    className="channel-reconnect-icon"
                    data-tone={data.channel.status === 'permission_lost' ? 'danger' : 'warning'}
                    aria-hidden="true"
                  >
                    <Icon name={data.channel.status === 'permission_lost' ? 'warning' : 'bot'} size={20} />
                  </span>
                  <div className="channel-reconnect-copy">
                    <p>
                      在 Bot 私聊点「频道管理」→「绑定频道」，选择此频道并重新验证你和 Bot 的管理员权限。
                    </p>
                    <p className="channel-reconnect-note">重新连接后规则仍保持暂停，请核对后手动恢复。</p>
                  </div>
                </GroupedBlock>
              </GroupedList>
            </GroupedSection>
          )}

          <div className="channel-grid">
            <div className="channel-col-summary">
              <GroupedSection
                title="当前状态"
                action={
                  <InfoPopover label="状态统计口径说明" title="统计口径">
                    <p>连续失败从最近已结束结果倒数，发送成功或结果不确定会打断，排队和跳过不计入。</p>
                    <p>旧投递记录不会以任务更新时间代替成功发送时间；当前连接状态以顶部标记为准。</p>
                  </InfoPopover>
                }
                footer="旧投递记录可能没有成功发送时间，不能用任务更新时间代替。"
              >
                <GroupedList inset="default" aria-label="频道当前状态">
                  <dl className="channel-kv-list">
                    <div className="channel-kv-row">
                      <dt>转发规则</dt>
                      <dd>
                        {data.active_subscription_count} 条启用 / 共 {data.subscription_count} 条
                      </dd>
                    </div>
                    <div className="channel-kv-row">
                      <dt>连续失败</dt>
                      <dd className={(data.consecutive_failures ?? 0) > 0 ? 'channel-stat-warn' : undefined}>
                        {data.consecutive_failures ?? '尚未读取'}
                      </dd>
                    </div>
                    <div className="channel-kv-row">
                      <dt>最后成功发送</dt>
                      <dd>{data.last_sent_at ? formatWorkspaceDate(data.last_sent_at, timezone) : '暂无可确认的发送时间'}</dd>
                    </div>
                    <div className="channel-kv-row">
                      <dt>频道时区</dt>
                      <dd>{data.channel.timezone}</dd>
                    </div>
                    <div className="channel-kv-row">
                      <dt>上次权限检查</dt>
                      <dd>{formatWorkspaceDate(data.channel.last_permission_checked_at, timezone)}</dd>
                    </div>
                    {data.channel.disconnected_at && (
                      <div className="channel-kv-row">
                        <dt>最近解除时间（历史）</dt>
                        <dd>{formatWorkspaceDate(data.channel.disconnected_at, timezone)}</dd>
                      </div>
                    )}
                  </dl>
                  <GroupedRow
                    to={`/rules?${new URLSearchParams({ channel: channelId })}`}
                    icon="rules"
                    iconTone="accent"
                    title="查看此频道规则"
                    disclosure
                  />
                </GroupedList>
              </GroupedSection>

              <GroupedSection
                title="最近投递"
                action={
                  <InfoPopover label="最近投递说明" title="最近投递">
                    <p>展示最近 5 条任务。发送中或结果不确定的任务需要继续核对。</p>
                  </InfoPopover>
                }
              >
                <GroupedList inset="default">
                  {data.recent_deliveries.length === 0 ? (
                    <GroupedBlock>
                      <p className="channel-empty-note">暂无投递记录。</p>
                    </GroupedBlock>
                  ) : (
                    <ol className="channel-recent-list">
                      {data.recent_deliveries.map((row) => (
                        <li key={row.id} className="channel-recent-item">
                          <Link
                            className="channel-recent-link"
                            to={`/deliveries?${new URLSearchParams({ delivery: row.id })}`}
                          >
                            <div className="channel-recent-content">
                              <div className="channel-recent-head">
                                <strong>@{row.x_source_username}</strong>
                                <StatusBadge
                                  tone={
                                    row.status === 'failed'
                                      ? 'danger'
                                      : row.status === 'uncertain'
                                        ? 'warning'
                                        : row.status === 'sent'
                                          ? 'success'
                                          : 'neutral'
                                  }
                                  variant="dot"
                                >
                                  {deliveryLabels[row.status]}
                                </StatusBadge>
                              </div>
                              <p className="channel-recent-body">
                                {row.post_text.slice(0, 180)}
                                {row.post_text.length > 180 && '…'}
                              </p>
                              <small className="channel-recent-time">
                                {row.sent_at ? formatWorkspaceDate(row.sent_at, timezone) : '暂无可确认时间'}
                              </small>
                            </div>
                            <span className="channel-recent-chevron" aria-hidden="true">
                              <Icon name="next" size={14} />
                            </span>
                          </Link>
                        </li>
                      ))}
                    </ol>
                  )}
                  <GroupedRow
                    to={`/deliveries?${new URLSearchParams({ channel: channelId })}`}
                    icon="deliveries"
                    iconTone="accent"
                    title="查看此频道投递记录"
                    disclosure
                  />
                </GroupedList>
              </GroupedSection>
            </div>

            <div className="channel-col-settings">
              <GroupedSection
                title="频道设置"
                action={
                  <InfoPopover label="频道设置说明" title="频道设置说明">
                    <p>频道时区采用 IANA 格式（如 Asia/Shanghai），仅用于界面时间展示，不会将时间加入 Telegram 正文。</p>
                    <p>告警接收人需同时具备空间与频道管理权限且符合通知条件；平台所有者名单中的全局通知不受此设置影响。</p>
                  </InfoPopover>
                }
              >
                <form className="channel-settings-form" onSubmit={save}>
                  <GroupedList inset="default">
                    {!canManage && (
                      <GroupedBlock className="channel-permission-block">
                        <p className="permission-note">修改需要同时具备工作空间所有者或管理员角色，以及已验证的频道管理员身份。</p>
                      </GroupedBlock>
                    )}

                    <GroupedBlock className="channel-setting-block">
                      <label className="field management-field channel-field">
                        <span>频道时区</span>
                        <input
                          required
                          maxLength={64}
                          autoComplete="off"
                          autoCapitalize="none"
                          autoCorrect="off"
                          spellCheck={false}
                          placeholder="Asia/Shanghai"
                          list={timezoneListId}
                          value={values.timezone}
                          disabled={blocked}
                          onChange={(event) => edit({ timezone: event.target.value })}
                        />
                        <datalist id={timezoneListId}>
                          {COMMON_TIMEZONES.map((zone) => (
                            <option key={zone} value={zone} />
                          ))}
                        </datalist>
                      </label>
                      {canManage && (
                        <div className="chips channel-tz-chips" role="group" aria-label="常用时区快选">
                          {TIMEZONE_PRESETS.map((preset) => (
                            <button
                              key={preset.value}
                              type="button"
                              className="chip channel-tz-chip"
                              aria-pressed={trimmedTimezone === preset.value}
                              disabled={blocked}
                              onClick={() => edit({ timezone: preset.value })}
                            >
                              {preset.label}
                              {preset.offset && <small>{preset.offset}</small>}
                            </button>
                          ))}
                        </div>
                      )}
                    </GroupedBlock>

                    <GroupedBlock className="channel-setting-block">
                      <label className="field management-field channel-field">
                        <span>频道消息模板</span>
                        <select
                          value={values.template_layout ?? 'inherit'}
                          disabled={blocked}
                          onChange={(event) =>
                            edit({
                              template_layout:
                                event.target.value === 'inherit' ? null : (event.target.value as 'auto' | 'text_first'),
                            })
                          }
                        >
                          <option value="inherit">继承工作空间模板</option>
                          <option value="auto">覆盖：自动布局</option>
                          <option value="text_first">覆盖：正文优先</option>
                        </select>
                      </label>
                    </GroupedBlock>

                    <GroupedBlock className="channel-setting-block">
                      <label className="field management-field channel-field">
                        <span>频道告警接收人</span>
                        <select
                          disabled={blocked}
                          value={
                            values.alert_recipient_user_ids === null
                              ? 'all'
                              : values.alert_recipient_user_ids.length === 0
                                ? 'none'
                                : 'selected'
                          }
                          onChange={(event) =>
                            edit({
                              alert_recipient_user_ids:
                                event.target.value === 'all'
                                  ? null
                                  : event.target.value === 'none'
                                    ? []
                                    : data.alert_recipient_options.map((option) => option.user_id),
                            })
                          }
                        >
                          <option value="all">全部当前合格频道管理员</option>
                          <option value="none">不向频道管理员发送告警</option>
                          <option value="selected" disabled={data.alert_recipient_options.length === 0}>
                            指定当前合格管理员
                          </option>
                        </select>
                      </label>

                      {canManage && values.alert_recipient_user_ids !== null && values.alert_recipient_user_ids.length > 0 && (
                        <fieldset className="channel-recipients">
                          <legend>选择接收人</legend>
                          {data.alert_recipient_options.map((option) => (
                            <label key={option.user_id}>
                              <input
                                type="checkbox"
                                checked={values.alert_recipient_user_ids?.includes(option.user_id) ?? false}
                                disabled={blocked}
                                onChange={(event) =>
                                  edit({
                                    alert_recipient_user_ids: event.target.checked
                                      ? [...(values.alert_recipient_user_ids ?? []), option.user_id]
                                      : values.alert_recipient_user_ids?.filter((id) => id !== option.user_id) ?? [],
                                  })
                                }
                              />
                              <span>
                                {option.first_name}
                                {option.username && ` · @${option.username}`}
                              </span>
                            </label>
                          ))}
                          {values.alert_recipient_user_ids.some(
                            (id) => !data.alert_recipient_options.some((option) => option.user_id === id),
                          ) && (
                            <p className="permission-note">原名单有成员不再符合资格。请重新选择当前合格管理员后保存。</p>
                          )}
                        </fieldset>
                      )}
                    </GroupedBlock>

                    <GroupedBlock className="channel-form-footer">
                      {mutationError && !confirming && (
                        <p role="alert" className="inline-error channel-form-error">
                          {mutationError}
                        </p>
                      )}
                      <div className="form-actions channel-form-actions">
                        <button
                          className="btn primary button"
                          type="submit"
                          disabled={blocked || !changed || !trimmedTimezone}
                        >
                          {busy ? '正在处理…' : '保存频道设置'}
                        </button>
                        <button
                          className="btn ghost button"
                          type="button"
                          disabled={busy || !changed}
                          onClick={() => {
                            if (confirmDiscard()) {
                              setDraft(null)
                              setMutationError('')
                            }
                          }}
                        >
                          撤销修改
                        </button>
                        {changed && !busy && (
                          <span className="channel-dirty-hint" aria-live="polite">
                            有未保存更改
                          </span>
                        )}
                      </div>
                    </GroupedBlock>
                  </GroupedList>
                </form>
              </GroupedSection>

              {canTestSend && (
                <GroupedSection
                  title="频道测试"
                  action={
                    <InfoPopover label="频道测试说明" title="频道测试">
                      <p>先选历史帖子和本空间的频道，再预览消息。{import.meta.env.VITE_LOCAL_PREVIEW === 'true' ? '本机体验不会发送。' : '只有勾选并确认后才会真实发送。'}</p>
                    </InfoPopover>
                  }
                >
                  <GroupedList>
                    <GroupedRow
                      ref={testTriggerRef}
                      as="button"
                      icon="deliveries"
                      iconTone="accent"
                      title="发送测试消息"
                      subtitle="选择本空间的频道，用历史帖子预览"
                      aria-label="发送测试消息"
                      disclosure
                      disabled={busy || needsRead}
                      onClick={() => {
                        setTestSendBlocked(false)
                        setShowTest(true)
                      }}
                    />
                  </GroupedList>
                </GroupedSection>
              )}

              {canManage && data.channel.status !== 'disabled' && (
                <GroupedSection
                  title="危险操作"
                  footer="解除后可随时通过 Telegram Bot 重新连接；历史投递记录不会被删除。"
                >
                  <GroupedList>
                    <GroupedRow
                      as="button"
                      icon="danger"
                      iconTone="danger"
                      destructive
                      title="解除频道连接"
                      aria-label="解除频道连接"
                      disabled={busy || needsRead}
                      onClick={() => {
                        if (confirmDiscard()) {
                          setDraft(null)
                          setChecked(false)
                          setMutationError('')
                          setConfirming(true)
                        }
                      }}
                    />
                  </GroupedList>
                </GroupedSection>
              )}
            </div>
          </div>
        </div>
      )}

      <AdaptiveSheet
        open={showTest && canTestSend}
        onOpenChange={handleTestSheetOpenChange}
        title="发送测试消息"
        description={data ? `默认选择「${data.channel.title}」，可改选本空间其他频道。` : undefined}
        size="lg"
        busy={testSendBlocked}
        finalFocus={testTriggerRef}
        className="channel-test-sheet"
      >
        {canTestSend && (
          <TestSendPanel
            workspaceId={workspaceId}
            role={role}
            timezone={timezone}
            unsavedTemplate={changed || busy || needsRead}
            initialChannelId={channelId}
            onBlockedChange={setTestSendBlocked}
          />
        )}
      </AdaptiveSheet>

      <ConfirmSheet
        open={confirming}
        onOpenChange={handleConfirmOpenChange}
        tone="danger"
        title="解除此频道连接？"
        confirmLabel={busy ? '正在解除…' : '确认解除连接'}
        cancelLabel="取消"
        busy={busy}
        confirmDisabled={!checked || blocked}
        onConfirm={disconnect}
      >
        {data && (
          <div className="channel-disconnect-target">
            <Avatar size="sm" tone="channel" name={data.channel.title} src={data.channel.avatar_url} />
            <div className="channel-disconnect-target-copy">
              <strong>{data.channel.title}</strong>
              {data.channel.username && <span>@{data.channel.username}</span>}
            </div>
          </div>
        )}
        <ul className="channel-impact-list">
          <li>暂停此频道所有启用中的转发规则</li>
          <li>永久跳过尚未开始发送的排队任务；已开始处理的任务仍可能发送完成，结果不确定的任务需继续核对</li>
          <li>保留历史投递记录；重新连接后不会补发已跳过任务</li>
        </ul>
        <label className="channel-disconnect-confirm">
          <input
            type="checkbox"
            checked={checked}
            disabled={busy || needsRead}
            onChange={(event) => setChecked(event.target.checked)}
          />
          <span>我确认解除连接并取消待发送任务</span>
        </label>
        {mutationError && (
          <p role="alert" className="inline-error">
            {mutationError}
          </p>
        )}
      </ConfirmSheet>
    </div>
  )
}
