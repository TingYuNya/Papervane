import { useCallback, useState, type ReactNode } from 'react'
import { Link, useInRouterContext, useLocation } from 'react-router-dom'
import { AlertNotificationsPanel } from '../components/AlertNotificationsPanel'
import { CredentialHealthPanel } from '../components/CredentialHealthPanel'
import { Icon, type IconName } from '../components/Icon'
import { MetricsPanel } from '../components/MetricsPanel'
import { PageHeader } from '../components/PageHeader'
import { PlatformAccessPanel } from '../components/PlatformAccessPanel'
import { PlatformControlPanel } from '../components/PlatformControlPanel'
import { PlatformResourcesPanel } from '../components/PlatformResourcesPanel'
import { PlatformTelemetryPanel } from '../components/PlatformTelemetryPanel'
import { ResourceEmpty, ResourceError, ResourceLoading } from '../components/ResourceState'
import { StatusBadge } from '../components/StatusBadge'
import { WorkspaceCodes } from '../components/WorkspaceCodes'
import { XUsagePanel } from '../components/XUsagePanel'
import { InfoPopover } from '../components/ui/Disclosure'
import { GroupedList, GroupedSection } from '../components/ui/GroupedList'
import { SegmentedControl, type SegmentedOption } from '../components/ui/SegmentedControl'
import { fetchAdminOverview, type AdminOverview, type DeliveryStatus } from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { useResource } from '../lib/useResource'
import './AdminPage.css'

type AdminView = 'access' | 'operations' | 'audit'

const ADMIN_VIEW_OPTIONS: ReadonlyArray<SegmentedOption<AdminView>> = [
  { value: 'access', label: '空间与授权' },
  { value: 'operations', label: '运行状态' },
  { value: 'audit', label: '操作记录' },
]

const countLabels: Record<keyof AdminOverview['counts'], string> = {
  users: '用户',
  workspaces: '工作空间',
  channels: '频道',
  subscriptions: '转发规则',
  x_sources: 'X 来源',
}

const deliveryLabels: Record<DeliveryStatus, string> = {
  queued: '排队中',
  processing: '发送中',
  sent: '已发送',
  failed: '失败',
  skipped: '已跳过',
  uncertain: '待人工确认',
}

const auditLabels: Record<string, string> = {
  'workspace.code.created': '创建空间开通码',
  'workspace.code.revoked': '撤销空间开通码',
  'workspace.code.redeemed': '使用开通码创建空间',
  'workspace.access.role_changed': '修改工作空间授权',
  'workspace.access.revoked': '撤回工作空间授权',
  'workspace.provisioned': '开通管理员工作空间',
  'workspace.invitation.created': '创建成员邀请',
  'workspace.invitation.revoked': '撤销成员邀请',
  'workspace.invitation.accepted': '成员接受邀请',
  'platform.admin.granted': '授予平台管理员权限',
  'platform.admin.revoked': '撤销平台管理员权限',
  'auth.demo.login': '演示登录',
  'auth.telegram.joined': '首次使用 · 频道和群聊验证通过',
  'auth.telegram_mini_app.login': 'Telegram 登录',
  'auth.logout': '退出登录',
  'channel.create_pending_verification': '登记待验证频道',
  'channel.update': '更新频道',
  'channel.delete': '移除频道',
  'channel.binding_requested': '请求绑定频道',
  'channel.telegram_bound': '绑定 Telegram 频道',
  'channel.telegram_reverified': '复核频道权限',
  'channel.permission_lost': '频道发布权限丢失',
  'channel.permission_restored': '频道发布权限恢复',
  'x_source.add_pending_verification': '添加待验证来源',
  'x_source.verification_failed': '来源验证失败',
  'x_source.verify': '验证来源',
  'x_source.update': '更新来源',
  'x_source.remove': '移除来源',
  'subscription.create_paused': '创建暂停规则',
  'subscription.update': '更新转发规则',
  'subscription.delete': '移除转发规则',
  'delivery.confirm_sent': '人工确认已发送',
  'delivery.retry_requested': '人工请求重试',
  'workspace.settings.updated': '更新工作空间设置',
  'workspace.template.updated': '更新消息模板',
  'workspace.member.created': '添加成员',
  'workspace.member.updated': '调整成员角色',
  'workspace.member.deleted': '移除成员',
}

