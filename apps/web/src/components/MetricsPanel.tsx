import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from 'react'
import {
  fetchPlatformMetrics,
  type MetricCounter,
  type MetricHistogram,
  type PlatformMetrics,
} from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { useResource } from '../lib/useResource'
import { Icon } from './Icon'
import { ResourceEmpty, ResourceError, ResourceLoading } from './ResourceState'
import { InfoPopover } from './ui/Disclosure'
import { GroupedBlock, GroupedList, GroupedRow, GroupedSection } from './ui/GroupedList'
import { SegmentedControl, type SegmentedOption } from './ui/SegmentedControl'
import './MetricsPanel.css'

type WindowDays = 7 | 30
type WindowOptionValue = '7' | '30'

const windowOptions: ReadonlyArray<SegmentedOption<WindowOptionValue>> = [
  { value: '7', label: '7 天' },
  { value: '30', label: '30 天' },
]

const labels: Record<MetricCounter, string> = {
  received: '采集接收次数',
  deduped: '重复帖子次数',
  filtered: '内容过滤候选数',
  worker_publish_started: '开始发布请求',
  worker_publish_success: '发布请求成功',
  worker_publish_rejected: '发布请求被拒绝',
  worker_publish_unknown: '发布结果未知',
  worker_publish_403: '发布 HTTP 403',
  worker_publish_429: '发布 HTTP 429',
  media_failure: '媒体处理失败',
  login_success: '登录成功',
  login_rejected: '登录失败',
  login_unavailable: '登录服务不可用',
  frontend_runtime: '前端运行错误报告',
  frontend_unhandled_rejection: '前端 Promise 错误报告',
}

const dailyShortLabels: Record<MetricCounter, string> = {
  ...labels,
  received: '采集接收',
  deduped: '重复帖子',
  filtered: '内容过滤',
  worker_publish_success: '发布成功',
  worker_publish_unknown: '结果未知',
}

const primaryCounters: ReadonlyArray<MetricCounter> = ['received', 'deduped', 'filtered']

const publishCounters: ReadonlyArray<MetricCounter> = [
  'worker_publish_started',
  'worker_publish_success',
  'worker_publish_rejected',
  'worker_publish_unknown',
  'worker_publish_403',
  'worker_publish_429',
  'media_failure',
]

const authCounters: ReadonlyArray<MetricCounter> = [
  'login_success',
  'login_rejected',
  'login_unavailable',
]

const clientCounters: ReadonlyArray<MetricCounter> = [
  'frontend_runtime',
  'frontend_unhandled_rejection',
]

const dailyColumns: ReadonlyArray<MetricCounter> = [
  'received',
  'deduped',
  'filtered',
  'worker_publish_success',
  'worker_publish_unknown',
]

const latencyRows = [
  ['api_latency', 'API 完成响应'],
  ['delivery_latency', '入库至确认发送'],
] as const

const COLLAPSED_DAILY_LIMIT = 7

function count(value: number | null): string {
  return value === null ? '未知' : value.toLocaleString('zh-CN')
}

function clampPercent(value: number): number {
  return Math.max(0, Math.min(100, value))
}

function formatDuration(
  item: MetricHistogram,
  percentile: 'p50' | 'p95',
): { text: string; exact?: string } {
  if (item[`${percentile}_overflow`]) {
    return { text: '超过 24 小时（溢出）' }
  }
  const value = item[`${percentile}_upper_ms`]
  if (value === null) {
    return { text: '未知' }
  }
  const exact = `≤ ${value.toLocaleString('zh-CN')} ms`
  if (value <= 1000) {
    return { text: exact }
  }
  if (value < 60_000) {
    const seconds = Number((value / 1000).toFixed(1))
    return { text: `≤ ${seconds.toLocaleString('zh-CN')} s`, exact }
  }
  const minutes = Number((value / 60_000).toFixed(1))
  return { text: `≤ ${minutes.toLocaleString('zh-CN')} min`, exact }
}

function formatShortDay(day: string): string {
  const parts = day.split('-')
  const month = Number(parts[1])
  const date = Number(parts[2])
  if (!Number.isFinite(month) || !Number.isFinite(date)) return day
  return `${month}/${date}`
}

