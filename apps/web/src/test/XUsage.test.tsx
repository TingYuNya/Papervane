import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { XUsagePanel } from '../components/XUsagePanel'
const item = { status: 'never', data: null, fetched_at: null, last_attempt_at: null, next_attempt_at: null, error_code: null, refreshing: false }
const empty = { enabled: false, configuration_status: 'disabled', refreshing: false, cache_seconds: 300, items: { tweets: item, credits: item }, alerts: [], thresholds: { tweet_usage_percent: null, credit_balance_usd: null } }
const sample = { ...empty, enabled: true, configuration_status: 'ready', items: {
  tweets: { ...item, status: 'fresh', data: { project_id: 'synthetic', project_usage: '900719925474099312345', project_cap: '0', cap_reset_day: null, daily_project_usage: null, partial: false } },
  credits: { ...item, status: 'partial', data: { currency: 'USD', total_balance: '123.123456789123456789', prepaid_balance: '-0.01', free_balance: null, free_grants: null, partial: true } },
}, alerts: [{ code: 'credits_threshold', status: 'unknown', severity: 'info', message: '无法判断余额阈值' }] }
function response(body: unknown, status = 200) { return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }) }
function mount() { render(<XUsagePanel timezone="UTC" />) }
afterEach(() => vi.unstubAllGlobals())
describe('official usage', () => {
  it('reads cached data only on mount and shows disabled unknown rather than zero', async () => {
    const fetch = vi.fn(async () => response(empty));vi.stubGlobal('fetch', fetch);mount()
    await screen.findByText(/官方用量采样未开启/)
    expect(screen.getByRole('button', { name: '获取官方用量' })).toBeDisabled()
    expect(fetch).toHaveBeenCalledTimes(1)
    expect(fetch.mock.calls[0]).toEqual(['/api/v1/admin/x-usage', expect.objectContaining({ credentials: 'include' })])
  })
  it('preserves large counts, precise USD strings and legitimate negative prepaid balance', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(sample)));mount()
    expect(await screen.findByText('900719925474099312345')).toBeVisible()
    expect(screen.getByText('123.123456789123456789 USD')).toBeVisible()
    expect(screen.getByText('-0.01 USD')).toBeVisible()
    expect(screen.getByText('部分字段未知')).toBeVisible()
    expect(screen.getByText('无法判断')).toBeVisible()
  })
  it('refreshes only on explicit action and explains shared cache', async () => {
    const fetch = vi.fn(async () => response(sample));vi.stubGlobal('fetch', fetch);mount()
    const button = await screen.findByRole('button', { name: '获取官方用量' });await waitFor(() => expect(button).toBeEnabled())
    expect(fetch).toHaveBeenCalledTimes(1);fireEvent.click(button)
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2))
    expect(fetch).toHaveBeenLastCalledWith('/api/v1/admin/x-usage/refresh', expect.objectContaining({ method: 'POST' }))
    expect(screen.getByText(/5 分钟内重复获取复用缓存/)).toBeVisible()
  })
  it('requires cache read before retrying an uncertain sample, retaining previous values', async () => {
    vi.stubGlobal('fetch', vi.fn(async (_url, init) => { if (init?.method === 'POST') throw new TypeError('network');return response(sample) }));mount()
    await screen.findByText('900719925474099312345');fireEvent.click(screen.getByRole('button', { name: '获取官方用量' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('请先重新读取缓存')
    expect(screen.getByRole('button', { name: '获取官方用量' })).toBeDisabled()
    expect(screen.getByText('900719925474099312345')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '重新读取缓存' }))
    await waitFor(() => expect(screen.getByRole('button', { name: '获取官方用量' })).toBeEnabled())
  })
  it('disables sampling after permission loss', async () => {
    vi.stubGlobal('fetch', vi.fn(async (_url, init) => response(init?.method === 'POST' ? { detail: 'denied' } : sample, init?.method === 'POST' ? 403 : 200)));mount()
    await screen.findByText('900719925474099312345');fireEvent.click(screen.getByRole('button', { name: '获取官方用量' }))
    await screen.findByText('当前平台权限不可用，已停用官方采样操作。')
    expect(screen.getByRole('button', { name: '获取官方用量' })).toBeDisabled()
  })
  it.each([{}, { ...sample, items: { tweets: {}, credits: item } }, { ...sample, items: { ...sample.items, credits: { ...sample.items.credits, data: { ...sample.items.credits.data, total_balance: 123.1 } } } }])('rejects malformed or number-coerced payloads', async value => {
    vi.stubGlobal('fetch', vi.fn(async () => response(value)));mount()
    expect(await screen.findByRole('alert')).toHaveTextContent('官方用量数据格式异常')
  })
  it('shows independently stale/error resources and safe errors without treating old values as current', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...sample, items: { tweets: { ...sample.items.tweets, status: 'stale', error_code: 'rate_limited' }, credits: { ...item, status: 'error', error_code: 'access_denied' } } })));mount()
    expect(await screen.findByText('旧数据')).toBeVisible()
    expect(screen.getByText('读取失败')).toBeVisible()
    expect(screen.getByText(/以下是旧采样/)).toBeVisible()
    expect(screen.getByText(/官方接口限流/)).toBeVisible()
    expect(screen.getByText(/官方接口拒绝访问/)).toBeVisible()
  })
})
