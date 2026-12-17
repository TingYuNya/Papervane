import { useEffect, useRef, useState, type CSSProperties } from 'react'
import {
  ApiError,
  fetchOfficialXUsage,
  refreshOfficialXUsage,
  type OfficialUsageItem,
  type OfficialXUsage,
} from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { Icon } from './Icon'
import { StatusBadge, type StatusTone } from './StatusBadge'
import { Disclosure, InfoPopover } from './ui/Disclosure'
import { GroupedBlock, GroupedList, GroupedRow, GroupedSection } from './ui/GroupedList'
import './XUsagePanel.css'

const statusLabels: Record<OfficialUsageItem<unknown>['status'], { label: string; tone: StatusTone }> = {
  never: { label: '尚未采样', tone: 'neutral' },
  fresh: { label: '最近采样', tone: 'success' },
  partial: { label: '部分字段未知', tone: 'warning' },
  stale: { label: '旧数据', tone: 'warning' },
  error: { label: '读取失败', tone: 'danger' },
  refreshing: { label: '正在采样', tone: 'neutral' },
}

const errorLabels: Record<string, string> = {
  access_denied: '官方接口拒绝访问，请检查应用权限。',
  rate_limited: '官方接口限流，请等待下次可采样时间。',
  invalid_response: '官方响应格式异常，未采用此次数据。',
  request_failed: '官方请求未完成，请稍后重试。',
  refresh_interrupted: '上次采样中断，请重新获取。',
  local_request_limit: '已达到本地每日请求上限。',
  local_budget_unavailable: '本地请求预算暂不可用。',
}

interface CapacityRatio {
  ratio: number
  percent: number
  label: string
  overCap: boolean
}

function exact(value: string | null | undefined, currency = false): string {
  return value == null ? '未知' : currency ? `${value} USD` : value
}

function isLongValue(value: string): boolean {
  return value.length > 12
}

function formatUpdatedSubtitle(value: string | null, timeZone: string): string {
  if (!value) return '尚无成功采样记录'
  const timestamp = /(?:Z|[+-]\d{2}:\d{2})$/i.test(value) ? value : `${value}Z`
  const date = new Date(timestamp)
  if (Number.isNaN(date.getTime())) return '尚无成功采样记录'
  const formatted = new Intl.DateTimeFormat('zh-CN', {
    timeZone,
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  }).format(date)
  return `更新于 ${formatted}`
}

function computeCapacityRatio(usageStr: string | null, capStr: string | null): CapacityRatio | null {
  if (usageStr == null || capStr == null) return null
  if (!/^[0-9]+$/.test(usageStr) || !/^[0-9]+$/.test(capStr)) return null
  try {
    const usage = BigInt(usageStr)
    const cap = BigInt(capStr)
    if (cap <= 0n) return null
    if (usage === 0n) {
      return { ratio: 0, percent: 0, label: '0%', overCap: false }
    }
    if (usage > cap) {
      return { ratio: 1, percent: 100, label: '>100%', overCap: true }
    }
    const permille = (usage * 1000n) / cap
    const percent = Math.min(100, Number(permille) / 10)
    const ratio = permille < 20n ? 0.02 : Math.min(1, Number(permille) / 1000)
    const rounded = Math.round(percent)
    const label =
      permille < 10n ? '<1%' : rounded >= 100 && usage < cap ? '>99%' : `${rounded}%`
    return { ratio, percent, label, overCap: false }
  } catch {
    return null
  }
}

function ResourceCardHeader({
  titleId,
  title,
  item,
  timezone,
}: {
  titleId: string
  title: string
  item: OfficialUsageItem<unknown>
  timezone: string
}) {
  const status = statusLabels[item.status]
  const isPulsing = item.status === 'refreshing' || item.refreshing

  return (
    <div className="x-usage-card-head">
      <div className="x-usage-card-heading">
        <h3 id={titleId}>{title}</h3>
        <p className="x-usage-card-subtitle">{formatUpdatedSubtitle(item.fetched_at, timezone)}</p>
      </div>
      <StatusBadge variant="dot" tone={status.tone} pulse={isPulsing}>
        {status.label}
      </StatusBadge>
    </div>
  )
}