function getAxisTicks(daily: PlatformMetrics['daily']): string[] {
  if (daily.length === 0) return []
  if (daily.length <= 7) {
    return daily.map((entry) => formatShortDay(entry.day))
  }
  const indices = [
    0,
    Math.round((daily.length - 1) / 3),
    Math.round(((daily.length - 1) * 2) / 3),
    daily.length - 1,
  ]
  const ticks: string[] = []
  for (const index of indices) {
    const entry = daily[index]
    if (entry) ticks.push(formatShortDay(entry.day))
  }
  return ticks
}

function valueToneClass(value: number | null): string {
  return value === null || value === 0 ? 'metrics-row-value is-muted' : 'metrics-row-value'
}

function publishRateTone(rate: number): 'ok' | 'warn' | 'danger' {
  if (rate >= 95) return 'ok'
  if (rate >= 80) return 'warn'
  return 'danger'
}

function loginFailureTone(rate: number): 'ok' | 'warn' | 'danger' {
  if (rate <= 0) return 'ok'
  if (rate <= 10) return 'warn'
  return 'danger'
}

type BarStyle = CSSProperties & {
  '--bar-height': string
  '--bar-delay': string
}

function DailyBarStrip({ daily, days }: { daily: PlatformMetrics['daily']; days: WindowDays }) {
  let maxReceived = 0
  let knownDays = 0

  for (const entry of daily) {
    const received = entry.counters.received
    if (received !== null) {
      knownDays += 1
      if (received > maxReceived) {
        maxReceived = received
      }
    }
  }

  const peakCaption =
    knownDays === 0
      ? '观测未知'
      : maxReceived === 0
        ? '峰值 0'
        : `峰值 ${maxReceived.toLocaleString('zh-CN')}`

  const chartLabel =
    knownDays === 0
      ? `最近 ${days} 天按日采集趋势，当前窗口每日采集量均未知`
      : `最近 ${days} 天按日采集趋势，单日峰值 ${maxReceived.toLocaleString('zh-CN')} 次`

  const axisTicks = getAxisTicks(daily)
  const compact = daily.length > 14

  return (
    <div className="metrics-chart">
      <div className="metrics-chart-header">
        <span className="metrics-chart-title">每日采集趋势（UTC）</span>
        <span className="metrics-chart-peak">{peakCaption}</span>
      </div>
      <div
        className="metrics-chart-stage"
        role="img"
        aria-label={chartLabel}
      >
        <div className="metrics-chart-guides" aria-hidden="true">
          <span className="metrics-chart-guide" />
          <span className="metrics-chart-guide is-mid" />
          <span className="metrics-chart-guide is-base" />
        </div>
        <div
          key={days}
          className="metrics-bars"
          data-density={compact ? 'compact' : 'cozy'}
          aria-hidden="true"
        >
          {daily.map((entry, index) => {
            const received = entry.counters.received
            const state =
              received === null ? 'unknown' : received === 0 ? 'zero' : 'value'
            const heightPercent =
              received !== null && received > 0 && maxReceived > 0
                ? Math.max(8, Math.round((received / maxReceived) * 100))
                : 0
            const delayMs = Math.min(index * (compact ? 5 : 16), 150)
            const barStyle: BarStyle = {
              '--bar-height': `${heightPercent}%`,
              '--bar-delay': `${delayMs}ms`,
            }
            const tooltip = `${entry.day} · 采集接收：${count(received)} · 发布成功：${count(entry.counters.worker_publish_success)}`

            return (
              <div key={entry.day} className="metrics-bar-slot" title={tooltip}>
                <span
                  className="metrics-bar"
                  data-state={state}
                  style={barStyle}
                />
              </div>
            )
          })}
        </div>
      </div>
      <div
        className="metrics-chart-axis"
        data-density={compact ? 'compact' : 'cozy'}
        aria-hidden="true"
      >
        {axisTicks.map((tick, index) => (
          <span key={`${tick}-${index}`}>{tick}</span>
        ))}
      </div>
    </div>
  )
}

