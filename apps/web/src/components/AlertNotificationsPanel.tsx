import { useCallback } from 'react'
import { fetchAlertNotifications, type AlertNotifications } from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { useResource } from '../lib/useResource'
import { Icon } from './Icon'
import { ResourceError, ResourceLoading } from './ResourceState'
import { StatusBadge, type StatusTone } from './StatusBadge'
import { Disclosure } from './ui/Disclosure'
import { GroupedBlock, GroupedList, GroupedSection } from './ui/GroupedList'
import styles from './AlertNotificationsPanel.module.css'

const configurationLabels: Record<
  AlertNotifications['configuration_status'],
  { label: string; tone: StatusTone }
> = {
  disabled: { label: '主动通知未开启', tone: 'neutral' },
  ready: { label: '通知配置已就绪', tone: 'success' },
  missing_bot: { label: '缺少通知机器人', tone: 'warning' },
  missing_url: { label: '缺少有效的 HTTPS 平台入口', tone: 'warning' },
  missing_recipients: { label: '尚未配置收件名单', tone: 'warning' },
}

const scanLabels: Record<
  AlertNotifications['last_scan_status'],
  { label: string; tone: StatusTone }
> = {
  never: { label: '尚未扫描', tone: 'neutral' },
  ok: { label: '本轮扫描完成', tone: 'success' },
  partial: { label: '部分检查无法判断', tone: 'warning' },
  unavailable: { label: '本轮无法读取观测', tone: 'warning' },
}

const notificationLabels: Record<string, string> = {
  x_authentication_rejected: 'X 认证被拒绝',
  telegram_authentication_rejected: 'Telegram Bot 认证被拒绝',
  stream_inactive: 'X Stream 连接活动中断',
  worker_unresponsive: 'Worker 无响应',
  worker_cycle_slow: 'Worker 处理循环延迟',
  queue_overdue: '投递排队超时',
  channel_failures: '频道连续投递失败',
  source_invalid: '频道来源不可用',
  channel_permission_lost: '频道发布权限丢失',
}

const statusLabels: Record<
  AlertNotifications['items'][number]['status'],
  { label: string; tone: StatusTone }
> = {
  pending: { label: '等待通知', tone: 'neutral' },
  sending: { label: '正在通知', tone: 'info' },
  sent: { label: '已发送', tone: 'success' },
  failed: { label: '发送失败', tone: 'danger' },
  uncertain: { label: '发送结果不确定', tone: 'warning' },
  skipped: { label: '已跳过', tone: 'neutral' },
}

const errorLabels: Record<string, string> = {
  transition_ineligible: '发送条件或收件人资格已变化',
  telegram_rejected: 'Telegram 拒绝了通知请求',
  send_unknown: '发送连接异常，无法确认结果',
  invalid_send_response: '发送响应无法确认',
  send_interrupted: '发送过程被中断',
}

function getPhaseLabel(item: AlertNotifications['items'][number]): string {
  if (item.phase === 'firing') return '异常触发'
  return item.resolution === 'not_required' ? '不再适用' : '条件解除'
}

