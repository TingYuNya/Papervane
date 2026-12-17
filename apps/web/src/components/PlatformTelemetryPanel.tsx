import { useCallback } from 'react'
import { fetchPlatformTelemetry, type PlatformTelemetry } from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { useResource } from '../lib/useResource'
import { Icon } from './Icon'
import { ResourceError, ResourceLoading } from './ResourceState'
import { StatusBadge, type StatusTone } from './StatusBadge'
import { InfoPopover } from './ui/Disclosure'
import { GroupedList } from './ui/GroupedList'
import styles from './PlatformOps.module.css'

const phases: Record<PlatformTelemetry['collector']['instances'][number]['phase'], string> = {
  starting: '正在启动',
  maintenance: '同步规则与补偿',
  idle_no_rules: '没有启用的规则',
  streaming: '接收实时流',
  polling: '免 API 轮询中',
  idle: '等待下次轮询',
  backoff: '等待重试',
  stopped: '已停止',
}

const availability: Record<PlatformTelemetry['collector']['availability'], string> = {
  never_observed: '尚无进程观测',
  fresh: '近期有进程心跳',
  stale: '进程心跳已过期',
  unavailable: '无法读取进程状态',
}

const streamLabels: Record<PlatformTelemetry['collector']['instances'][number]['stream_status'], string> = {
  connected: '连接有活动',
  disconnected: '当前未连接',
  stale: '连接活动已过期',
}

const queueLabels: Record<PlatformTelemetry['queue']['status'], string> = {
  ok: '已读取消费组',
  stream_missing: '队列尚未建立',
  group_missing: '消费组尚未建立',
  unavailable: '无法读取队列',
}

const workerPhases: Record<PlatformTelemetry['worker']['instances'][number]['phase'], string> = {
  starting: '正在启动',
  polling: '领取或处理任务',
  idle: '本轮处理完成',
  backoff: '队列访问失败，等待重试',
  stopped: '已停止',
}

const heartbeatLabels = {
  fresh: '近期有心跳',
  stale: '心跳已过期',
  stopped: '已停止',
}

const alertLabels: Record<
  PlatformTelemetry['alerts']['items'][number]['code'],
  { title: string; action: string }
> = {
  stream_inactive: {
    title: 'X Stream 超过 2 分钟无连接活动',
    action: '检查采集服务、X 连接和最近错误，恢复后核对补偿结果。',
  },
  worker_unresponsive: {
    title: '未观测到运行中的 Worker',
    action: '已记录的实例均已停止或超过 45 秒无心跳。检查投递服务与 Redis 连接。',
  },
  worker_cycle_slow: {
    title: 'Worker 超过 10 分钟未完成处理循环',
    action: '检查是否存在长时间发送或队列错误。心跳正常不代表任务处理正常。',
  },
  queue_overdue: {
    title: '可投递任务已等待超过 5 分钟',
    action: '检查 Worker 和限流情况；未来才到重试时间的任务不计入。',
  },
  x_authentication_rejected: {
    title: 'X 认证被拒绝',
    action: '检查凭证和应用配置；401记录尚未被更新的成功请求解除，不单独证明凭证已过期。',
  },
  telegram_authentication_rejected: {
    title: 'Telegram Bot 认证被拒绝',
    action: '检查 Bot 凭证与配置。当前 Bot 的告警私信可能无法送达，请在本页面核对持久记录。',
  },
  source_invalid: {
    title: '频道来源不可用',
    action: '核对来源状态并重新验证；恢复后检查规则，已跳过的任务不会自动补发。',
  },
  channel_permission_lost: {
    title: '频道发布权限丢失',
    action: '恢复 Bot 发布权限并重新验证频道，再手动恢复需要运行的规则。',
  },
  channel_failures: {
    title: '频道最近 3 次已结束投递均失败',
    action: '核查频道权限与投递错误。结果不确定的任务需要人工确认，勿直接重发。',
  },
}

const checkLabels = {
  stream: 'X Stream',
  worker: 'Worker',
  queue: '排队等待',
  channel_failures: '频道连续失败',
  source_invalid: '来源有效性',
  channel_permission_lost: '频道发布权限',
  x_credentials: 'X 访问认证',
  telegram_credentials: 'Telegram Bot 访问认证',
}

