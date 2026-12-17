import { useCallback } from 'react'
import { Link } from 'react-router-dom'
import { Icon, type IconName } from '../components/Icon'
import { PageHeader } from '../components/PageHeader'
import { ResourceError, ResourceLoading } from '../components/ResourceState'
import { StatusBadge, type StatusTone } from '../components/StatusBadge'
import { Disclosure, InfoPopover } from '../components/ui/Disclosure'
import { GroupedBlock, GroupedList, GroupedSection } from '../components/ui/GroupedList'
import { fetchChannelAlert, type ChannelAlert } from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { useResource } from '../lib/useResource'
import './AlertsPage.css'

const labels: Record<ChannelAlert['code'], string> = {
  queue_overdue: '频道投递排队超时',
  channel_failures: '频道连续投递失败',
  channel_permission_lost: '频道发布权限丢失',
  source_invalid: '频道来源不可用',
}

type AlertStatusPresentation = {
  tone: StatusTone
  icon: IconName
  label: string
  emblemTone: 'warning' | 'success' | 'neutral'
}

function resolveAlertStatus(data: ChannelAlert): AlertStatusPresentation {
  if (data.active) {
    return {
      tone: 'warning',
      icon: 'warning',
      label: '仍未解除',
      emblemTone: 'warning',
    }
  }
  if (data.resolution === 'condition_cleared') {
    return {
      tone: 'success',
      icon: 'success',
      label: '条件已解除',
      emblemTone: 'success',
    }
  }
  if (data.resolution === 'not_required') {
    return {
      tone: 'neutral',
      icon: 'neutral',
      label: '不再适用',
      emblemTone: 'neutral',
    }
  }
  return {
    tone: 'neutral',
    icon: 'info',
    label: '未激活',
    emblemTone: 'neutral',
  }
}

type GuidanceAction = {
  label: string
  to: string
  primary?: boolean
}

type AlertGuidance = {
  summary: string
  actions: readonly GuidanceAction[]
}

const guidanceByCode: Record<ChannelAlert['code'], AlertGuidance> = {
  channel_permission_lost: {
    summary: '确认 Bot 具有频道发布权限并重新验证，随后手动恢复相关规则。',
    actions: [
      { label: '核对频道权限', to: '/channels', primary: true },
      { label: '查看转发规则', to: '/rules' },
    ],
  },
  source_invalid: {
    summary: '核对并重新验证该 X 账号来源，恢复后手动开启对应转发规则。',
    actions: [
      { label: '核对并验证来源', to: '/sources', primary: true },
      { label: '查看转发规则', to: '/rules' },
    ],
  },
  channel_failures: {
    summary: '按此频道核对失败原因；结果不确定的任务请先核实 Telegram 消息再重试。',
    actions: [
      { label: '核对频道投递记录', to: '/deliveries', primary: true },
    ],
  },
  queue_overdue: {
    summary: '核对排队积压状态，持续积压请联系维护人员；不确定任务先核实再重试。',
    actions: [
      { label: '核对频道投递记录', to: '/deliveries', primary: true },
    ],
  },
}