function AdminBackLink() {
  const location = useLocation()
  if (location.pathname !== '/admin') return null
  return (
    <Link className="settings-back-link admin-back-link" to="/settings">
      <Icon name="back" size={14} />
      <span>返回设置</span>
    </Link>
  )
}

function AdminDisclosure({
  title,
  icon,
  children,
}: {
  title: string
  icon: IconName
  children: ReactNode
}) {
  const [opened, setOpened] = useState(false)
  return (
    <details
      className="admin-disclosure"
      data-has-icon="true"
      onToggle={(event) => {
        if (event.currentTarget.open) setOpened(true)
      }}
    >
      <summary className="admin-disclosure-summary">
        <span className="admin-disclosure-icon" aria-hidden="true">
          <Icon name={icon} size={18} />
        </span>
        {title}
        <span className="admin-disclosure-chevron" aria-hidden="true">
          <Icon name="next" size={14} />
        </span>
      </summary>
      {opened && <div className="admin-disclosure-body">{children}</div>}
    </details>
  )
}

export function AdminPage({
  timezone,
  onWorkspaceCreated,
  actorId,
}: {
  timezone: string
  actorId: string
  onWorkspaceCreated?: () => Promise<void>
}) {
  const inRouter = useInRouterContext()
  const [view, setView] = useState<AdminView>('access')
  const load = useCallback(() => fetchAdminOverview(), [])
  const { data, error, loading, reload } = useResource(load)

  return (
    <div className="page-wrap admin-page">
      {inRouter && <AdminBackLink />}
      <div className="admin-header">
        <PageHeader
          className="admin-page-header"
          title="平台管理"
          actions={
            view !== 'access' ? (
              <button
                className="btn btn-secondary admin-refresh-btn"
                type="button"
                onClick={reload}
                disabled={loading}
              >
                <Icon name="refresh" size={16} motion={loading ? 'spin' : 'none'} />
                <span>刷新数据</span>
              </button>
            ) : undefined
          }
        />
        <div className="admin-nav-wrap">
          <SegmentedControl
            options={ADMIN_VIEW_OPTIONS}
            value={view}
            onChange={setView}
            ariaLabel="平台管理视图"
            layoutId="admin-view-nav"
            fullWidth
          />
        </div>
      </div>

      {view === 'access' && (
        <div key="access" className="admin-stack admin-view-panel">
          <WorkspaceCodes actorId={actorId} timezone={timezone} />
          <GroupedSection title="用户与权限" className="admin-section">
            <GroupedList>
              <AdminDisclosure title="已注册用户与权限管理" icon="permissions">
                <PlatformAccessPanel actorId={actorId} onWorkspaceCreated={onWorkspaceCreated} />
              </AdminDisclosure>
            </GroupedList>
          </GroupedSection>
        </div>
      )}

      {view !== 'access' && (
        <div key={view} className="admin-stack admin-view-panel">
          {loading && <ResourceLoading label="正在读取平台运行记录…" />}
          {!loading && error && <ResourceError message={error} retry={reload} />}
          {!loading && !error && data && (
            <>
              {view === 'operations' && (
                <>
                  <GroupedSection title="资源概览" aria-label="平台资源总量" className="admin-section">
                    <GroupedList>
                      <dl className="platform-counts">
                        {Object.entries(data.counts).map(([key, value]) => (
                          <div key={key} className="admin-stat-cell">
                            <dt>{countLabels[key as keyof AdminOverview['counts']]}</dt>
                            <dd>{value}</dd>
                          </div>
                        ))}
                      </dl>
                    </GroupedList>
                  </GroupedSection>

                  <GroupedSection
                    title="投递状态"
                    titleId="platform-delivery-title"
                    action={
                      <InfoPopover label="投递统计口径" title="统计说明">
                        <p>统计为数据库任务总量，不代表 Redis 实时队列长度。</p>
                      </InfoPopover>
                    }
                    footer={`最早排队：${formatWorkspaceDate(data.oldest_queued_at, timezone)}`}
                    className="admin-section platform-deliveries"
                  >
                    <GroupedList>
                      <dl className="delivery-counts">
                        {Object.entries(data.deliveries).map(([key, value]) => (
                          <div key={key} className="admin-stat-cell">
                            <dt>{deliveryLabels[key as DeliveryStatus]}</dt>
                            <dd>{value}</dd>
                          </div>
                        ))}
                      </dl>
                    </GroupedList>
                  </GroupedSection>

                  <GroupedSection title="运维与诊断" aria-label="平台运维面板" className="admin-section">
                    <GroupedList className="admin-operational-list">
                      <AdminDisclosure title="容量与规则控制" icon="admin">
                        <PlatformControlPanel timezone={timezone} />
                        <PlatformResourcesPanel />
                      </AdminDisclosure>
                      <AdminDisclosure title="凭证与 X 用量" icon="key">
                        <CredentialHealthPanel timezone={timezone} />
                        <XUsagePanel timezone={timezone} />
                      </AdminDisclosure>
                      <AdminDisclosure title="监控与诊断" icon="health">
                        <MetricsPanel timezone={timezone} />
                        <PlatformTelemetryPanel timezone={timezone} />
                      </AdminDisclosure>
                      <AdminDisclosure title="告警通知配置" icon="bot">
                        <AlertNotificationsPanel timezone={timezone} />
                      </AdminDisclosure>
                    </GroupedList>
                  </GroupedSection>

                  <GroupedSection
                    title="近期异常"
                    titleId="platform-errors-title"
                    action={<span className="admin-group-note">最近 20 条</span>}
                    className="admin-section platform-errors"
                  >
                    {data.recent_errors.length === 0 ? (
                      <ResourceEmpty title="暂无异常记录" description="当前没有失败或结果不确定的投递任务。" />
                    ) : (
                      <GroupedList>
                        {data.recent_errors.map((item) => (
                          <article className="admin-list-row platform-row" key={item.id}>
                            <div className="platform-row-main">
                              <strong>{item.channel_title}</strong>
                              <small>工作空间 {item.workspace_id} · 任务 {item.id}</small>
                            </div>
                            <div className="platform-row-meta">
                              <StatusBadge variant="dot" tone={item.status === 'failed' ? 'danger' : 'warning'}>
                                {deliveryLabels[item.status]}
                              </StatusBadge>
                              {item.error_code ? (
                                <code>{item.error_code}</code>
                              ) : (
                                <span className="admin-muted-code">—</span>
                              )}
                              <time dateTime={item.updated_at}>
                                {formatWorkspaceDate(item.updated_at, timezone)}
                              </time>
                            </div>
                          </article>
                        ))}
                      </GroupedList>
                    )}
                  </GroupedSection>
                </>
              )}

              {view === 'audit' && (
                <GroupedSection
                  title="操作审计"
                  titleId="audit-title"
                  action={<span className="admin-group-note">最近 20 条</span>}
                  className="admin-section audit-log"
                >
                  {data.audit_logs.length === 0 ? (
                    <ResourceEmpty title="暂无审计记录" description="平台管理与权限变更记录会显示在这里。" />
                  ) : (
                    <GroupedList>
                      <ol className="admin-audit-list">
                        {data.audit_logs.map((item) => (
                          <li className="admin-audit-row" key={item.id}>
                            <div className="platform-row-main">
                              <strong>{auditLabels[item.action] ?? item.action}</strong>
                              <span>操作者 {item.actor_user_id ?? '系统'}</span>
                              <small>{item.target_type ?? '对象'} · {item.target_id ?? '—'}</small>
                            </div>
                            <time dateTime={item.created_at}>
                              {formatWorkspaceDate(item.created_at, timezone)}
                            </time>
                          </li>
                        ))}
                      </ol>
                    </GroupedList>
                  )}
                </GroupedSection>
              )}
            </>
          )}
        </div>
      )}
    </div>
  )
}
