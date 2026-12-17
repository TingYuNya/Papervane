import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { PlatformTelemetryPanel } from '../components/PlatformTelemetryPanel'
import type { PlatformTelemetry } from '../lib/api'

const telemetry: PlatformTelemetry = {
  observed_at: '2026-10-15T11:00:00Z',
  collector: { availability: 'never_observed', instances_truncated: false, instances: [] },
  worker: { availability: 'never_observed', instances_truncated: false, instances: [] },
  alerts: { status: 'partial', checks: { stream: 'unknown', worker: 'unknown', queue: 'ok', channel_failures: 'ok', source_invalid: 'ok', channel_permission_lost: 'ok', x_credentials: 'unknown', telegram_credentials: 'unknown' }, items: [], truncated: false },
  x_requests: { status: 'ok', window_start: '2026-10-15T00:00:00Z', window_end: '2026-10-16T00:00:00Z', observed_attempts: 0, http_errors: 0, network_errors: 0, scope: 'instrumented_api_and_collector', completeness: 'best_effort', billing_usage: null },
  queue: { status: 'group_missing', unread: null, pending: null, retained: 12, observed_at: '2026-10-15T11:00:00Z' },
}
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
afterEach(() => vi.unstubAllGlobals())

describe('平台运行监控真实观测边界', () => {
  it('renders persistent provider authentication alerts without confusing 401 and expiry', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...telemetry, alerts: { ...telemetry.alerts, items: [{ code: 'x_authentication_rejected', since: '2026-10-15T11:00:00Z' }, { code: 'telegram_authentication_rejected', since: '2026-10-15T11:00:00Z' }] } })))
    render(<PlatformTelemetryPanel timezone="UTC" />)
    expect(await screen.findByText('X 认证被拒绝')).toBeVisible()
    expect(screen.getByText('Telegram Bot 认证被拒绝')).toBeVisible()
    expect(screen.getByText(/不单独证明凭证已过期/)).toBeVisible()
    expect(screen.getByText(/告警私信可能无法送达/)).toBeVisible()
  })

  it('显示 Worker 的停止状态与循环延迟提示，缺失观测不宣称健康', async () => {
    const value: PlatformTelemetry = { ...telemetry,
      worker: { availability: 'stale', instances_truncated: false, instances: [{ instance_id: 'worker-one', started_at: '2026-10-15T10:00:00Z', last_heartbeat_at: '2026-10-15T11:00:00Z', heartbeat_status: 'stopped', phase: 'stopped', last_cycle_completed_at: null, last_error: null }] },
      alerts: { ...telemetry.alerts, items: [{ code: 'worker_unresponsive', since: '2026-10-15T11:00:00Z' }, { code: 'queue_overdue', since: '2026-10-15T10:00:00Z', count: 3, workspace_id: 'space', channel_id: 'channel', channel_title: '测试频道' }] },
    }
    vi.stubGlobal('fetch', vi.fn(async () => response(value)))
    render(<PlatformTelemetryPanel timezone="UTC" />)
    expect(await screen.findByText('未观测到运行中的 Worker')).toBeInTheDocument()
    expect(screen.getByText('尚未完成')).toBeInTheDocument()
    expect(screen.getByText('可投递任务已等待超过 5 分钟')).toBeInTheDocument()
    expect(screen.getByText(/工作空间 space · 频道 channel/)).toBeInTheDocument()
    expect(screen.getByText(/未显示告警不代表服务正常/)).toBeInTheDocument()
    expect(screen.queryByText('本次未触发阈值')).not.toBeInTheDocument()
  })

  it('业务数据不可用时保留进程监控并明确告警未知', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...telemetry, alerts: { ...telemetry.alerts, status: 'unavailable' } })))
    render(<PlatformTelemetryPanel timezone="UTC" />)
    expect(await screen.findByText(/无法读取告警所需的业务数据/)).toBeInTheDocument()
    expect(screen.getByText('尚无 Worker 观测')).toBeInTheDocument()
    expect(screen.queryByText('本次未触发阈值')).not.toBeInTheDocument()
  })
  it('没有观测时不冒充在线，未知队列与已观测的0请求明确区分', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(telemetry)))
    render(<PlatformTelemetryPanel timezone="Asia/Shanghai" />)
    expect(await screen.findByText('尚无进程观测')).toBeInTheDocument()
    expect(screen.queryByText('连接有活动')).not.toBeInTheDocument()
    expect(screen.getByText('待消费').parentElement).toHaveTextContent('未知')
    expect(screen.getByText('待确认').parentElement).toHaveTextContent('未知')
    expect(screen.getByText('队列留存条目').parentElement).toHaveTextContent('12')
    expect(screen.getByText('HTTP 尝试次数').parentElement).toHaveTextContent('0')
    expect(screen.getByText(/不能替代上方的持久请求限额计数或官方用量缓存/)).toHaveTextContent('也不代表官方账单或剩余额度')
  })

  it('进程心跳新鲜不掩盖已经过期的流活动', async () => {
    const value: PlatformTelemetry = { ...telemetry, collector: { availability: 'fresh', instances_truncated: true, instances: [{ instance_id: 'sample-instance-1', started_at: '2026-10-15T10:00:00Z', last_heartbeat_at: '2026-10-15T11:00:00Z', phase: 'streaming', stream_status: 'stale', stream_connected_at: '2026-10-15T10:00:00Z', last_stream_activity_at: '2026-10-15T10:00:01Z', last_keepalive_at: null, last_error: null }] } }
    vi.stubGlobal('fetch', vi.fn(async () => response(value)))
    render(<PlatformTelemetryPanel timezone="UTC" />)
    expect(await screen.findByText('近期有进程心跳')).toBeInTheDocument()
    expect(screen.getByText('连接活动已过期')).toBeInTheDocument()
    expect(screen.getByText('最近流心跳').parentElement).toHaveTextContent('尚未观测')
    expect(screen.queryByText('连接有活动')).not.toBeInTheDocument()
    expect(screen.getByText(/只说明采集进程近期有响应/)).toBeInTheDocument()
    expect(screen.getByText('仅显示最近20个实例，较早记录已省略。')).toBeInTheDocument()
    value.collector.instances[0]!.last_keepalive_at = '2026-10-15T10:00:30Z'
    await userEvent.click(screen.getByRole('button', { name: '刷新监控' }))
    expect(await screen.findByText(/10:00:30/)).toBeVisible()
    expect(screen.getByText('最近流心跳').parentElement).toHaveTextContent('10:00:30')
  })

  it('读取失败后可重试，成功替换错误且只发送读取请求', async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response({ detail: '监控暂时不可用' }, 503)).mockResolvedValueOnce(response(telemetry))
    vi.stubGlobal('fetch', fetch)
    render(<PlatformTelemetryPanel timezone="UTC" />)
    expect(await screen.findByRole('alert')).toHaveTextContent('监控暂时不可用')
    await userEvent.setup().click(screen.getByRole('button', { name: '重新加载' }))
    expect(await screen.findByText('尚无进程观测')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(fetch).toHaveBeenLastCalledWith('/api/v1/admin/telemetry', expect.objectContaining({ credentials: 'include' }))
    expect(fetch.mock.calls.every(([, init]) => !init.method)).toBe(true)
  })

  it('监控存储不可用时不给出0或健康状态', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...telemetry, collector: { availability: 'unavailable', instances: [] }, x_requests: { ...telemetry.x_requests, status: 'unavailable', observed_attempts: null, http_errors: null, network_errors: null }, queue: { ...telemetry.queue, status: 'unavailable', retained: null } })))
    render(<PlatformTelemetryPanel timezone="UTC" />)
    expect(await screen.findByText('无法读取进程状态')).toBeInTheDocument()
    expect(screen.getByText('HTTP 尝试次数').parentElement).toHaveTextContent('未知')
    expect(screen.getByText('队列留存条目').parentElement).toHaveTextContent('未知')
    expect(screen.queryByText('连接有活动')).not.toBeInTheDocument()
  })
})