export function AlertsPage({
  workspaceId,
  channelId,
  eventId,
  timezone,
  onOpenWorkspace,
}: {
  workspaceId: string
  channelId: string
  eventId: string
  timezone: string
  onOpenWorkspace?: () => void
}) {
  const load = useCallback(
    () => fetchChannelAlert(workspaceId, channelId, eventId),
    [workspaceId, channelId, eventId],
  )
  const { data, error, loading, reload } = useResource(load)

  const status = data ? resolveAlertStatus(data) : null
  const guidance = data ? guidanceByCode[data.code] : null

  return (
    <div className="page-wrap alerts-page channel-alert-detail">
      <nav className="alerts-breadcrumb" aria-label="返回导航">
        <Link className="alerts-back-link" to="/" onClick={onOpenWorkspace}>
          <Icon name="back" size={14} />
          <span>返回概览</span>
        </Link>
      </nav>

      <PageHeader
        className="alerts-page-header"
        title="频道告警"
        actions={
          <button
            className="btn btn-secondary alerts-refresh-btn"
            type="button"
            onClick={reload}
            disabled={loading}
            aria-label="刷新告警详情"
          >
            <Icon name="refresh" motion={loading ? 'spin' : 'none'} size={16} />
            <span>刷新</span>
          </button>
        }
      />

      {loading && <ResourceLoading label="正在读取频道告警…" />}
      {!loading && error && <ResourceError message={error} retry={reload} />}

      {!loading && !error && data && status && guidance && (
        <div className="channel-alert-stack">
          <section className="channel-alert-summary" aria-labelledby="channel-alert-title">
            <span
              className="channel-alert-emblem"
              data-tone={status.emblemTone}
              aria-hidden="true"
            >
              <Icon name={status.icon} size={20} />
            </span>
            <div className="channel-alert-heading-text">
              <h2 id="channel-alert-title">{labels[data.code]}</h2>
              <div className="channel-alert-meta">
                <span className="channel-alert-channel">{data.channel_title}</span>
                <span className="channel-alert-sep" aria-hidden="true">·</span>
                <StatusBadge tone={status.tone} variant="dot">
                  {status.label}
                </StatusBadge>
              </div>
            </div>
          </section>

          <div className="channel-alert-grid">
            <GroupedSection
              title="观测记录"
              titleAs="h3"
              action={
                <InfoPopover label="查看扫描结果说明" title="关于观测记录">
                  <p>这是最近一次扫描的结果，不代表当前实时健康状态。</p>
                  <p>恢复频道权限或来源后，系统不会自动补发已跳过的任务。</p>
                </InfoPopover>
              }
              footer={
                <p>仅反映最近一次扫描；条件解除不代表历史投递已经发送成功。</p>
              }
            >
              <GroupedList inset="default">
                <dl className="channel-alert-facts">
                  <div>
                    <dt>最近观测</dt>
                    <dd>{formatWorkspaceDate(data.last_observed_at, timezone)}</dd>
                  </div>
                  {data.resolved_at && (
                    <div>
                      <dt>解除时间</dt>
                      <dd>{formatWorkspaceDate(data.resolved_at, timezone)}</dd>
                    </div>
                  )}
                  {data.detail.since && (
                    <div>
                      <dt>异常起始</dt>
                      <dd>{formatWorkspaceDate(data.detail.since, timezone)}</dd>
                    </div>
                  )}
                  {data.detail.count !== null && (
                    <div>
                      <dt>观测数量</dt>
                      <dd>{data.detail.count}</dd>
                    </div>
                  )}
                </dl>

                <Disclosure
                  summary="更多观测详情"
                  value={`第 ${data.episode} 轮`}
                  className="channel-alert-disclosure"
                  contentClassName="channel-alert-disclosure-body"
                >
                  <dl className="channel-alert-facts channel-alert-facts-nested">
                    <div>
                      <dt>当前告警轮次</dt>
                      <dd>{data.episode}</dd>
                    </div>
                    <div>
                      <dt>首次观测</dt>
                      <dd>{formatWorkspaceDate(data.first_observed_at, timezone)}</dd>
                    </div>
                  </dl>
                </Disclosure>
              </GroupedList>
            </GroupedSection>

            <GroupedSection
              title="后续处理"
              titleAs="h3"
              aria-label="后续处理"
              className="channel-alert-guidance-section"
            >
              <GroupedList>
                <GroupedBlock className="channel-alert-guidance">
                  <p className="channel-alert-guidance-copy">{guidance.summary}</p>
                  <div className="channel-alert-actions">
                    {guidance.actions.map((action) => (
                      <Link
                        key={action.to}
                        className={
                          action.primary
                            ? 'btn btn-primary alerts-action-btn'
                            : 'btn btn-secondary alerts-action-btn alerts-action-secondary'
                        }
                        to={action.to}
                        onClick={onOpenWorkspace}
                      >
                        {action.label}
                      </Link>
                    ))}
                  </div>
                </GroupedBlock>
              </GroupedList>
            </GroupedSection>
          </div>
        </div>
      )}
    </div>
  )
}
