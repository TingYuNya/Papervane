import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AlertNotificationsPanel } from '../components/AlertNotificationsPanel'
import type { AlertNotifications } from '../lib/api'

const initial: AlertNotifications = { enabled: false, configuration_status: 'disabled', configured_recipient_count: 0, eligible_recipient_count: 0, last_scan_at: null, last_scan_status: 'never', active_count: 0, items: [], truncated: false }
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
afterEach(() => vi.unstubAllGlobals())

describe('主动告警只读记录', () => {
  it('关闭、未扫描和空记录不冒充健康，只有刷新操作', async () => {
    const fetchMock = vi.fn(async () => response(initial))
    vi.stubGlobal('fetch', fetchMock)
    render(<AlertNotificationsPanel timezone="UTC" />)
    expect(await screen.findByText('主动通知未开启')).toBeInTheDocument()
    expect(screen.getByText(/告警数为零也不能据此判断服务正常/)).toBeInTheDocument()
    expect(screen.getByText('暂无通知记录；不代表没有故障。')).toBeInTheDocument()
    expect(screen.getAllByRole('button')).toHaveLength(1)
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/admin/alert-notifications', expect.objectContaining({ credentials: 'include' }))
  })

  it.each(['missing_bot', 'missing_url', 'missing_recipients'] as const)('配置缺项 %s 显示部署说明', async (configuration_status) => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...initial, enabled: true, configuration_status })))
    render(<AlertNotificationsPanel timezone="UTC" />)
    expect(await screen.findByText(/启用需由部署维护人员/)).toBeInTheDocument()
    expect(screen.queryByText('通知配置已就绪')).not.toBeInTheDocument()
  })

  it.each(['partial', 'unavailable'] as const)('扫描 %s 保留告警并说明未知', async (last_scan_status) => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...initial, enabled: true, configuration_status: 'ready', last_scan_status, active_count: 2, last_scan_at: '2026-10-15T16:30:00Z' })))
    render(<AlertNotificationsPanel timezone="Asia/Shanghai" />)
    expect(await screen.findByText(/观测不可用，已有告警继续保留/)).toBeInTheDocument()
    expect(screen.getByText(/当前平台名单中没有符合条件/)).toHaveTextContent('此计数不包含频道管理员')
    expect(screen.getByText('仍未解除的告警').parentElement).toHaveTextContent('2')
    expect(screen.getByText(/10\/16 00:30/)).toBeInTheDocument()
  })

  it('分别显示异常、条件解除、不再适用和不确定发送，保留安全错误码', async () => {
    const item: AlertNotifications['items'][number] = { id: 'one', code: 'worker_unresponsive', channel_title: '编辑频道', phase: 'firing', resolution: null, status: 'uncertain', recipient_name: '值班管理员', created_at: '2026-10-15T16:00:00Z', finished_at: null, error_code: 'send_interrupted' }
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...initial, enabled: true, configuration_status: 'ready', last_scan_status: 'ok', eligible_recipient_count: 1, configured_recipient_count: 2, truncated: true, items: [item, { ...item, id: 'two', phase: 'resolved', resolution: 'condition_cleared', status: 'sent', error_code: null }, { ...item, id: 'three', phase: 'resolved', resolution: 'not_required', status: 'skipped', error_code: 'transition_ineligible' }] })))
    render(<AlertNotificationsPanel timezone="UTC" />)
    expect(await screen.findByText('异常触发')).toBeInTheDocument()
    expect(screen.getByText('条件解除')).toBeInTheDocument()
    expect(screen.getByText('不再适用')).toBeInTheDocument()
    expect(screen.getByText(/结果无法确认，不会自动重发/)).toBeInTheDocument()
    expect(screen.getByText('send_interrupted')).toBeInTheDocument()
    expect(screen.getByText(/较早记录已省略/)).toBeInTheDocument()
    expect(within(screen.getByRole('list')).getAllByRole('listitem')).toHaveLength(3)
  })

  it.each([403, 503])('HTTP %s 局部显示可重试错误，刷新恢复', async (status) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(response({ detail: '无法读取通知记录' }, status)).mockResolvedValueOnce(response(initial)))
    render(<AlertNotificationsPanel timezone="UTC" />)
    expect(await screen.findByRole('alert')).toHaveTextContent('无法读取通知记录')
    await userEvent.setup().click(screen.getByRole('button', { name: '重新加载' }))
    expect(await screen.findByText('主动通知未开启')).toBeInTheDocument()
  })

  it('格式错误不会白屏，可刷新读取新记录', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(response({ ...initial, items: [null] })).mockResolvedValueOnce(response(initial)))
    render(<AlertNotificationsPanel timezone="UTC" />)
    expect(await screen.findByRole('alert')).toHaveTextContent('告警通知记录格式异常')
    await userEvent.setup().click(screen.getByRole('button', { name: '刷新通知记录' }))
    expect(await screen.findByText('主动通知未开启')).toBeInTheDocument()
  })
})