export function PlatformTelemetryPanel({ timezone }: { timezone: string }) {
  const load = useCallback(() => fetchPlatformTelemetry(), [])
  const { data, loading, error, reload } = useResource(load)

  const unknownChecks = data
    ? Object.entries(data.alerts.checks)
        .filter(([, value]) => value === 'unknown')
        .map(([name]) => checkLabels[name as keyof typeof checkLabels])
    : []

  const hasPolling = data
    ? data.collector.instances.some((instance) => instance.collector_mode === 'polling')
    : false
  const hasStream = data
    ? data.collector.instances.some((instance) => instance.collector_mode !== 'polling')
    : false

  const collectorHasFreshActive = Boolean(
    data &&
      data.collector.availability === 'fresh' &&
      data.collector.instances.some(
        (instance) =>
          instance.phase !== 'stopped' &&
          instance.phase !== 'backoff' &&
          (instance.collector_mode === 'polling' || instance.stream_status === 'connected'),
      ),
  )

  const workerHasFreshActive = Boolean(
    data &&
      data.worker.availability === 'fresh' &&
      data.worker.instances.some(
        (instance) =>
          instance.heartbeat_status === 'fresh' &&
          instance.phase !== 'stopped' &&
          instance.phase !== 'backoff',
      ),
  )

  return (
    <section className={styles.panel} aria-labelledby="telemetry-title">
      <div className={styles.panelHeader}>
        <div className={styles.panelTitleGroup}>
          <h2 id="telemetry-title" className={styles.panelTitle}>
            运行监控
          </h2>
          {!loading && !error && data && (
            <p className={styles.sampleTime}>
              采样于 <time dateTime={data.observed_at}>{formatWorkspaceDate(data.observed_at, timezone)}</time>
            </p>
          )}
        </div>
        <div className={styles.headerActions}>
          <InfoPopover label="观测说明" title="观测说明">
            <ul className={styles.popoverList}>
              <li>页面展示本次采样状态，刷新不会触发主动告警通知；故障恢复后提示会在下次刷新时消失。</li>
              <li>采集进程与 Worker 心跳仅表示近期有响应，不代表帖子已完成投递或消息发送成功。</li>
              <li>队列未建立、消费组缺失或无法读取时显示“未知”；待确认数不能用于判断 Worker 是否在线。</li>
              <li>X 请求统计为当日 UTC 尽力记录；每次流重连计一次，流内消息与心跳不计入。</li>
            </ul>
          </InfoPopover>
          <button
            className={`btn btn-secondary ${styles.actionButton} ${styles.leadingIconButton}`}
            type="button"
            onClick={reload}
            disabled={loading}
          >
            <Icon name="refresh" size={16} motion={loading ? 'spin' : 'none'} />
            刷新监控
          </button>
        </div>
      </div>

      {loading && <ResourceLoading label="正在读取运行监控…" />}
      {!loading && error && <ResourceError message={error} retry={reload} />}

      {!loading && !error && data && (
        <div className={styles.telemetrySections}>
          {/* ── 1. Operational Alerts ── */}
          <section className={styles.telemetryGroup} aria-labelledby="alerts-title">
            <div className={styles.telemetryGroupHead}>
              <h3 id="alerts-title" className={styles.telemetryGroupTitle}>
                故障提示
              </h3>
              <StatusBadge variant="dot" tone={data.alerts.items.length ? 'warning' : 'neutral'}>
                {data.alerts.items.length
                  ? `${data.alerts.items.length} 项需检查`
                  : data.alerts.status === 'ok'
                    ? '本次未触发阈值'
                    : '部分检查无法判断'}
              </StatusBadge>
            </div>

            <GroupedList>
              {data.alerts.status === 'unavailable' && (
                <p className={styles.noticeWarn}>
                  <Icon name="warning" size={16} color="warning" />
                  <span>无法读取告警所需的业务数据，请稍后刷新；当前不能判断是否存在故障。</span>
                </p>
              )}

              {data.alerts.status !== 'unavailable' && unknownChecks.length > 0 && (
                <p className={styles.noticeWarn}>
                  <Icon name="info" size={16} color="warning" />
                  <span>缺少可靠观测：{unknownChecks.join('、')}。未显示告警不代表服务正常。</span>
                </p>
              )}

              {data.alerts.items.length > 0 && (
                <ul className={`operational-alerts ${styles.alertList}`}>
                  {data.alerts.items.map((item) => (
                    <li
                      className={styles.alertItem}
                      key={`${item.code}:${item.channel_id ?? item.instance_id ?? 'platform'}`}
                    >
                      <div className={styles.alertTitleRow}>
                        <Icon name="warning" size={16} color="warning" />
                        <strong className={styles.alertTitle}>{alertLabels[item.code].title}</strong>
                      </div>
                      {item.channel_title && (
                        <p className={styles.alertMeta}>
                          {item.channel_title} · {item.count} 条任务
                        </p>
                      )}
                      {item.workspace_id && (
                        <small className={styles.alertMeta}>
                          工作空间 {item.workspace_id} · 频道 {item.channel_id}
                        </small>
                      )}
                      {item.instance_id && (
                        <small className={styles.alertMeta}>实例 {item.instance_id.slice(0, 8)}</small>
                      )}
                      <p className={styles.alertAction}>{alertLabels[item.code].action}</p>
                      <small className={styles.alertTime}>
                        参考时间：{formatWorkspaceDate(item.since, timezone)}
                      </small>
                    </li>
                  ))}
                </ul>
              )}

              {data.alerts.status === 'ok' &&
                unknownChecks.length === 0 &&
                data.alerts.items.length === 0 && (
                  <div className={styles.okRow}>
                    <Icon name="success" size={16} color="success" />
                    <span>当前采样未发现需要处理的异常项。</span>
                  </div>
                )}
            </GroupedList>

            {data.alerts.truncated && (
              <p className={styles.telemetryFootnote}>各类频道提示仅显示前20项，请结合投递记录排查。</p>
            )}
          </section>

          {/* ── 2. Collector Instances ── */}
          <section className={styles.telemetryGroup} aria-labelledby="collector-title">
            <div className={styles.telemetryGroupHead}>
              <h3 id="collector-title" className={styles.telemetryGroupTitle}>
                {hasPolling && !hasStream
                  ? '采集进程（免 API 轮询）'
                  : hasPolling
                    ? '采集进程（轮询与 X Stream）'
                    : '采集进程与 X Stream'}
              </h3>
              <StatusBadge
                variant="dot"
                tone={
                  data.collector.availability === 'fresh'
                    ? 'success'
                    : data.collector.availability === 'never_observed'
                      ? 'neutral'
                      : 'warning'
                }
                pulse={collectorHasFreshActive}
              >
                {availability[data.collector.availability]}
              </StatusBadge>
            </div>

            <GroupedList>
              {data.collector.instances.length === 0 ? (
                data.collector.availability === 'unavailable' ? (
                  <p className={styles.noticeWarn}>
                    <Icon name="warning" size={16} color="warning" />
                    <span>监控存储暂时不可用，无法判断运行状态。</span>
                  </p>
                ) : (
                  <div className={styles.emptyRow}>
                    <Icon name="empty" size={16} color="muted" />
                    <span>还没有收到采集进程记录，不能据此判断 X 连接正常。</span>
                  </div>
                )
              ) : (
                <ul className={styles.instanceList}>
                  {data.collector.instances.map((instance) => {
                    const isPolling = instance.collector_mode === 'polling'
                    const badgeTone: StatusTone = isPolling
                      ? instance.phase === 'stopped'
                        ? 'neutral'
                        : instance.phase === 'backoff' || data.collector.availability === 'stale'
                          ? 'warning'
                          : 'info'
                      : instance.stream_status === 'connected'
                        ? 'success'
                        : instance.stream_status === 'stale'
                          ? 'warning'
                          : 'neutral'
                    const instanceFreshActive =
                      data.collector.availability === 'fresh' &&
                      instance.phase !== 'stopped' &&
                      instance.phase !== 'backoff' &&
                      (isPolling || instance.stream_status === 'connected')

                    return (
                      <li className={styles.instanceItem} key={instance.instance_id}>
                        <div className={styles.instanceHead}>
                          <div className={styles.instanceTitle}>
                            <strong>实例 {instance.instance_id.slice(0, 8)}</strong>
                            <span className={styles.instancePhase}>
                              {phases[instance.phase] ?? instance.phase}
                            </span>
                          </div>
                          <StatusBadge
                            variant="dot"
                            tone={badgeTone}
                            pulse={instanceFreshActive}
                          >
                            {isPolling ? '免 API 轮询模式' : streamLabels[instance.stream_status]}
                          </StatusBadge>
                        </div>

                        {isPolling ? (
                          <dl className={styles.timesGrid}>
                            <div className={styles.timesCell}>
                              <dt>最近进程心跳</dt>
                              <dd>{formatWorkspaceDate(instance.last_heartbeat_at, timezone)}</dd>
                            </div>
                            <div className={styles.timesCell}>
                              <dt>最近轮询完成</dt>
                              <dd>
                                {instance.last_poll_completed_at
                                  ? formatWorkspaceDate(instance.last_poll_completed_at, timezone)
                                  : '尚未完成'}
                              </dd>
                            </div>
                            <div className={styles.timesCell}>
                              <dt>启动时间</dt>
                              <dd>{formatWorkspaceDate(instance.started_at, timezone)}</dd>
                            </div>
                          </dl>
                        ) : (
                          <dl className={styles.timesGrid}>
                            <div className={styles.timesCell}>
                              <dt>最近进程心跳</dt>
                              <dd>{formatWorkspaceDate(instance.last_heartbeat_at, timezone)}</dd>
                            </div>
                            <div className={styles.timesCell}>
                              <dt>最近流心跳</dt>
                              <dd>
                                {instance.last_keepalive_at
                                  ? formatWorkspaceDate(instance.last_keepalive_at, timezone)
                                  : '尚未观测'}
                              </dd>
                            </div>
                            <div className={styles.timesCell}>
                              <dt>最近流活动</dt>
                              <dd>{formatWorkspaceDate(instance.last_stream_activity_at, timezone)}</dd>
                            </div>
                            <div className={styles.timesCell}>
                              <dt>连接建立时间</dt>
                              <dd>{formatWorkspaceDate(instance.stream_connected_at, timezone)}</dd>
                            </div>
                          </dl>
                        )}

                        {instance.last_error && (
                          <p className={styles.errorStrip}>
                            最近错误：<code>{instance.last_error.code}</code>
                            {instance.last_error.http_status !== null &&
                              ` · HTTP ${instance.last_error.http_status}`}
                            <span> · {formatWorkspaceDate(instance.last_error.at, timezone)}</span>
                          </p>
                        )}
                      </li>
                    )
                  })}
                </ul>
              )}
            </GroupedList>

            <p className={styles.telemetryFootnote}>
              进程心跳只说明采集进程近期有响应，不代表帖子已完成投递。
            </p>
            {data.collector.instances_truncated && (
              <p className={styles.telemetryFootnote}>仅显示最近20个实例，较早记录已省略。</p>
            )}
          </section>

          {/* ── 3. Worker Instances ── */}
          <section className={styles.telemetryGroup} aria-labelledby="worker-title">
            <div className={styles.telemetryGroupHead}>
              <h3 id="worker-title" className={styles.telemetryGroupTitle}>
                投递进程 Worker
              </h3>
              <StatusBadge
                variant="dot"
                tone={
                  data.worker.availability === 'fresh'
                    ? 'success'
                    : data.worker.availability === 'never_observed'
                      ? 'neutral'
                      : 'warning'
                }
                pulse={workerHasFreshActive}
              >
                {data.worker.availability === 'never_observed'
                  ? '尚无 Worker 观测'
                  : data.worker.availability === 'unavailable'
                    ? '无法读取 Worker 状态'
                    : data.worker.availability === 'fresh'
                      ? '近期有 Worker 心跳'
                      : '未观测到运行实例'}
              </StatusBadge>
            </div>

            <GroupedList>
              {data.worker.instances.length === 0 ? (
                data.worker.availability === 'unavailable' ? (
                  <p className={styles.noticeWarn}>
                    <Icon name="warning" size={16} color="warning" />
                    <span>监控存储暂时不可用，无法判断 Worker 运行状态。</span>
                  </p>
                ) : (
                  <div className={styles.emptyRow}>
                    <Icon name="empty" size={16} color="muted" />
                    <span>还没有收到 Worker 实例记录，暂无法据此判断投递进程在线。</span>
                  </div>
                )
              ) : (
                <ul className={styles.instanceList}>
                  {data.worker.instances.map((instance) => {
                    const isFreshActive =
                      instance.heartbeat_status === 'fresh' &&
                      instance.phase !== 'stopped' &&
                      instance.phase !== 'backoff'
                    return (
                      <li className={styles.instanceItem} key={instance.instance_id}>
                        <div className={styles.instanceHead}>
                          <div className={styles.instanceTitle}>
                            <strong>实例 {instance.instance_id.slice(0, 8)}</strong>
                            <span className={styles.instancePhase}>{workerPhases[instance.phase]}</span>
                          </div>
                          <StatusBadge
                            variant="dot"
                            tone={instance.heartbeat_status === 'fresh' ? 'success' : 'warning'}
                            pulse={isFreshActive}
                          >
                            {heartbeatLabels[instance.heartbeat_status]}
                          </StatusBadge>
                        </div>

                        <dl className={styles.timesGrid}>
                          <div className={styles.timesCell}>
                            <dt>最近进程心跳</dt>
                            <dd>{formatWorkspaceDate(instance.last_heartbeat_at, timezone)}</dd>
                          </div>
                          <div className={styles.timesCell}>
                            <dt>最近完成处理循环</dt>
                            <dd>
                              {instance.last_cycle_completed_at
                                ? formatWorkspaceDate(instance.last_cycle_completed_at, timezone)
                                : '尚未完成'}
                            </dd>
                          </div>
                        </dl>

                        {instance.last_error && (
                          <p className={styles.errorStrip}>
                            最近队列访问失败 · {formatWorkspaceDate(instance.last_error.at, timezone)}
                          </p>
                        )}
                      </li>
                    )
                  })}
                </ul>
              )}
            </GroupedList>

            {data.worker.instances_truncated && (
              <p className={styles.telemetryFootnote}>仅显示最近20个 Worker 实例。</p>
            )}
          </section>

          {/* ── 4. Delivery Queue ── */}
          <section className={styles.telemetryGroup} aria-labelledby="queue-title">
            <div className={styles.telemetryGroupHead}>
              <h3 id="queue-title" className={styles.telemetryGroupTitle}>
                投递队列
              </h3>
              <StatusBadge
                variant="dot"
                tone={data.queue.status === 'unavailable' ? 'warning' : 'neutral'}
              >
                {queueLabels[data.queue.status]}
              </StatusBadge>
            </div>

            <GroupedList>
              <dl className={styles.metricsGrid}>
                <div className={styles.metricCell}>
                  <dt>待消费</dt>
                  <dd className={styles.metricValue}>{data.queue.unread ?? '未知'}</dd>
                  <dd className={styles.metricNote}>消费组尚未领取</dd>
                </div>
                <div className={styles.metricCell}>
                  <dt>待确认</dt>
                  <dd className={styles.metricValue}>{data.queue.pending ?? '未知'}</dd>
                  <dd className={styles.metricNote}>已领取，尚未确认完成</dd>
                </div>
                <div className={styles.metricCell}>
                  <dt>队列留存条目</dt>
                  <dd className={styles.metricValue}>{data.queue.retained ?? '未知'}</dd>
                  <dd className={styles.metricNote}>不等于待消费任务数</dd>
                </div>
              </dl>
            </GroupedList>
          </section>

          {/* ── 5. X Request Observations ── */}
          <section className={styles.telemetryGroup} aria-labelledby="requests-title">
            <div className={styles.telemetryGroupHead}>
              <h3 id="requests-title" className={styles.telemetryGroupTitle}>
                X 请求观测
              </h3>
              <span className={styles.mutedCaption}>
                UTC · {data.x_requests.window_start.slice(0, 10)}
              </span>
            </div>

            <GroupedList>
              {data.x_requests.status === 'unavailable' && (
                <p className={styles.noticeWarn}>
                  <Icon name="warning" size={16} color="warning" />
                  <span>无法读取请求计数，当前数量未知。</span>
                </p>
              )}
              <dl className={styles.metricsGrid}>
                <div className={styles.metricCell}>
                  <dt>HTTP 尝试次数</dt>
                  <dd className={styles.metricValue}>{data.x_requests.observed_attempts ?? '未知'}</dd>
                </div>
                <div className={styles.metricCell}>
                  <dt>HTTP 错误次数</dt>
                  <dd className={styles.metricValue}>{data.x_requests.http_errors ?? '未知'}</dd>
                </div>
                <div className={styles.metricCell}>
                  <dt>网络错误次数</dt>
                  <dd className={styles.metricValue}>{data.x_requests.network_errors ?? '未知'}</dd>
                </div>
              </dl>
            </GroupedList>

            <p className={styles.telemetryFootnote}>
              尽力观测统计，不能替代上方的持久请求限额计数或官方用量缓存，也不代表官方账单或剩余额度。
            </p>
          </section>
        </div>
      )}
    </section>
  )
}