function ResourceCaveats({ item }: { item: OfficialUsageItem<unknown> }) {
  const hasRefreshingNote = item.refreshing && item.status !== 'refreshing'
  const hasStale = item.status === 'stale'
  const hasPartial = item.status === 'partial'
  const hasError = Boolean(item.error_code)

  if (!hasRefreshingNote && !hasStale && !hasPartial && !hasError) return null

  return (
    <div className="x-usage-caveats">
      {hasRefreshingNote && (
        <p role="status" className="x-usage-state-note x-usage-state-note--info">
          正在更新，仍展示上次采样
        </p>
      )}
      {hasStale && (
        <p className="x-usage-state-note x-usage-state-note--warning">
          以下是旧采样，不能视为当前用量或余额。
        </p>
      )}
      {hasPartial && (
        <p className="x-usage-state-note x-usage-state-note--warning">
          官方响应缺少部分字段，未知值不会按零计算。
        </p>
      )}
      {item.error_code && (
        <p className="inline-error x-usage-state-error">
          {errorLabels[item.error_code] ?? '采样未完成，请由维护人员核查。'}
        </p>
      )}
    </div>
  )
}

function SampleDetailsDisclosure({
  item,
  timezone,
  projectId,
}: {
  item: OfficialUsageItem<unknown>
  timezone: string
  projectId?: string | null
}) {
  return (
    <Disclosure summary="采样时间与详情">
      <dl className="usage-times">
        <div>
          <dt>最近成功采样</dt>
          <dd>{formatWorkspaceDate(item.fetched_at, timezone)}</dd>
        </div>
        <div>
          <dt>最近尝试</dt>
          <dd>{formatWorkspaceDate(item.last_attempt_at, timezone)}</dd>
        </div>
        <div>
          <dt>下次可采样</dt>
          <dd>{formatWorkspaceDate(item.next_attempt_at, timezone)}</dd>
        </div>
        {projectId !== undefined && (
          <div>
            <dt>项目标识</dt>
            <dd>{projectId ?? '未知'}</dd>
          </div>
        )}
      </dl>
    </Disclosure>
  )
}