function ScrollTable({
  ariaLabel,
  syncKey,
  children,
}: {
  ariaLabel: string
  syncKey: string
  children: ReactNode
}) {
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const [edges, setEdges] = useState({ left: false, right: false })

  const updateEdges = useCallback(() => {
    const node = scrollRef.current
    if (!node) return
    const nextLeft = node.scrollLeft > 1
    const nextRight = node.scrollLeft + node.clientWidth < node.scrollWidth - 1
    setEdges((prev) =>
      prev.left === nextLeft && prev.right === nextRight
        ? prev
        : { left: nextLeft, right: nextRight },
    )
  }, [])

  useEffect(() => {
    updateEdges()
    const node = scrollRef.current
    if (!node || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(() => updateEdges())
    observer.observe(node)
    return () => observer.disconnect()
  }, [syncKey, updateEdges])

  return (
    <div
      className="metrics-table-frame"
      data-scrolled-left={edges.left ? 'true' : undefined}
      data-scrolled-right={edges.right ? 'true' : undefined}
    >
      <div
        ref={scrollRef}
        className="metrics-table-scroll"
        role="region"
        aria-label={ariaLabel}
        tabIndex={0}
        onScroll={updateEdges}
      >
        {children}
      </div>
    </div>
  )
}

export function MetricsPanel({ timezone }: { timezone: string }) {
  const [days, setDays] = useState<WindowDays>(7)
  const [showAllDaily, setShowAllDaily] = useState(false)

  const load = useCallback(() => fetchPlatformMetrics(days), [days])
  const { data, error, loading, reload } = useResource(load)

  const isSwitchingWindow = !loading && data !== null && data.days !== days
  const isBusy = loading || isSwitchingWindow

  function handleWindowChange(nextValue: WindowOptionValue) {
    const nextDays = Number(nextValue) as WindowDays
    if (nextDays === days) return
    setDays(nextDays)
    setShowAllDaily(false)
  }

  const canCollapseDaily = data !== null && data.daily.length > COLLAPSED_DAILY_LIMIT
  const visibleDaily =
    data === null
      ? []
      : canCollapseDaily && !showAllDaily
        ? data.daily.slice(-COLLAPSED_DAILY_LIMIT)
        : data.daily

  return (
    <section className="metrics-panel" aria-labelledby="metrics-title">
      <header className="metrics-header">
        <div className="metrics-heading-main">
          <h2 id="metrics-title">运营指标</h2>
          {!loading && !error && data && (
            <p className="metrics-range">
              {data.window_start} 起 · 最近观测：{formatWorkspaceDate(data.last_observed_at, timezone)}
            </p>
          )}
        </div>

        <div className="metrics-controls">
          <SegmentedControl<WindowOptionValue>
            options={windowOptions}
            value={String(days) as WindowOptionValue}
            onChange={handleWindowChange}
            ariaLabel="统计窗口"
            layoutId="metrics-window"
            className="metrics-window-segment"
          />

          <div className="metrics-header-actions">
            <InfoPopover
              label="口径说明"
              title="指标口径说明"
              popupClassName="metrics-info-popup"
            >
              <p>
                <strong>统计窗口：</strong>
                UTC 日聚合，当前日期可能尚未结束。观测可能因重启、锁冲突或存储故障缺失；未知不等于零，记录不是完整审计或实际收件证明。
              </p>
              <p>
                <strong>采集与发布成功率：</strong>
                接收含重复帖子；过滤按不符合内容规则的候选投递计数。成功率仅统计正式 Worker 已观测完成的发布请求，拒绝与未知均计入分母；排除测试发送和 Bot 私聊，不等于任务成功率。
              </p>
              <p>
                <strong>媒体与客户端报告：</strong>
                媒体失败含准备及发布失败，随后降级成功仍保留失败次数。前端错误是已登录浏览器的限速报告，不含错误正文，不能代表所有客户端。
              </p>
              <p>
                <strong>登录失败率：</strong>
                分母为已观测完成的 Telegram 认证尝试（成功、拒绝、服务不可用），失败包括拒绝与不可用。浏览器发起跳转成功、会话查询、退出和演示登录不计；未返回的登录过程可能缺失。
              </p>
              <p>
                <strong>延迟分位数：</strong>
                显示固定桶的估计上界，不是精确分位数。投递延迟从首次本地入库到 Worker 实际确认发送；历史缺少发送时间、人工确认和负时差不入样本。
              </p>
            </InfoPopover>

            <button
              type="button"
              className="metrics-refresh-btn"
              aria-label="刷新指标"
              title="刷新指标"
              onClick={reload}
              disabled={loading}
            >
              <Icon name="refresh" size={16} motion={isBusy ? 'spin' : 'none'} />
            </button>
          </div>
        </div>
      </header>

      {loading && <ResourceLoading label="正在读取运营指标…" />}
      {!loading && error && <ResourceError message={error} retry={reload} />}
      {!loading && !error && data && (
        <div
          className="metrics-body"
          data-switching={isSwitchingWindow ? 'true' : undefined}
        >
          {data.status === 'never' ? (
            <ResourceEmpty
              title="尚无指标观测"
              description="当前窗口的数量与延迟均未知；新业务请求产生观测后才会出现记录。"
            />
          ) : (
            <>
              <GroupedSection
                aria-label="核心运营概览"
                footer={`仅统计正式 Worker 已完成发布请求 · 完成样本：${count(data.worker_publish_success.completed)}`}
              >
                <div className="metrics-hero">
                  <dl className="metrics-kpi-grid">
                    {primaryCounters.map((key) => (
                      <div key={key} className="metrics-kpi-cell">
                        <dt title={labels[key]}>{labels[key]}</dt>
                        <dd className={data.counters[key] === null ? 'is-unknown' : undefined}>
                          {count(data.counters[key])}
                        </dd>
                      </div>
                    ))}
                    <div className="metrics-kpi-cell">
                      <dt>发布请求成功率</dt>
                      <dd
                        className={
                          data.worker_publish_success.rate_percent === null
                            ? 'is-unknown'
                            : undefined
                        }
                      >
                        {data.worker_publish_success.rate_percent === null
                          ? '未知'
                          : `${data.worker_publish_success.rate_percent}%`}
                      </dd>
                      {data.worker_publish_success.rate_percent !== null && (
                        <div className="metrics-kpi-meter" aria-hidden="true">
                          <span
                            className="metrics-kpi-meter-fill"
                            data-tone={publishRateTone(data.worker_publish_success.rate_percent)}
                            style={{
                              width: `${clampPercent(data.worker_publish_success.rate_percent)}%`,
                            }}
                          />
                        </div>
                      )}
                    </div>
                  </dl>

                  <DailyBarStrip daily={data.daily} days={data.days} />
                </div>
              </GroupedSection>

              <div className="metrics-groups">
                <GroupedSection title="投递发布" titleAs="h3">
                  <GroupedList>
                    {publishCounters.map((key) => (
                      <GroupedRow
                        key={key}
                        title={labels[key]}
                        value={
                          <span className={valueToneClass(data.counters[key])}>
                            {count(data.counters[key])}
                          </span>
                        }
                      />
                    ))}
                  </GroupedList>
                </GroupedSection>

                <div className="metrics-groups-side">
                  <GroupedSection
                    title="认证访问"
                    titleAs="h3"
                    footer="仅统计已完成 Telegram 认证；会话查询、退出和演示登录不计。"
                  >
                    <GroupedList>
                      <GroupedBlock className="metrics-rate-block">
                        <div className="metrics-rate-head">
                          <span className="metrics-rate-label">登录失败率</span>
                          <span className="metrics-login-rate">
                            {`${data.login_failure.rate_percent === null ? '未知' : `${data.login_failure.rate_percent}%`} · 完成样本：${count(data.login_failure.completed)}`}
                          </span>
                        </div>
                        {data.login_failure.rate_percent !== null && (
                          <div className="metrics-rate-track" aria-hidden="true">
                            <span
                              className="metrics-rate-fill"
                              data-tone={loginFailureTone(data.login_failure.rate_percent)}
                              style={{
                                width: `${clampPercent(data.login_failure.rate_percent)}%`,
                              }}
                            />
                          </div>
                        )}
                      </GroupedBlock>
                      {authCounters.map((key) => (
                        <GroupedRow
                          key={key}
                          title={labels[key]}
                          value={
                            <span className={valueToneClass(data.counters[key])}>
                              {count(data.counters[key])}
                            </span>
                          }
                        />
                      ))}
                    </GroupedList>
                  </GroupedSection>

                  <GroupedSection title="客户端状态" titleAs="h3">
                    <GroupedList>
                      {clientCounters.map((key) => (
                        <GroupedRow
                          key={key}
                          title={labels[key]}
                          value={
                            <span className={valueToneClass(data.counters[key])}>
                              {count(data.counters[key])}
                            </span>
                          }
                        />
                      ))}
                    </GroupedList>
                  </GroupedSection>
                </div>
              </div>

              <GroupedSection
                title="延迟分位数"
                titleAs="h3"
                footer="显示固定桶的估计上界，不是精确分位数。"
              >
                <div className="metrics-table-card">
                  <ScrollTable
                    ariaLabel="延迟分位数表"
                    syncKey={`latency-${data.days}-${data.last_observed_at ?? ''}`}
                  >
                    <table className="metrics-table">
                      <thead>
                        <tr>
                          <th scope="col">观测范围</th>
                          <th scope="col" className="is-num">样本</th>
                          <th scope="col" className="is-num">P50 估计上界</th>
                          <th scope="col" className="is-num">P95 估计上界</th>
                        </tr>
                      </thead>
                      <tbody>
                        {latencyRows.map(([key, label]) => {
                          const hist = data.latencies[key]
                          const p50 = formatDuration(hist, 'p50')
                          const p95 = formatDuration(hist, 'p95')
                          return (
                            <tr key={key}>
                              <th scope="row">{label}</th>
                              <td className="is-num">{count(hist.samples)}</td>
                              <td className="is-num" title={p50.exact}>
                                {p50.text}
                              </td>
                              <td className="is-num" title={p95.exact}>
                                {p95.text}
                              </td>
                            </tr>
                          )
                        })}
                      </tbody>
                    </table>
                  </ScrollTable>
                </div>
              </GroupedSection>

              <GroupedSection
                title="按日记录"
                titleAs="h3"
                action={
                  <span className="metrics-section-meta">
                    {canCollapseDaily && !showAllDaily
                      ? `最近 ${COLLAPSED_DAILY_LIMIT} / ${data.daily.length} 天`
                      : `共 ${data.daily.length} 天`}
                  </span>
                }
              >
                <div className="metrics-table-card">
                  <ScrollTable
                    ariaLabel="UTC 每日指标表"
                    syncKey={`daily-${data.days}-${showAllDaily ? 'all' : 'recent'}`}
                  >
                    <table className="metrics-table">
                      <thead>
                        <tr>
                          <th scope="col">日期（UTC）</th>
                          {dailyColumns.map((key) => (
                            <th scope="col" key={key} className="is-num" title={labels[key]}>
                              {dailyShortLabels[key]}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {visibleDaily.map((day) => (
                          <tr key={day.day} className="metrics-daily-row">
                            <th scope="row">{day.day}</th>
                            {dailyColumns.map((key) => (
                              <td
                                key={key}
                                className={
                                  day.counters[key] === null || day.counters[key] === 0
                                    ? 'is-num is-muted'
                                    : 'is-num'
                                }
                              >
                                {count(day.counters[key])}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </ScrollTable>

                  {canCollapseDaily && (
                    <button
                      type="button"
                      className="metrics-expand-toggle"
                      aria-expanded={showAllDaily}
                      onClick={() => setShowAllDaily((prev) => !prev)}
                    >
                      <span>
                        {showAllDaily
                          ? `收起为最近 ${COLLAPSED_DAILY_LIMIT} 天`
                          : `展开全部 ${data.daily.length} 天`}
                      </span>
                      <span
                        className="metrics-expand-chevron"
                        data-open={showAllDaily ? 'true' : undefined}
                        aria-hidden="true"
                      >
                        <Icon name="next" size={14} />
                      </span>
                    </button>
                  )}
                </div>
              </GroupedSection>
            </>
          )}
        </div>
      )}
    </section>
  )
}