export function AlertNotificationsPanel({ timezone }: { timezone: string }) {
  const load = useCallback(() => fetchAlertNotifications(), [])
  const { data, error, loading, reload } = useResource(load)

  const showInitialLoading = loading && !data
  const isRefreshing = loading && Boolean(data)

  return (
    <section className={styles.panel} aria-labelledby="notification-title">
      <div className={styles.header}>
        <h2 id="notification-title" className={styles.title}>
          主动告警通知
        </h2>
        <button
          className={`btn btn-secondary ${styles.refreshButton}`}
          type="button"
          onClick={reload}
          disabled={loading}
        >
          <Icon name="refresh" size={16} motion={loading ? 'spin' : 'none'} />
          <span>刷新通知记录</span>
        </button>
      </div>

      {showInitialLoading && <ResourceLoading label="正在读取告警通知…" lines={3} />}
      {!loading && error && <ResourceError message={error} retry={reload} />}

      {!error && data && (
        <div
          className={styles.content}
          data-refreshing={isRefreshing ? 'true' : undefined}
          aria-busy={isRefreshing || undefined}
        >
          <GroupedSection
            aria-label="通知状态与统计"
            footer="数据仅反映最近扫描记录，不代表当前健康状态。"
          >
            <GroupedList as="div" inset="default">
              <div className={styles.statusStrip}>
                <StatusBadge
                  variant="dot"
                  tone={configurationLabels[data.configuration_status].tone}
                >
                  {configurationLabels[data.configuration_status].label}
                </StatusBadge>
                <StatusBadge
                  variant="dot"
                  tone={scanLabels[data.last_scan_status].tone}
                >
                  {scanLabels[data.last_scan_status].label}
                </StatusBadge>
              </div>

              <dl className={styles.metrics}>
                <div className={styles.metric}>
                  <dt className={styles.metricLabel}>符合条件的平台所有者</dt>
                  <dd className={styles.metricValue}>{data.eligible_recipient_count}</dd>
                  <dd className={styles.metricSub}>
                    配置名单共 {data.configured_recipient_count} 人
                  </dd>
                </div>
                <div className={styles.metric}>
                  <dt className={styles.metricLabel}>仍未解除的告警</dt>
                  <dd
                    className={styles.metricValue}
                    data-alert={data.active_count > 0 ? 'true' : undefined}
                  >
                    {data.active_count}
                  </dd>
                  <dd className={styles.metricSub}>最近扫描记录</dd>
                </div>
                <div className={styles.metric}>
                  <dt className={styles.metricLabel}>最近扫描时间</dt>
                  <dd className={styles.metricTimeValue}>
                    {data.last_scan_at ? (
                      <time dateTime={data.last_scan_at}>
                        {formatWorkspaceDate(data.last_scan_at, timezone)}
                      </time>
                    ) : (
                      '尚无扫描记录'
                    )}
                  </dd>
                </div>
              </dl>

              {data.configuration_status === 'ready' && data.eligible_recipient_count === 0 && (
                <div className={styles.noticeRow} data-tone="warning">
                  <span className={styles.noticeIcon} aria-hidden="true">
                    <Icon name="warning" size={16} />
                  </span>
                  <p className={styles.noticeText}>
                    当前平台名单中没有符合条件的平台所有者；此计数不包含频道管理员，频道通知资格会单独核对。
                  </p>
                </div>
              )}

              {data.last_scan_status !== 'ok' && (
                <div
                  className={styles.noticeRow}
                  data-tone={data.last_scan_status === 'never' ? 'neutral' : 'warning'}
                >
                  <span className={styles.noticeIcon} aria-hidden="true">
                    <Icon
                      name={data.last_scan_status === 'never' ? 'info' : 'warning'}
                      size={16}
                    />
                  </span>
                  <p className={styles.noticeText}>
                    {data.last_scan_status === 'never'
                      ? '尚未取得扫描结果。'
                      : '部分或全部观测不可用，已有告警继续保留。'}
                    告警数为零也不能据此判断服务正常。
                  </p>
                </div>
              )}

              <Disclosure
                summary={data.configuration_status !== 'ready' ? '配置与通知说明' : '通知规则说明'}
                icon="info"
                value={data.configuration_status !== 'ready' ? '部署配置' : undefined}
                defaultOpen={
                  data.configuration_status !== 'ready' &&
                  data.configuration_status !== 'disabled'
                }
                contentClassName={styles.disclosureBody}
              >
                {data.configuration_status !== 'ready' && (
                  <p className={styles.disclosureText}>
                    主动通知默认关闭。启用需由部署维护人员配置通知开关、机器人与 HTTPS 平台入口；平台通知还需配置平台所有者收件名单。
                  </p>
                )}
                <p className={styles.disclosureText}>
                  每轮异常与明确解除各通知一次；无法判断的观测会保留原状态。平台告警通知配置名单中的当前平台所有者；启用频道通知后，频道告警也会通知当前符合空间与频道管理权限的成员。
                </p>
              </Disclosure>
            </GroupedList>
          </GroupedSection>

          <GroupedSection
            title="最近通知"
            titleAs="h3"
            action={
              data.items.length > 0 ? (
                <span className={styles.countLabel}>最近 {data.items.length} 条</span>
              ) : undefined
            }
            footer={data.truncated ? '仅展示最近 20 条通知，较早记录已省略。' : undefined}
          >
            {data.items.length === 0 ? (
              <GroupedList as="div" inset="default">
                <GroupedBlock className={styles.emptyBlock}>
                  <Icon name="empty" size={20} className={styles.emptyIcon} />
                  <p className={styles.emptyText}>暂无通知记录；不代表没有故障。</p>
                </GroupedBlock>
              </GroupedList>
            ) : (
              <GroupedList as="ul" inset="default">
                {data.items.map((item) => {
                  const statusInfo = statusLabels[item.status]
                  const hasDetail = item.status === 'uncertain' || Boolean(item.error_code)

                  return (
                    <li className={styles.historyItem} key={item.id}>
                      <div className={styles.rowTop}>
                        <strong className={styles.rowTitle}>
                          {notificationLabels[item.code] ?? '运行状态告警'}
                        </strong>
                        <StatusBadge
                          variant="dot"
                          tone={statusInfo.tone}
                          pulse={item.status === 'sending'}
                        >
                          {statusInfo.label}
                        </StatusBadge>
                      </div>

                      <div className={styles.rowMeta}>
                        <div className={styles.rowContext}>
                          <span className={styles.rowPhase}>{getPhaseLabel(item)}</span>
                          {item.channel_title && (
                            <span className={styles.rowChannel}>{item.channel_title}</span>
                          )}
                          <span className={styles.rowRecipient}>
                            收件人：{item.recipient_name}
                          </span>
                        </div>
                        <div className={styles.rowTimes}>
                          <time dateTime={item.created_at}>
                            创建：{formatWorkspaceDate(item.created_at, timezone)}
                          </time>
                          {item.finished_at && (
                            <time dateTime={item.finished_at}>
                              结束：{formatWorkspaceDate(item.finished_at, timezone)}
                            </time>
                          )}
                        </div>
                      </div>

                      {hasDetail && (
                        <div className={styles.rowDetail}>
                          {item.status === 'uncertain' && (
                            <p className={styles.rowUncertain}>
                              结果无法确认，不会自动重发。请人工核对收件记录。
                            </p>
                          )}
                          {item.error_code && (
                            <p className={styles.rowError}>
                              <span>
                                {errorLabels[item.error_code] ??
                                  '通知未完成，请由维护人员核查安全错误码'}
                              </span>
                              <code className={styles.errorCode}>{item.error_code}</code>
                            </p>
                          )}
                        </div>
                      )}
                    </li>
                  )
                })}
              </GroupedList>
            )}
          </GroupedSection>
        </div>
      )}
    </section>
  )
}