export function XUsagePanel({ timezone }: { timezone: string }) {
  const [data, setData] = useState<OfficialXUsage | null>(null)
  const [loading, setLoading] = useState(true)
  const [requesting, setRequesting] = useState(false)
  const [error, setError] = useState('')
  const [denied, setDenied] = useState(false)
  const [needsRead, setNeedsRead] = useState(false)
  const lock = useRef(false)
  const alive = useRef(true)

  useEffect(() => {
    alive.current = true
    let active = true
    lock.current = true
    fetchOfficialXUsage()
      .then((result) => {
        if (active) setData(result)
      })
      .catch((reason) => {
        if (!active) return
        if (reason instanceof ApiError && [401, 403].includes(reason.status)) setDenied(true)
        setError(reason instanceof Error ? reason.message : '无法读取官方用量缓存，请重试')
      })
      .finally(() => {
        if (active) {
          lock.current = false
          setLoading(false)
        }
      })
    return () => {
      active = false
      alive.current = false
    }
  }, [])

  async function load(refresh = false) {
    if (lock.current || (refresh && (denied || needsRead))) return
    lock.current = true
    setRequesting(refresh)
    setLoading(true)
    setError('')
    try {
      const result = await (refresh ? refreshOfficialXUsage() : fetchOfficialXUsage())
      if (alive.current) {
        setData(result)
        setDenied(false)
        setNeedsRead(false)
      }
    } catch (reason) {
      if (!alive.current) return
      if (reason instanceof ApiError && [401, 403].includes(reason.status)) setDenied(true)
      if (refresh) setNeedsRead(true)
      setError(
        refresh
          ? '暂时无法确认此次采样结果，请先重新读取缓存。'
          : reason instanceof Error
            ? reason.message
            : '无法读取缓存，请重试',
      )
    } finally {
      lock.current = false
      if (alive.current) {
        setLoading(false)
        setRequesting(false)
      }
    }
  }

  const tweets = data?.items.tweets.data
  const credits = data?.items.credits.data
  const tweetUsageText = tweets ? exact(tweets.project_usage) : ''
  const totalBalanceText = credits ? exact(credits.total_balance, true) : ''
  const capacity = tweets ? computeCapacityRatio(tweets.project_usage, tweets.project_cap) : null
  const capacityTone: 'accent' | 'warning' | 'danger' = capacity
    ? capacity.overCap
      ? 'danger'
      : (data?.thresholds.tweet_usage_percent != null && capacity.percent >= data.thresholds.tweet_usage_percent) ||
          capacity.percent >= 80
        ? 'warning'
        : 'accent'
    : 'accent'

  const dailySummaryValue = !tweets
    ? undefined
    : tweets.daily_project_usage === null
      ? '未知'
      : tweets.daily_project_usage.length === 0
        ? '无记录'
        : `最近 ${Math.min(14, tweets.daily_project_usage.length)} 天`

  const grantsSummaryValue = !credits
    ? undefined
    : credits.free_grants === null
      ? '未知'
      : credits.free_grants.length === 0
        ? '无记录'
        : `${Math.min(10, credits.free_grants.length)} 项`

  const refreshDisabled =
    loading || denied || needsRead || data?.configuration_status !== 'ready' || data.refreshing

  return (
    <section className="x-usage-panel" aria-labelledby="official-usage-title">
      <header className="x-usage-header">
        <div className="x-usage-title-row">
          <h2 id="official-usage-title" className="x-usage-title">
            X 官方用量与余额
          </h2>
          <InfoPopover label="用量说明" title="用量与余额说明">
            <p>官方项目帖子用量、USD 余额与本地 X 请求次数口径不同，不能相互换算。</p>
            <p>此处仅展示官方采样结果，不会充值、扣款、设置官方费用上限，也不会因触及阈值暂停转发。</p>
            <p>官方返回的额度为 0 时按原值展示，不解释为无限；未知字段不会按零计算。</p>
          </InfoPopover>
        </div>

        <div className="usage-actions">
          <button
            className="btn btn-secondary x-usage-action-btn"
            type="button"
            disabled={loading}
            onClick={() => void load()}
          >
            <Icon name="refresh" size={16} motion={loading && !requesting ? 'spin' : 'none'} />
            <span>重新读取缓存</span>
          </button>
          <button
            className="btn btn-primary x-usage-action-btn"
            type="button"
            disabled={refreshDisabled}
            onClick={() => void load(true)}
          >
            <Icon name="refresh" size={16} motion={requesting ? 'spin' : 'none'} />
            <span>{requesting ? '正在获取官方用量…' : '获取官方用量'}</span>
          </button>
        </div>
      </header>

      {loading && !data && (
        <GroupedList className="x-usage-loading-card">
          <GroupedBlock>
            <p role="status" className="x-usage-loading-label">
              正在读取官方用量缓存…
            </p>
            <div className="x-usage-skeleton" aria-hidden="true">
              <span className="x-usage-skeleton-hero" />
              <span className="x-usage-skeleton-bar" />
            </div>
          </GroupedBlock>
        </GroupedList>
      )}

      {error && (
        <p className="inline-error x-usage-banner" role="alert">
          {error}
          {data && ' 下方保留上次读取结果。'}
        </p>
      )}

      {denied && (
        <p className="x-usage-notice x-usage-notice--warning">
          当前平台权限不可用，已停用官方采样操作。
        </p>
      )}

      {data && (
        <>
          {data.configuration_status !== 'ready' && (
            <p className="x-usage-notice">
              {data.configuration_status === 'disabled'
                ? '官方用量采样未开启。请由部署维护人员启用；没有采样不代表用量为零。'
                : '官方用量采样缺少访问凭证，请由部署维护人员配置。'}
            </p>
          )}

          {data.refreshing && (
            <p role="status" className="x-usage-notice x-usage-notice--info">
              采样正在进行。稍后点击“重新读取缓存”查看结果，不会自动重复请求官方接口。
            </p>
          )}

          <div
            className="official-usage-resources"
            data-refreshing={loading ? 'true' : undefined}
          >
            <section className="x-usage-resource" aria-labelledby="official-tweets-title">
              <GroupedList>
                <GroupedBlock className="x-usage-card-body">
                  <ResourceCardHeader
                    titleId="official-tweets-title"
                    title="项目帖子用量"
                    item={data.items.tweets}
                    timezone={timezone}
                  />

                  {!tweets ? (
                    <p className="x-usage-empty">尚无可展示的官方帖子用量。</p>
                  ) : (
                    <>
                      <dl className="x-usage-hero-dl">
                        <div>
                          <dt>项目用量</dt>
                          <dd
                            className="x-usage-hero-value"
                            data-dense={isLongValue(tweetUsageText) ? 'true' : undefined}
                          >
                            {tweetUsageText}
                          </dd>
                        </div>
                      </dl>

                      {capacity ? (
                        <div className="x-usage-capacity">
                          <div
                            className="x-usage-capacity-track"
                            role="meter"
                            aria-label="项目帖子用量占比"
                            aria-valuemin={0}
                            aria-valuemax={100}
                            aria-valuenow={Math.round(capacity.percent)}
                            aria-valuetext={capacity.label}
                          >
                            <div
                              className="x-usage-capacity-fill"
                              data-tone={capacityTone}
                              style={{ '--capacity-ratio': capacity.ratio } as CSSProperties}
                            />
                          </div>
                          <div className="x-usage-capacity-meta">
                            <span>已用占比</span>
                            <span className="x-usage-capacity-pct" data-tone={capacityTone}>
                              {capacity.label}
                            </span>
                          </div>
                        </div>
                      ) : tweets.project_cap === '0' ? (
                        <p className="x-usage-cap-note">官方返回的额度为 0 时按原值展示，不解释为无限。</p>
                      ) : null}

                      <dl className="official-usage-metrics">
                        <div>
                          <dt>项目额度</dt>
                          <dd data-dense={isLongValue(exact(tweets.project_cap)) ? 'true' : undefined}>
                            {exact(tweets.project_cap)}
                          </dd>
                        </div>
                        <div>
                          <dt>重置日</dt>
                          <dd>
                            {tweets.cap_reset_day === null ? '未知' : `每月 ${tweets.cap_reset_day} 日`}
                          </dd>
                        </div>
                      </dl>
                    </>
                  )}

                  <ResourceCaveats item={data.items.tweets} />
                </GroupedBlock>

                {tweets && (
                  <Disclosure summary="逐日用量记录" value={dailySummaryValue}>
                    {tweets.daily_project_usage === null ? (
                      <p className="x-usage-disclosure-note">逐日数据未知。</p>
                    ) : tweets.daily_project_usage.length === 0 ? (
                      <p className="x-usage-disclosure-note">本次响应没有逐日记录。</p>
                    ) : (
                      <>
                        <dl className="usage-records">
                          {tweets.daily_project_usage.slice(-14).map((row) => (
                            <div key={row.date}>
                              <dt>{formatWorkspaceDate(row.date, timezone)}</dt>
                              <dd>{exact(row.usage)}</dd>
                            </div>
                          ))}
                        </dl>
                        {tweets.daily_project_usage.length > 14 && (
                          <p className="x-usage-disclosure-note">仅展示最近 14 条逐日记录。</p>
                        )}
                      </>
                    )}
                  </Disclosure>
                )}

                <SampleDetailsDisclosure
                  item={data.items.tweets}
                  timezone={timezone}
                  projectId={tweets ? tweets.project_id : undefined}
                />
              </GroupedList>
            </section>

            <section className="x-usage-resource" aria-labelledby="official-credits-title">
              <GroupedList>
                <GroupedBlock className="x-usage-card-body">
                  <ResourceCardHeader
                    titleId="official-credits-title"
                    title="可用余额 · USD"
                    item={data.items.credits}
                    timezone={timezone}
                  />

                  {!credits ? (
                    <p className="x-usage-empty">尚无可展示的官方余额。</p>
                  ) : (
                    <>
                      <dl className="x-usage-hero-dl">
                        <div>
                          <dt>总余额</dt>
                          <dd
                            className="x-usage-hero-value"
                            data-dense={isLongValue(totalBalanceText) ? 'true' : undefined}
                          >
                            {totalBalanceText}
                          </dd>
                        </div>
                      </dl>

                      <dl className="official-usage-metrics">
                        <div>
                          <dt>预付余额</dt>
                          <dd
                            data-dense={
                              isLongValue(exact(credits.prepaid_balance, true)) ? 'true' : undefined
                            }
                          >
                            {exact(credits.prepaid_balance, true)}
                          </dd>
                        </div>
                        <div>
                          <dt>免费余额</dt>
                          <dd
                            data-dense={
                              isLongValue(exact(credits.free_balance, true)) ? 'true' : undefined
                            }
                          >
                            {exact(credits.free_balance, true)}
                          </dd>
                        </div>
                      </dl>
                    </>
                  )}

                  <ResourceCaveats item={data.items.credits} />
                </GroupedBlock>

                {credits && (
                  <Disclosure summary="免费额度与到期时间" value={grantsSummaryValue}>
                    {credits.free_grants === null ? (
                      <p className="x-usage-disclosure-note">免费额度明细未知。</p>
                    ) : credits.free_grants.length === 0 ? (
                      <p className="x-usage-disclosure-note">本次响应没有免费额度记录。</p>
                    ) : (
                      <>
                        <dl className="usage-records">
                          {credits.free_grants.slice(0, 10).map((grant, index) => (
                            <div key={`${grant.expires_at ?? 'unknown'}-${index}`}>
                              <dt>
                                {grant.expires_at
                                  ? `${formatWorkspaceDate(grant.expires_at, timezone)} 到期`
                                  : '到期时间未知'}
                              </dt>
                              <dd>{exact(grant.amount, true)}</dd>
                            </div>
                          ))}
                        </dl>
                        {credits.free_grants.length > 10 && (
                          <p className="x-usage-disclosure-note">仅展示前 10 条免费额度记录。</p>
                        )}
                      </>
                    )}
                  </Disclosure>
                )}

                <SampleDetailsDisclosure item={data.items.credits} timezone={timezone} />
              </GroupedList>
            </section>
          </div>

          <GroupedSection
            title="采样阈值提示"
            titleAs="h3"
            className="usage-thresholds"
            footer={<p>此处只提示，不会据此暂停转发。</p>}
          >
            <GroupedList>
              <GroupedBlock className="x-usage-threshold-block">
                <dl className="x-usage-threshold-grid">
                  <div>
                    <dt>帖子用量阈值</dt>
                    <dd>
                      {data.thresholds.tweet_usage_percent === null
                        ? '未配置'
                        : `${data.thresholds.tweet_usage_percent}%`}
                    </dd>
                  </div>
                  <div>
                    <dt>余额阈值</dt>
                    <dd>{exact(data.thresholds.credit_balance_usd, true)}</dd>
                  </div>
                </dl>
              </GroupedBlock>

              {data.alerts.length === 0 ? (
                <GroupedBlock>
                  <p className="x-usage-empty">尚未配置用量阈值；不能据此判断额度充足。</p>
                </GroupedBlock>
              ) : (
                data.alerts.map((alert) => (
                  <GroupedRow
                    key={alert.code}
                    title={alert.message}
                    trailing={
                      <StatusBadge
                        variant="dot"
                        tone={
                          alert.status === 'warning'
                            ? 'warning'
                            : alert.status === 'ok'
                              ? 'success'
                              : 'neutral'
                        }
                      >
                        {alert.status === 'warning'
                          ? '触及阈值'
                          : alert.status === 'ok'
                            ? '未触及阈值'
                            : '无法判断'}
                      </StatusBadge>
                    }
                  />
                ))
              )}
            </GroupedList>
          </GroupedSection>
        </>
      )}

      <p className="x-usage-footnote">
        打开页面只读取服务端缓存，手动获取才会访问官方接口；5 分钟内重复获取复用缓存，限流时可能等待更久。
      </p>
    </section>
  )
}
