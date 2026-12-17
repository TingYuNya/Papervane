import { fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { MetricsPanel } from '../components/MetricsPanel'

const counters = { received: 1200, deduped: 0, filtered: 5, worker_publish_started: 102, worker_publish_success: 95, worker_publish_rejected: 3, worker_publish_unknown: 2, worker_publish_403: 1, worker_publish_429: 2, media_failure: 1, login_success: null, login_rejected: null, login_unavailable: null, frontend_runtime: null, frontend_unhandled_rejection: null }
const histogram = { samples: 100, approximate: true, p50_upper_ms: 100, p95_upper_ms: 1000, p50_overflow: false, p95_overflow: false }
function data(days = 7) { return { days, window_start: '2026-10-10', window_end: '2026-10-16T00:00:00Z', first_observed_at: '2026-10-10T00:00:00Z', last_observed_at: '2026-10-16T00:00:00Z', completeness: 'best_effort', status: 'observed', counters, daily: Array.from({ length: days }, (_, i) => ({ day: `2026-09-${String(i + 1).padStart(2, '0')}`, counters })), latencies: { api_latency: histogram, delivery_latency: histogram }, login_failure: { scope: 'completed_authentication_attempts', completed: null, rate_percent: null, success: null, rejected: null, unavailable: null } as import('../lib/api').PlatformMetrics['login_failure'], worker_publish_success: { scope: 'formal_worker_requests', completed: 100, success: 95, rejected: 3, unknown: 2, rate_percent: 95 } } }
function response(value: unknown, status = 200) { return new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } }) }
afterEach(() => vi.unstubAllGlobals())
describe('operational metrics', () => {
  it('shows scope, explicit unknown, real zero and estimated percentiles', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(data())))
    render(<MetricsPanel timezone="UTC" />)
    expect(await screen.findByText('95%')).toBeVisible()
    expect(screen.getByText(/仅统计正式 Worker/)).toBeVisible()
    expect(screen.getByText(/不是精确分位数/)).toBeVisible()
    expect(screen.getAllByText('未知').length).toBeGreaterThan(0)
    expect(screen.getAllByText('0').length).toBeGreaterThan(0)
    expect(screen.getAllByText('≤ 1,000 ms')).toHaveLength(2)
  })
  it('shows completed authentication failure rate with exclusions', async () => {
    const value = data(); value.login_failure = { scope: 'completed_authentication_attempts', completed: 4, rate_percent: 25, success: 3, rejected: 1, unavailable: 0 }
    vi.stubGlobal('fetch', vi.fn(async () => response(value))); render(<MetricsPanel timezone="UTC" />)
    expect(await screen.findByText('25% · 完成样本：4')).toBeVisible()
    expect(screen.getByText(/会话查询、退出和演示登录不计/)).toBeVisible()
  })
  it('fetches the selected window and renders all UTC daily rows', async () => {
    const fetch = vi.fn(async (url: string) => response(data(url.endsWith('30') ? 30 : 7)))
    vi.stubGlobal('fetch', fetch); render(<MetricsPanel timezone="UTC" />)
    await screen.findByText('95%')
    fireEvent.click(within(screen.getByRole('group', { name: '统计窗口' })).getByRole('button', { name: '30 天' }))
    await screen.findByText('2026-09-30')
    const dailyTable = screen.getByRole('region', { name: 'UTC 每日指标表' })
    expect(within(dailyTable).getAllByRole('row')).toHaveLength(8)
    const expandButton = screen.getByRole('button', { name: '展开全部 30 天' })
    expect(expandButton).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(expandButton)
    expect(within(dailyTable).getAllByRole('row')).toHaveLength(31)
    expect(fetch).toHaveBeenLastCalledWith('/api/v1/admin/metrics?days=30', expect.anything())
  })
  it('shows histogram overflow rather than a fabricated latency', async () => {
    const value = data(); value.latencies.delivery_latency = { ...histogram, p95_upper_ms: null as unknown as number, p95_overflow: true }
    vi.stubGlobal('fetch', vi.fn(async () => response(value))); render(<MetricsPanel timezone="UTC" />)
    expect(await screen.findByText('超过 24 小时（溢出）')).toBeVisible()
  })
  it('shows never observed without zero or success claims', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...data(), status: 'never' }))); render(<MetricsPanel timezone="UTC" />)
    expect(await screen.findByText('尚无指标观测')).toBeVisible()
    expect(screen.queryByText('95%')).not.toBeInTheDocument()
  })
  it('hides previous counts on refresh failure and supports retry', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(response(data())).mockResolvedValueOnce(response({ detail: '指标暂不可用' }, 503)).mockResolvedValue(response(data())))
    render(<MetricsPanel timezone="UTC" />); await screen.findByText('95%')
    fireEvent.click(screen.getByRole('button', { name: '刷新指标' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('指标暂不可用')
    expect(screen.queryByText('95%')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '重新加载' })); expect(await screen.findByText('95%')).toBeVisible()
  })
  it.each([{}, { ...data(), counters: {} }, { ...data(), latencies: {} }, { ...data(), daily: [] }])('rejects malformed records', async value => {
    vi.stubGlobal('fetch', vi.fn(async () => response(value))); render(<MetricsPanel timezone="UTC" />)
    expect(await screen.findByRole('alert')).toHaveTextContent('运营指标格式异常')
  })
})
